"""临时目录卫生守卫（`reports/149` 磁盘爆满事故）。

事故回顾
--------
`%TEMP%` 一度涨到 **107 GB**，全量回调因此报出 **50 个**
`OSError: [Errno 28] No space left on device` —— 症状长得像"代码塌了"，
实际是跑测试/探针时手搓的运行根（`mktemp -d` + `pytest --basetemp`）**跑完不删**，
19 小时累积 455 个目录 / 74 GB。

要守住的四条
------------
1. **`scoped_pytest` 必须保证删根**：正常返回、非零退出、抛异常、Ctrl-C 都要删
   （这是"不依赖人记得"的关键）。
2. **清扫只认有主的目录**：带 `.vd-scratch-owner` 标记或固定前缀的才碰；
   普通目录、别的程序缓存一律不动。
3. **活着的目录不动**：带 `.vd-active` 或 mtime 很新的跳过。
4. **门禁要提前拦**：`%TEMP%` 里我们造的部分超过 WARN/BLOCK 阈值就报出来，
   别等 107 GB 才靠"跑不动了"发现。
"""

from __future__ import annotations

import contextlib
import importlib.util
import inspect
import logging
import math
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"


def _load(name: str):
    """按路径加载 `scripts/*.py`（它们不是包）。"""
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_vd_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # 让 `scoped_pytest` 内部的 `import temp_hygiene` 与测试拿到同一个模块对象，
    # 否则 monkeypatch `_force_rmtree` / `pid_is_alive` 只会打到副本上。
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


hygiene = _load("temp_hygiene")
scoped = _load("scoped_pytest")
preflight = _load("session_preflight")


# ─── 1. scoped_pytest 必须保证删根 ──────────────────────────────────────────


def _make_stale_owner_dirs(base: Path, count: int) -> list[Path]:
    """造几个"有主但很旧"的 scratch 根（模拟上次被硬杀留下的）。"""
    made: list[Path] = []
    for index in range(count):
        path = base / f"{hygiene.SCRATCH_PREFIXES[0]}stale{index}"
        path.mkdir(parents=True)
        (path / hygiene.OWNER_MARKER).write_text("owner=test\n", encoding="utf-8")
        (path / "payload.bin").write_bytes(b"x" * 1024)
        made.append(path)
    return made


def test_scoped_pytest_deletes_run_root_even_when_runner_raises(tmp_path: Path) -> None:
    """**核心保证**：runner 抛异常也必须删根（否则就是"跑挂了留一堆"）。"""
    def boom(env, args):  # noqa: ANN001
        raise RuntimeError("测试中途炸了")

    with pytest.raises(RuntimeError, match="测试中途炸了"):
        scoped.run_scoped([], runner=boom, temp_dir=tmp_path)

    leftovers = [
        p for p in tmp_path.iterdir() if p.name.startswith(scoped.SCRATCH_PREFIX)
    ]
    assert leftovers == [], f"runner 抛异常后运行根没删：{leftovers}"


def test_scoped_pytest_deletes_run_root_on_nonzero_exit(tmp_path: Path) -> None:
    """非零退出码同样要删（失败是最常见的情况，不能只保证成功路径）。"""
    def failing(env, args):  # noqa: ANN001
        # 顺手验证环境变量真的指向这个根，且 --basetemp 被自动注入
        assert env["VD_ENV"] == "test"
        assert "--basetemp" in args
        assert Path(env["VD_TEST_RUN_ROOT"]).is_dir()
        return 1

    code = scoped.run_scoped([], runner=failing, temp_dir=tmp_path)
    assert code == 1
    assert [
        p for p in tmp_path.iterdir() if p.name.startswith(scoped.SCRATCH_PREFIX)
    ] == []


def test_scoped_pytest_keeps_root_only_when_explicitly_asked(tmp_path: Path) -> None:
    """`--keep` 是调试逃生口，必须显式要；默认永远删。"""
    scoped.run_scoped([], runner=lambda env, args: 0, temp_dir=tmp_path, keep=True)
    kept = [p for p in tmp_path.iterdir() if p.name.startswith(scoped.SCRATCH_PREFIX)]
    assert len(kept) == 1, "keep=True 时应当保留运行根（供调试）"
    assert (kept[0] / hygiene.ACTIVE_MARKER).exists(), "保留时活性标记应仍在（防止被误清）"


def test_scoped_pytest_reclaims_stale_roots_before_running(tmp_path: Path) -> None:
    """**自愈**：上一次被硬杀留下的旧根，下一次运行应顺手回收。"""
    stale = _make_stale_owner_dirs(tmp_path, 2)
    old = time.time() - 5 * 3600
    for path in stale:
        for target in (path, *path.iterdir()):
            import os

            os.utime(target, (old, old))

    scoped.run_scoped(
        [], runner=lambda env, args: 0, temp_dir=tmp_path,
        prune_older_than_minutes=60,
    )
    assert [p for p in stale if p.exists()] == [], "上次留下的旧根没有被回收"


# ─── 2/3. 清扫只认有主的、活着的 ────────────────────────────────────────────

# ─── helper CLI：百分号和非ASCII帮助文本在默认stdio下也不应崩 ──────────────


def test_scoped_help_handles_percent_and_unicode_with_compat_stdio() -> None:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp936"
    env.pop("PYTHONUTF8", None)
    result = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "scoped_pytest.py"), "--help"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "%TEMP%" in result.stdout
    assert "⚠" in result.stdout


def test_prune_only_touches_owned_scratch_dirs(tmp_path: Path) -> None:
    """**别人的目录一律不动** —— 这是"通用清扫"最容易造成的二次事故。"""
    owned = _make_stale_owner_dirs(tmp_path, 1)[0]
    foreign = tmp_path / "someone-elses-cache"
    foreign.mkdir()
    (foreign / "data.bin").write_bytes(b"y" * 2048)
    unmatched = tmp_path / "vd-looks-like-ours"
    unmatched.mkdir()  # 前缀像我们的，但没有标记也没开 --include-legacy

    old = time.time() - 5 * 3600
    for path in (owned, foreign, unmatched):
        for target in (path, *path.iterdir()):
            import os

            os.utime(target, (old, old))

    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False)
    assert [c.path.name for c in removed] == [owned.name]
    assert not owned.exists()
    assert foreign.exists(), "普通目录被误删了 —— 清扫越界"
    assert unmatched.exists(), "未开 --include-legacy 时不该按名字猜"


def test_prune_skips_active_and_recent_roots(tmp_path: Path) -> None:
    """带 `.vd-active` 的、以及刚被碰过的，**都不许删**（那是正在跑的）。"""
    active = tmp_path / f"{hygiene.SCRATCH_PREFIXES[0]}active"
    active.mkdir()
    (active / hygiene.OWNER_MARKER).write_text("owner=test\n", encoding="utf-8")
    (active / hygiene.ACTIVE_MARKER).write_text("12345", encoding="utf-8")

    recent = tmp_path / f"{hygiene.SCRATCH_PREFIXES[0]}recent"
    recent.mkdir()
    (recent / hygiene.OWNER_MARKER).write_text("owner=test\n", encoding="utf-8")

    import os

    old = time.time() - 5 * 3600
    os.utime(active / hygiene.OWNER_MARKER, (old, old))
    os.utime(active, (old, old))  # 目录本身很旧，但活性标记在 → 仍不许删

    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False)
    assert removed == []
    assert active.exists(), "带 .vd-active 的运行根被删了 —— 会打断正在跑的测试"
    assert recent.exists(), "刚创建的运行根被删了"


def test_prune_dry_run_deletes_nothing(tmp_path: Path) -> None:
    """默认 dry-run：只报不删（防止手滑清空）。"""
    stale = _make_stale_owner_dirs(tmp_path, 1)
    import os

    old = time.time() - 5 * 3600
    os.utime(stale[0], (old, old))
    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=True)
    assert len(removed) == 1
    assert stale[0].exists(), "dry-run 竟然真删了"


# ─── 4. 门禁阈值 ────────────────────────────────────────────────────────────


def _stats(scratch_gb: float) -> dict[str, float]:
    return {
        "temp_root_bytes": scratch_gb * (1024 ** 3) * 1.2,
        "temp_root_dirs": 100.0,
        "scratch_bytes": scratch_gb * (1024 ** 3),
        "scratch_dirs": 50.0,
    }


def test_preflight_temp_check_passes_when_clean() -> None:
    assert preflight.check_temp_hygiene(_stats(0.2)).status == preflight.PASS


def test_preflight_temp_check_warns_then_blocks() -> None:
    """**提前拦**：到 5 GB 就提示、15 GB 就 BLOCK —— 不是等 107 GB 靠跑不动发现。"""
    assert (
        preflight.check_temp_hygiene(_stats(preflight.TEMP_SCRATCH_WARN_GB + 0.1)).status
        == preflight.WARN
    )
    blocked = preflight.check_temp_hygiene(_stats(preflight.TEMP_SCRATCH_BLOCK_GB + 0.1))
    assert blocked.status == preflight.BLOCK
    assert "temp_hygiene.py" in (blocked.next_step or ""), "BLOCK 时必须给出可执行的清理命令"


def test_preflight_temp_check_fails_open() -> None:
    """探测本身失败要降级放行，不能因为工具坏了把人锁死。"""
    # 一个"取值就会炸"的假 stats，模拟探测异常路径
    class _Broken(dict):
        def __getitem__(self, key):  # noqa: ANN001, D105
            raise RuntimeError("探测炸了")

    result = preflight.check_temp_hygiene(_Broken())
    assert result.status == preflight.WARN
    assert "降级放行" in result.detail


# ─── 5. 2026-12-16 task-262：include-legacy 真实透传、严格失败、active PID 与链接边界 ──


def _age_tree(path: Path, *, seconds: float = 5 * 3600) -> None:
    """把整棵树（含目录自身）拨旧；自底向上，保证目录 mtime 不被子项刷新。"""
    stamp = time.time() - seconds
    for current, _dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            with contextlib.suppress(OSError):
                os.utime(Path(current) / name, (stamp, stamp))
        with contextlib.suppress(OSError):
            os.utime(current, (stamp, stamp))


def _make_owned_dir(
    root: Path,
    name: str,
    *,
    marker_text: str | None = "owner=test\n",
    age_seconds: float | None = 5 * 3600,
) -> Path:
    path = root / name
    path.mkdir(parents=True)
    if marker_text is not None:
        (path / hygiene.OWNER_MARKER).write_text(marker_text, encoding="utf-8")
    (path / "payload.bin").write_bytes(b"x" * 512)
    if age_seconds is not None:
        _age_tree(path, seconds=age_seconds)
    return path


def _make_legacy_dir(root: Path, name: str, *, age_seconds: float | None = 5 * 3600) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "payload.bin").write_bytes(b"l" * 512)
    if age_seconds is not None:
        _age_tree(path, seconds=age_seconds)
    return path


def _make_junction(link: Path, target: Path) -> bool:
    """在 fixture 内造真实 junction（Windows 无需管理员）或目录 symlink。"""
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, check=False, timeout=20,
        )
        return result.returncode == 0 and os.path.lexists(link)
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        return False
    return os.path.islink(link)


def _active_text(pid: int, *, updated: float | None = None) -> str:
    lines = [f"pid={pid}"]
    if updated is not None:
        lines.append(f"updated={updated:.3f}")
    return "\n".join(lines) + "\n"


def _pid_in_tasklist(pid: int) -> bool:
    if os.name != "nt":
        return Path(f"/proc/{pid}").exists()
    result = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        capture_output=True, check=False, timeout=20,
    )
    text = (result.stdout or b"").decode("ascii", errors="ignore")
    return f'","{pid}","' in text


def _find_nonexistent_pid() -> int:
    """找到 WinAPI 与 tasklist 双重证实「不在进程表」的 PID（绝不 kill 任何进程）。"""
    for pid in range(2_000_000, 2_000_400):
        if hygiene.pid_is_alive(pid) is False and not _pid_in_tasklist(pid):
            return pid
    pytest.skip("找不到可证实不在进程表中的 PID")


def _scratch_leftovers(root: Path) -> list[Path]:
    return [p for p in root.iterdir() if p.name.startswith(scoped.SCRATCH_PREFIX)]


def test_scoped_main_forwards_include_legacy_flag(monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    original_run_scoped = scoped.run_scoped

    def fake_run_scoped(pytest_args, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append({"pytest_args": list(pytest_args), **kwargs})
        return 0

    monkeypatch.setattr(scoped, "run_scoped", fake_run_scoped)
    assert scoped.main(["tests/regression/test_temp_hygiene.py", "-q", "--include-legacy"]) == 0
    assert calls[-1]["include_legacy"] is True, "main 解析了 --include-legacy 却没传给 run_scoped"
    assert "--include-legacy" not in calls[-1]["pytest_args"]
    assert scoped.main(["tests/regression/test_temp_hygiene.py", "-q"]) == 0
    assert calls[-1]["include_legacy"] is False
    default = inspect.signature(original_run_scoped).parameters["include_legacy"].default
    assert default is False


def test_scoped_default_keeps_legacy_unknown_foreign_and_plain_file(tmp_path: Path) -> None:
    legacy = _make_legacy_dir(tmp_path, "vd-r3-old")
    foreign = _make_legacy_dir(tmp_path, "someone-elses-cache")
    foreign_owner_png = tmp_path / "vd-foo-with-owner-png"
    foreign_owner_png.mkdir()
    (foreign_owner_png / "owner.png").write_text("owner=me\n", encoding="utf-8")
    _age_tree(foreign_owner_png)
    unknown = _make_legacy_dir(tmp_path, "vd-foo-no-owner")
    plain = tmp_path / "plain-file.txt"
    plain.write_bytes(b"plain")
    os.utime(plain, (time.time() - 5 * 3600, time.time() - 5 * 3600))
    owned = _make_owned_dir(tmp_path, "custom-owned-dir")
    markerless = _make_owned_dir(tmp_path, "vd-scoped-markerless", marker_text=None)

    code = scoped.run_scoped(
        [], runner=lambda env, args: 0, temp_dir=tmp_path, prune_older_than_minutes=60
    )
    assert code == 0
    assert not owned.exists(), "默认（无 legacy 开关）仍应清掉有主/前缀 owned 的旧根"
    assert not markerless.exists(), "纯前缀 owned（无 marker）是既有约定"
    assert legacy.exists(), "未开 include_legacy 时按名字猜的 legacy 必须保留"
    assert foreign.exists() and foreign_owner_png.exists(), "别的程序目录/owner.png 不算我们的"
    assert unknown.exists() and plain.exists(), "普通文件与 vd-foo-no-owner 必须保留"
    assert _scratch_leftovers(tmp_path) == []


def test_scoped_include_legacy_cleans_only_old_legit_legacy(tmp_path: Path) -> None:
    legacy_a = _make_legacy_dir(tmp_path, "vd-r3-old")
    legacy_b = _make_legacy_dir(tmp_path, "vd-L4b-old")
    unknown = _make_legacy_dir(tmp_path, "vd-foo-no-owner")
    foreign = _make_legacy_dir(tmp_path, "someone-elses-cache")
    recent = _make_legacy_dir(tmp_path, "vd-r-recent", age_seconds=None)
    active = _make_legacy_dir(tmp_path, "vd-r-active-pid")
    (active / hygiene.ACTIVE_MARKER).write_text(
        _active_text(os.getpid(), updated=time.time() - 5 * 3600), encoding="utf-8"
    )
    _age_tree(active)

    code = scoped.run_scoped(
        [], runner=lambda env, args: 0, temp_dir=tmp_path,
        prune_older_than_minutes=60, include_legacy=True,
    )
    assert code == 0
    assert not legacy_a.exists() and not legacy_b.exists(), "开启后应清合法 legacy 前缀的旧根"
    assert unknown.exists(), "vd-foo-no-owner 不匹配有界 legacy 模式，开启也不能猜删"
    assert foreign.exists(), "别人的目录永远不动"
    assert recent.exists() and active.exists(), "recent/active 的 legacy 也必须保留"
    assert _scratch_leftovers(tmp_path) == []


def test_stale_active_pid_after_hard_kill_is_reclaimed(tmp_path: Path) -> None:
    dead_pid = _find_nonexistent_pid()
    assert hygiene.pid_is_alive(dead_pid) is False, "真实只读查询应确认 PID 不存在"
    assert not _pid_in_tasklist(dead_pid), "该 PID 不得出现在进程表"
    assert hygiene.pid_is_alive(os.getpid()) is True, "当前进程必须被查询为存活"
    stale = tmp_path / "vd-scoped-hardkilled"
    stale.mkdir()
    (stale / hygiene.OWNER_MARKER).write_text(
        "owner=scoped_pytest\npid=999\ncreated=1\n", encoding="utf-8"
    )
    (stale / hygiene.ACTIVE_MARKER).write_text(
        _active_text(dead_pid, updated=time.time() - 5 * 3600), encoding="utf-8"
    )
    (stale / "payload.bin").write_bytes(b"x" * 1024)
    _age_tree(stale)

    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False)
    assert [c.path.name for c in removed] == ["vd-scoped-hardkilled"]
    assert not os.path.lexists(stale)

    # 历史格式（plain PID 文本、无 updated）同样按死 PID + 旧 age 回收。
    stale_plain = _make_owned_dir(tmp_path, "vd-scoped-hardkilled-plain")
    (stale_plain / hygiene.ACTIVE_MARKER).write_text(str(dead_pid), encoding="utf-8")
    _age_tree(stale_plain)
    removed_plain = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False)
    assert [c.path.name for c in removed_plain] == ["vd-scoped-hardkilled-plain"]
    assert not os.path.lexists(stale_plain)


def test_alive_current_pid_and_fresh_or_future_markers_stay(tmp_path: Path) -> None:
    dead_pid = _find_nonexistent_pid()
    alive = _make_owned_dir(tmp_path, "vd-scoped-alive")
    (alive / hygiene.ACTIVE_MARKER).write_text(
        _active_text(os.getpid(), updated=time.time() - 5 * 3600), encoding="utf-8"
    )
    _age_tree(alive)

    fresh = _make_owned_dir(tmp_path, "vd-scoped-fresh-marker")
    (fresh / hygiene.ACTIVE_MARKER).write_text(
        _active_text(dead_pid, updated=time.time() - 5 * 3600), encoding="utf-8"
    )
    _age_tree(fresh)
    os.utime(fresh / hygiene.ACTIVE_MARKER, None)  # 只刚 touch 活性标记，目录仍旧

    future = _make_owned_dir(tmp_path, "vd-scoped-future-marker")
    (future / hygiene.ACTIVE_MARKER).write_text(
        _active_text(dead_pid, updated=time.time() + 24 * 3600), encoding="utf-8"
    )
    _age_tree(future)

    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False)
    assert removed == []
    assert alive.exists(), "当前 Python 进程 PID 在 active 标记里 → 一定不许删"
    assert fresh.exists(), "刚 touch 的 active 标记仍在 grace 内 → 不许删"
    assert future.exists(), "future updated 时间戳仍在 grace 内 → 不许删"


def test_active_marker_unknown_format_or_missing_pid_is_conservative(tmp_path: Path) -> None:
    bad_contents = [
        "not-a-pid\n", "updated=123\n", "", "pid=abc\n", "pid=-5\n",
        "pid=1\nunknown=2\n",
    ]
    dirs = []
    for index, content in enumerate(bad_contents):
        path = _make_owned_dir(tmp_path, f"vd-scoped-badactive-{index}")
        (path / hygiene.ACTIVE_MARKER).write_text(content, encoding="utf-8")
        _age_tree(path)
        dirs.append(path)
    unreadable = _make_owned_dir(tmp_path, "vd-scoped-badactive-bytes")
    (unreadable / hygiene.ACTIVE_MARKER).write_bytes(b"\xff\xfe\x00bad")
    _age_tree(unreadable)
    dirs.append(unreadable)
    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert removed == []
    assert all(path.exists() for path in dirs), "未知/缺 PID 的 active 标记必须保守跳过"
    assert all(hygiene._is_active(path, active_grace_seconds=0.0) for path in dirs)


def test_active_liveness_lookup_unknown_is_conservative(tmp_path: Path, monkeypatch) -> None:
    dead_pid = _find_nonexistent_pid()
    stale = _make_owned_dir(tmp_path, "vd-scoped-lookup-unknown")
    (stale / hygiene.ACTIVE_MARKER).write_text(
        _active_text(dead_pid, updated=time.time() - 5 * 3600), encoding="utf-8"
    )
    _age_tree(stale)
    monkeypatch.setattr(hygiene, "pid_is_alive", lambda pid: None)
    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert removed == []
    assert stale.exists(), "liveness 查询未知（None）时必须保守不动"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -1.0, -0.001])
def test_prune_rejects_bad_age_and_grace_without_deleting(tmp_path: Path, bad: float) -> None:
    stale = _make_owned_dir(tmp_path, "vd-scoped-param-guard")
    with pytest.raises(ValueError):
        hygiene.prune(tmp_path, older_than_minutes=bad, dry_run=False)
    with pytest.raises(ValueError):
        hygiene.prune(tmp_path, older_than_minutes=60, active_grace_seconds=bad, dry_run=False)
    assert stale.exists(), "参数非法必须 fail closed，不能先删再报错"


def test_helper_and_wrapper_reject_bad_grace_and_cli_rejects_bad_minutes(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    path = tmp_path / "helper-guard-dir"
    path.mkdir()
    for bad in (float("nan"), float("inf"), -1.0):
        with pytest.raises(ValueError):
            hygiene._is_active(path, active_grace_seconds=bad)
        with pytest.raises(ValueError):
            scoped.run_scoped(
                [], runner=lambda env, args: 0, temp_dir=tmp_path,
                prune_older_than_minutes=bad,
            )
    assert _scratch_leftovers(tmp_path) == []
    assert math.isfinite(hygiene.DEFAULT_ACTIVE_GRACE_SECONDS)
    assert hygiene.DEFAULT_ACTIVE_GRACE_SECONDS >= 0
    assert math.isfinite(hygiene.DEFAULT_OLDER_THAN_MINUTES)

    monkeypatch.setattr(hygiene, "temp_root", lambda temp_dir=None: tmp_path)
    monkeypatch.setattr(scoped.temp_hygiene, "temp_root", lambda temp_dir=None: tmp_path)
    runner_calls: list[int] = []
    monkeypatch.setattr(scoped, "_default_runner", lambda env, args: runner_calls.append(1) or 0)
    for bad in ("nan", "inf", "-inf", "-1"):
        assert hygiene.main([f"--older-than-minutes={bad}"]) != 0
        assert scoped.main([f"--prune-older-than-minutes={bad}", "tests/x.py"]) != 0
    assert hygiene.main(["--older-than-minutes", "-inf"]) != 0
    assert scoped.main(["--prune-older-than-minutes", "-inf", "tests/x.py"]) != 0
    assert runner_calls == [], "非法参数必须在创建根/跑 runner 之前拒绝"
    assert _scratch_leftovers(tmp_path) == []
    capsys.readouterr()


def test_prune_attempts_all_and_reports_cleanup_failed(tmp_path: Path, monkeypatch) -> None:
    dirs = _make_stale_owner_dirs(tmp_path, 2)
    for path in dirs:
        _age_tree(path)
    attempts: list[str] = []

    def boom(path: Path) -> None:
        attempts.append(path.name)
        raise OSError("simulated locked directory")

    monkeypatch.setattr(hygiene, "_force_rmtree", boom)
    logs: list[str] = []
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, log=logs.append)
    error = excinfo.value
    assert sorted(attempts) == sorted(path.name for path in dirs), "失败后仍必须尝试完其余候选"
    assert error.removed == [], "失败条目不得被报告为已删除"
    assert {failure.path.name for failure in error.failures} == {path.name for path in dirs}
    assert all(path.exists() for path in dirs)
    assert "cleanup_failed" in str(error)
    assert sum("cleanup_failed" in line for line in logs) >= 2


def test_prune_continues_after_one_failure_and_reports_only_real_deletes(
    tmp_path: Path, monkeypatch,
) -> None:
    dirs = _make_stale_owner_dirs(tmp_path, 2)
    for path in dirs:
        _age_tree(path)
    failing = dirs[0]
    attempts: list[str] = []
    real_rmtree = hygiene._force_rmtree

    def flaky(path: Path) -> None:
        attempts.append(path.name)
        if path.name == failing.name:
            raise OSError("simulated lock on one dir")
        real_rmtree(path)

    monkeypatch.setattr(hygiene, "_force_rmtree", flaky)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False)
    assert set(attempts) == {path.name for path in dirs}
    assert [c.path.name for c in excinfo.value.removed] == [dirs[1].name]
    assert failing.exists() and not dirs[1].exists()


def test_prune_reports_still_existing_when_delete_noops(tmp_path: Path, monkeypatch) -> None:
    stale = _make_stale_owner_dirs(tmp_path, 1)[0]
    _age_tree(stale)
    monkeypatch.setattr(hygiene, "_force_rmtree", lambda path: None)
    logs: list[str] = []
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, log=logs.append)
    assert stale.exists()
    assert excinfo.value.removed == []
    assert "cleanup_failed" in "\n".join(logs)
    assert "仍存在" in "\n".join(logs)


def test_temp_hygiene_cli_returns_nonzero_on_cleanup_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    stale = _make_stale_owner_dirs(tmp_path, 1)[0]
    _age_tree(stale)
    monkeypatch.setattr(hygiene, "temp_root", lambda temp_dir=None: tmp_path)
    monkeypatch.setattr(hygiene, "_force_rmtree", lambda path: (_ for _ in ()).throw(OSError("locked")))
    code = hygiene.main(["--older-than-minutes", "0", "--execute"])
    captured = capsys.readouterr()
    assert code != 0, "清理脚本返回码必须匹配真实失败"
    assert "cleanup_failed" in captured.out + captured.err
    assert stale.exists()


def test_scoped_cleanup_failure_is_not_reported_as_deleted(tmp_path: Path, monkeypatch, caplog) -> None:
    created: list[Path] = []

    def runner(env, args):  # noqa: ANN001, ANN202
        created.append(Path(env["VD_TEST_RUN_ROOT"]))
        return 0

    def boom(path: Path) -> None:
        raise OSError("simulated rmtree failure")

    monkeypatch.setattr(scoped.temp_hygiene, "_force_rmtree", boom)
    caplog.set_level(logging.ERROR, logger="scoped_pytest")
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        scoped.run_scoped([], runner=runner, temp_dir=tmp_path)
    root = created[0]
    assert os.path.lexists(root), "清理失败时根应留在 fixture，供事后取证"
    assert "cleanup_failed" in caplog.text
    assert "已删除运行根" not in caplog.text, "失败时绝不能日志声称已删除"
    assert root.name in str(excinfo.value)
    assert any(failure.path == root for failure in excinfo.value.failures)


def test_scoped_cleanup_failure_chains_runner_exception(tmp_path: Path, monkeypatch) -> None:
    def boom_runner(env, args):  # noqa: ANN001
        raise RuntimeError("runner exploded")

    def boom_delete(path: Path) -> None:
        raise OSError("simulated rmtree failure")

    monkeypatch.setattr(scoped.temp_hygiene, "_force_rmtree", boom_delete)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        scoped.run_scoped([], runner=boom_runner, temp_dir=tmp_path)
    assert isinstance(excinfo.value.__cause__, RuntimeError), "原异常必须保留为 cleanup 失败的 cause"
    assert "runner exploded" in str(excinfo.value.__cause__)


def test_scoped_deletes_root_on_keyboard_interrupt(tmp_path: Path) -> None:
    seen: dict[str, Path] = {}

    def interrupt(env, args):  # noqa: ANN001
        seen["root"] = Path(env["VD_TEST_RUN_ROOT"])
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scoped.run_scoped([], runner=interrupt, temp_dir=tmp_path)
    assert not os.path.lexists(seen["root"])
    assert _scratch_leftovers(tmp_path) == []


def test_scoped_root_already_gone_counts_deleted(tmp_path: Path, caplog) -> None:
    seen: dict[str, Path] = {}

    def runner(env, args):  # noqa: ANN001
        root = Path(env["VD_TEST_RUN_ROOT"])
        seen["root"] = root
        hygiene._force_rmtree(root)
        return 0

    caplog.set_level(logging.INFO, logger="scoped_pytest")
    assert scoped.run_scoped([], runner=runner, temp_dir=tmp_path) == 0
    assert not os.path.lexists(seen["root"])
    assert "按已删除计" in caplog.text


def test_scoped_normal_exit_afterchecks_deleted_root(tmp_path: Path, caplog) -> None:
    seen: dict[str, Path] = {}

    def runner(env, args):  # noqa: ANN001
        root = Path(env["VD_TEST_RUN_ROOT"])
        seen["root"] = root
        assert (root / hygiene.OWNER_MARKER).is_file()
        assert (root / hygiene.ACTIVE_MARKER).is_file()
        return 0

    caplog.set_level(logging.INFO, logger="scoped_pytest")
    assert scoped.run_scoped([], runner=runner, temp_dir=tmp_path) == 0
    assert not os.path.lexists(seen["root"]), "正常条目必须 aftercheck 根确实不存在"
    assert "已删除运行根" in caplog.text
    assert "aftercheck=not exists" in caplog.text


def test_scoped_main_returns_nonzero_on_cleanup_failure(
    tmp_path: Path, monkeypatch, caplog,
) -> None:
    monkeypatch.setattr(scoped.temp_hygiene, "temp_root", lambda temp_dir=None: tmp_path)
    monkeypatch.setattr(scoped, "_default_runner", lambda env, args: 0)
    monkeypatch.setattr(
        scoped.temp_hygiene, "_force_rmtree",
        lambda path: (_ for _ in ()).throw(OSError("simulated rmtree failure")),
    )
    caplog.set_level(logging.ERROR, logger="scoped_pytest")
    code = scoped.main(["--prune-older-than-minutes", "525600", "tests/x.py"])
    assert code != 0, "wrapper 返回码必须暴露 cleanup_failed"
    assert "cleanup_failed" in caplog.text
    assert len(_scratch_leftovers(tmp_path)) == 1, "失败根留在 fixture（由 pytest 临时体系回收）"


def test_prune_skips_unreadable_owner_marker_conservatively(tmp_path: Path) -> None:
    bad = tmp_path / "vd-scoped-bad-marker"
    bad.mkdir()
    (bad / hygiene.OWNER_MARKER).write_bytes(b"\xff\xfe\x00not-utf8")
    (bad / "payload.bin").write_bytes(b"x" * 512)
    _age_tree(bad)
    empty = tmp_path / "custom-empty-marker"
    empty.mkdir()
    (empty / hygiene.OWNER_MARKER).write_text("", encoding="utf-8")
    (empty / "payload.bin").write_bytes(b"x" * 512)
    _age_tree(empty)
    good = _make_owned_dir(tmp_path, "custom-good-marker")
    removed = hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False)
    assert [c.path.name for c in removed] == [good.name]
    assert bad.exists(), "owner 标记不可读（非 UTF-8）时必须保守跳过"
    assert empty.exists(), "空 owner 标记没有可采信事实，保守跳过"


def test_scoped_real_owned_root_with_readonly_and_junction_cleans_fully(tmp_path: Path) -> None:
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    seen: dict[str, Path] = {}

    def runner(env, args):  # noqa: ANN001
        root = Path(env["VD_TEST_RUN_ROOT"])
        seen["root"] = root
        (root / "nested" / "deep").mkdir(parents=True)
        (root / "nested" / "deep" / "data.bin").write_bytes(b"x" * 4096)
        readonly = root / "readonly.txt"
        readonly.write_text("ro", encoding="utf-8")
        os.chmod(readonly, stat.S_IREAD)
        if not _make_junction(root / "linked-victim", victim):
            pytest.skip("OS 不允许创建 junction/symlink")
        return 0

    assert scoped.run_scoped([], runner=runner, temp_dir=tmp_path) == 0
    assert not os.path.lexists(seen["root"]), "真实 owned 根（含只读文件）必须整棵删掉"
    assert victim.exists() and (victim / "keep.txt").read_text(encoding="utf-8") == "keep", (
        "树内 junction 只能删链接本身，不能跟随删到外部目标"
    )
    assert _scratch_leftovers(tmp_path) == []


def test_prune_rejects_root_and_ancestor_junctions(tmp_path: Path) -> None:
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    stale = _make_owned_dir(victim, "vd-scoped-inside-victim")
    link_root = tmp_path / "temp-link"
    if not _make_junction(link_root, victim):
        pytest.skip("OS 不允许创建 junction/symlink")

    with pytest.raises(hygiene.UnsafeTempRootError):
        hygiene.scan(link_root)
    with pytest.raises(hygiene.UnsafeTempRootError):
        hygiene.prune(link_root, older_than_minutes=0.0, dry_run=False)
    nested = link_root / "vd-scoped-inside-victim"
    with pytest.raises(hygiene.UnsafeTempRootError):
        hygiene.scan(nested), "祖先含 junction 的 root 也必须拒绝"
    with pytest.raises(OSError):
        hygiene._force_rmtree(link_root)
    called: list[int] = []
    with pytest.raises(hygiene.UnsafeTempRootError):
        scoped.run_scoped([], runner=lambda env, args: called.append(1) or 0, temp_dir=link_root)
    assert called == [], "不安全的 root 必须在建根/跑 runner 前拒绝"
    assert stale.exists() and (victim / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert _scratch_leftovers(tmp_path) == []


def test_scan_and_prune_ignore_junction_candidates(tmp_path: Path) -> None:
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    owned_link = tmp_path / "vd-scoped-junction"
    legacy_link = tmp_path / "vd-r-legacy-junction"
    if not _make_junction(owned_link, victim) or not _make_junction(legacy_link, victim):
        pytest.skip("OS 不允许创建 junction/symlink")

    assert hygiene.scan(tmp_path, include_legacy=True) == [], "junction 不得作为候选进入扫描结果"
    removed = hygiene.prune(
        tmp_path, older_than_minutes=0.0, dry_run=False, include_legacy=True
    )
    assert removed == []
    assert victim.exists() and (victim / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert os.path.lexists(owned_link) and os.path.lexists(legacy_link)


def test_prune_rejects_candidate_not_direct_child(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "nested" / "escaped-victim"
    victim.mkdir(parents=True)
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    _age_tree(victim)  # 让 active-grace 不先兜住，确保走到 shape 校验
    crafted = hygiene.Candidate(path=victim, size_bytes=1, age_seconds=10**6, reason="owned")
    monkeypatch.setattr(hygiene, "scan", lambda *args, **kwargs: [crafted])
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=0.0, dry_run=False)
    assert victim.exists() and (victim / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert excinfo.value.removed == []
    assert "直接子目录" in excinfo.value.failures[0].reason


def test_prune_rejects_leaf_swapped_to_junction_before_delete(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-race")
    probe = tmp_path / "link-probe"
    if not _make_junction(probe, victim):
        pytest.skip("OS 不允许创建 junction/symlink")
    os.rmdir(probe)
    moved = tmp_path / "renamed-original"

    def swap_then_inactive(path, *, active_grace_seconds):  # noqa: ANN001, ANN202
        os.replace(candidate, moved)
        assert _make_junction(candidate, victim)
        return False

    monkeypatch.setattr(hygiene, "_is_active", swap_then_inactive)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=0.0, dry_run=False)
    assert victim.exists() and (victim / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert moved.exists(), "被移走的原目录还在，不能假称已删除"
    assert [failure.path.name for failure in excinfo.value.failures] == ["vd-scoped-race"]


def test_scoped_refuses_root_replaced_by_foreign_directory(tmp_path: Path) -> None:
    victim = tmp_path / "victim-dir"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    seen: dict[str, Path] = {}

    def runner(env, args):  # noqa: ANN001
        root = Path(env["VD_TEST_RUN_ROOT"])
        seen["root"] = root
        moved = tmp_path / "moved-run-root"
        os.replace(root, moved)
        os.replace(victim, root)
        return 0

    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        scoped.run_scoped([], runner=runner, temp_dir=tmp_path)
    root = seen["root"]
    assert (root / "keep.txt").read_text(encoding="utf-8") == "keep", (
        "rename 进来的 foreign 目录不能被当成运行根删掉"
    )
    assert root.exists() and (tmp_path / "moved-run-root").exists()
    assert "cleanup_failed" in str(excinfo.value)


def test_scoped_refuses_root_swapped_to_junction(tmp_path: Path) -> None:
    victim = tmp_path / "victim-dir"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    seen: dict[str, Path] = {}

    def runner(env, args):  # noqa: ANN001
        root = Path(env["VD_TEST_RUN_ROOT"])
        seen["root"] = root
        moved = tmp_path / "moved-run-root"
        os.replace(root, moved)
        if not _make_junction(root, victim):
            pytest.skip("OS 不允许创建 junction/symlink")
        return 0

    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        scoped.run_scoped([], runner=runner, temp_dir=tmp_path)
    root = seen["root"]
    assert (root / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert os.path.lexists(root) and (tmp_path / "moved-run-root").exists()
    assert "cleanup_failed" in str(excinfo.value)


# ─── 6. 2026-12-16 task-264：F1 同父隔离反例、F2 有界 legacy、F3 PID 上界、F4 ACTIVE 顺序 ──


def test_include_legacy_uses_bounded_history_and_preserves_foreign_lookalikes(
    tmp_path: Path,
) -> None:
    """F2：宽前缀会误删 foreign；有界完整匹配只回收明确历史命名。"""
    legit = [
        "vd-r3", "vd-r3-old", "vd-r4b", "vd-L1b", "vd-L4b-old", "vd-M1", "vd-M3b",
        "vd-p0789k-1794887393",
    ]
    foreign = [
        "vd-random-foreign", "vd-payment-cache", "vd-LegacyApp-data", "vd-MyApp-cache",
        "vd-foo-no-owner", "someone-elses-cache",
    ]
    paths = {name: _make_legacy_dir(tmp_path, name) for name in [*legit, *foreign]}
    removed_default = hygiene.prune(
        tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0
    )
    assert removed_default == [], "未开 include_legacy 时 legacy/foreign 都不能被按名字猜删"
    assert all(path.exists() for path in paths.values())

    removed = hygiene.prune(
        tmp_path, older_than_minutes=60, dry_run=False, include_legacy=True,
        active_grace_seconds=0.0,
    )
    assert sorted(c.path.name for c in removed) == sorted(legit)
    assert all(not paths[name].exists() for name in legit), "合法历史命名应在 owner/age 检查后回收"
    for name in foreign:
        assert paths[name].exists(), f"foreign 无主目录 {name} 被宽前缀误删"
        assert (paths[name] / "payload.bin").read_bytes() == b"l" * 512


def test_oversized_malformed_pids_stay_active_and_never_call_os_kill(
    tmp_path: Path, monkeypatch,
) -> None:
    """F3：超 DWORD/未知格式 PID 必须保守 active；死亡只能由只读查询+独立缺失证明。"""
    kill_calls: list[tuple[object, ...]] = []

    def kill_trap(*args: object) -> None:
        kill_calls.append(args)
        raise AssertionError("os.kill 绝不能被调用（Windows 上可能真的终止进程）")

    monkeypatch.setattr(os, "kill", kill_trap)
    dead_pid = _find_nonexistent_pid()
    assert hygiene.pid_is_alive(os.getpid()) is True, "当前 PID 永远活着"
    assert hygiene.pid_is_alive(dead_pid) is False, "只有存在性查询+独立缺失证明才能判死"
    bad_pids: list[object] = [
        0, -1, True, False, 1.5, float("nan"), float("inf"), float("-inf"), "123", None,
        2**32, 2**32 + dead_pid, 2**32 + os.getpid(), 2**33 + dead_pid,
    ]
    for bad in bad_pids:
        assert hygiene.pid_is_alive(bad) is None, f"{bad!r} 必须返回未知，不得截断后查询 WinAPI"

    bad_markers = [
        f"pid={2**32}\n", f"pid={2**32 + dead_pid}\n", f"pid={2**32 + os.getpid()}\n",
        f"pid={2**33 + dead_pid}\n", "pid=99999999999999999999\n", "pid=１２３\n",
        "pid=²\n", "pid=0\n", "pid=-1\n", "pid=true\n",
    ]
    for index, content in enumerate(bad_markers):
        fact = hygiene._parse_active_marker(content)
        assert not fact.well_formed and fact.pid is None, content
        path = _make_owned_dir(tmp_path, f"vd-scoped-bigpid-{index}")
        (path / hygiene.ACTIVE_MARKER).write_text(
            f"{content}updated={time.time() - 5 * 3600:.3f}\n", encoding="utf-8"
        )
        _age_tree(path)
    removed = hygiene.prune(
        tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0
    )
    assert removed == [], "越界/畸形 PID 的旧 active 根不得被回收"
    bigpid_dirs = [p for p in tmp_path.iterdir() if p.name.startswith("vd-scoped-bigpid-")]
    assert len(bigpid_dirs) == len(bad_markers)
    assert all(hygiene._is_active(path, active_grace_seconds=0.0) for path in bigpid_dirs)
    assert kill_calls == [], "整个校验/回收流程不得调用 os.kill"


def test_prune_root_swap_to_junction_before_quarantine_preserves_victim(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1：root 在删除前被换成 junction → 只移动链接本身并回滚，不跟随删 victim。"""
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-root-swap")
    moved = tmp_path / "moved-original-root"
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if not state["swapped"] and Path(src) == candidate:
            state["swapped"] = True
            real_replace(candidate, moved)
            if not _make_junction(candidate, victim):
                raise OSError("无法创建 junction")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"], "探针没有触发交换：测试前提不成立"
    assert (victim / "keep.txt").read_bytes() == b"victim-keep-bytes"
    assert sorted(p.name for p in victim.iterdir()) == ["keep.txt"]
    assert os.path.lexists(candidate), "交换进来的 junction 必须回滚，不能把候选报成已删除"
    assert moved.exists() and (moved / hygiene.OWNER_MARKER).is_file()
    assert excinfo.value.removed == []
    assert [failure.path.name for failure in excinfo.value.failures] == ["vd-scoped-root-swap"]


def test_prune_root_replaced_by_foreign_directory_before_quarantine_preserves_foreign(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1：root 在隔离前被换成 foreign 目录 → device/inode 不匹配，原样回滚并 cleanup_failed。"""
    foreign = tmp_path / "foreign-root-replacement"
    foreign.mkdir()
    (foreign / "keep.txt").write_bytes(b"foreign-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-foreign-swap")
    moved = tmp_path / "moved-original-root"
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if not state["swapped"] and Path(src) == candidate:
            state["swapped"] = True
            real_replace(candidate, moved)
            real_replace(foreign, candidate)
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert (candidate / "keep.txt").read_bytes() == b"foreign-keep-bytes"
    assert sorted(p.name for p in candidate.iterdir()) == ["keep.txt"]
    assert moved.exists() and (moved / hygiene.OWNER_MARKER).is_file()
    assert excinfo.value.removed == []


def test_prune_child_swap_to_junction_before_quarantine_preserves_victim(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1：子目录隔离前被换成 junction → 链接只移动/回滚，victim 字节不变。"""
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-child-swap")
    sub = candidate / "sub"
    sub.mkdir()
    (sub / "inner.txt").write_bytes(b"inner-bytes")
    _age_tree(candidate)
    moved = tmp_path / "moved-original-sub"
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        source = Path(src)
        if (
            not state["swapped"]
            and source.name == "sub"
            and source.parent.name.startswith(".vd-quarantine-")
        ):
            state["swapped"] = True
            real_replace(source, moved)
            if not _make_junction(source, victim):
                raise OSError("无法创建 junction")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert (victim / "keep.txt").read_bytes() == b"victim-keep-bytes"
    assert sorted(p.name for p in victim.iterdir()) == ["keep.txt"]
    assert candidate.exists(), "根应回滚到原路径供取证"
    assert os.path.lexists(candidate / "sub"), "回滚后的子树位置仍是 junction，不能算删净"
    assert moved.exists() and (moved / "inner.txt").read_bytes() == b"inner-bytes"
    assert excinfo.value.removed == []
    assert [failure.path.name for failure in excinfo.value.failures] == ["vd-scoped-child-swap"]


def test_prune_root_swap_at_quarantine_scandir_preserves_victim(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1 原探针形态：lstat→scandir 窗口换 junction；隔离路径的 scandir 前后复核必须拒绝。"""
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-root-scan-swap")
    moved = tmp_path / "moved-quarantine-root"
    state = {"armed": False, "swapped": False}
    real_scandir = os.scandir
    real_replace = os.replace
    original_active = hygiene._is_active

    def scandir_hook(path="."):  # noqa: ANN001, ANN202
        target = Path(os.fspath(path))
        if (
            state["armed"]
            and not state["swapped"]
            and target.parent == tmp_path
            and target.name.startswith(".vd-quarantine-dir-")
        ):
            state["swapped"] = True
            real_replace(target, moved)
            if not _make_junction(target, victim):
                raise OSError("无法创建 junction")
        return real_scandir(path)

    def active_arm(path, *, active_grace_seconds):  # noqa: ANN001, ANN202
        if Path(path) == candidate:
            state["armed"] = True
        return original_active(path, active_grace_seconds=active_grace_seconds)

    monkeypatch.setattr(os, "scandir", scandir_hook)
    monkeypatch.setattr(hygiene, "_is_active", active_arm)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert (victim / "keep.txt").read_bytes() == b"victim-keep-bytes"
    assert sorted(p.name for p in victim.iterdir()) == ["keep.txt"]
    assert os.path.lexists(candidate)
    assert moved.exists() and (moved / hygiene.OWNER_MARKER).is_file()
    assert excinfo.value.removed == []
    assert [failure.path.name for failure in excinfo.value.failures] == ["vd-scoped-root-scan-swap"]


def test_prune_nested_dir_swap_at_quarantine_scandir_preserves_victim(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1 子目录版本：嵌套隔离目录在 scandir 窗口被换 junction，victim 必须原样保留。"""
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-nested-scan")
    sub = candidate / "sub"
    sub.mkdir()
    (sub / "inner.txt").write_bytes(b"inner-bytes")
    _age_tree(candidate)
    moved = tmp_path / "moved-nested-quarantine"
    state = {"swapped": False}
    real_scandir = os.scandir
    real_replace = os.replace

    def scandir_hook(path="."):  # noqa: ANN001, ANN202
        target = Path(os.fspath(path))
        if (
            not state["swapped"]
            and target.name.startswith(".vd-quarantine-dir-")
            and target.parent.name.startswith(".vd-quarantine-dir-")
        ):
            state["swapped"] = True
            real_replace(target, moved)
            if not _make_junction(target, victim):
                raise OSError("无法创建 junction")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert (victim / "keep.txt").read_bytes() == b"victim-keep-bytes"
    assert sorted(p.name for p in victim.iterdir()) == ["keep.txt"]
    assert candidate.exists(), "失败后根应回滚到原路径"
    assert moved.exists() and (moved / "inner.txt").read_bytes() == b"inner-bytes"
    assert excinfo.value.removed == []


def test_prune_leaf_swap_to_junction_at_unlink_preserves_victim(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1 叶子替换：待删文件在被 unlink 前换成 junction → 无论是否中止都不得跟随/不删 victim。"""
    if os.name != "nt":
        pytest.skip("句柄级删除只在 Windows 分支执行")
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-leaf-swap")
    real_delete = hygiene._windows_delete_verified_file
    state = {"swapped": False}

    def delete_hook(path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        target = Path(os.fspath(path))
        if (
            not state["swapped"]
            and target.parent.name.startswith(".vd-quarantine-dir-")
            and target.name.startswith(".vd-quarantine-file-")
        ):
            state["swapped"] = True
            os.unlink(target)
            if not _make_junction(target, victim):
                raise OSError("无法创建 junction")
        return real_delete(path, **kwargs)

    monkeypatch.setattr(hygiene, "_windows_delete_verified_file", delete_hook)
    try:
        removed = hygiene.prune(
            tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0
        )
    except hygiene.CleanupFailedError as error:
        assert error.removed == []
        assert candidate.exists(), "失败时必须回滚原路径供取证"
    else:
        assert [c.path.name for c in removed] == ["vd-scoped-leaf-swap"]
        assert not os.path.lexists(candidate)
    assert state["swapped"]
    assert (victim / "keep.txt").read_bytes() == b"victim-keep-bytes"
    assert sorted(p.name for p in victim.iterdir()) == ["keep.txt"]


def test_prune_leaf_replaced_by_junction_before_quarantine_preserves_victim(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1 叶子替换（隔离前）：payload 在 os.replace 前变成 junction → 隔离后类型不匹配即回滚。"""
    victim = tmp_path / "victim-keep"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-leaf-replace")
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        source = Path(src)
        if (
            not state["swapped"]
            and source.name == "payload.bin"
            and source.parent.name.startswith(".vd-quarantine-dir-")
        ):
            state["swapped"] = True
            os.unlink(source)
            if not _make_junction(source, victim):
                raise OSError("无法创建 junction")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert (victim / "keep.txt").read_bytes() == b"victim-keep-bytes"
    assert sorted(p.name for p in victim.iterdir()) == ["keep.txt"]
    assert candidate.exists(), "失败后根应回滚到原路径"
    assert os.path.lexists(candidate / "payload.bin")
    assert excinfo.value.removed == []


def test_prune_leaf_replaced_by_victim_hardlink_preserves_bytes(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1 叶子身份变化：叶子被换成指向 victim 文件的 hardlink → 隔离后 inode 不匹配即回滚。"""
    victim = tmp_path / "victim-hardlink"
    victim.mkdir()
    precious = victim / "precious.bin"
    precious.write_bytes(b"precious-victim-bytes")
    try:
        probe = tmp_path / "link-probe.bin"
        os.link(precious, probe)
        os.unlink(probe)
    except OSError:
        pytest.skip("文件系统不支持硬链接")
    precious_identity = (precious.stat().st_dev, precious.stat().st_ino)
    candidate = _make_owned_dir(tmp_path, "vd-scoped-hardlink-swap")
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        source = Path(src)
        if (
            not state["swapped"]
            and source.name == "payload.bin"
            and source.parent.name.startswith(".vd-quarantine-dir-")
        ):
            state["swapped"] = True
            os.unlink(source)
            os.link(precious, source)
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert precious.read_bytes() == b"precious-victim-bytes"
    assert sorted(p.name for p in victim.iterdir()) == ["precious.bin"]
    assert (precious.stat().st_dev, precious.stat().st_ino) == precious_identity
    assert candidate.exists()
    assert excinfo.value.removed == []


def test_prune_rejects_new_unknown_child_during_delete(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1 新/未知子项：删除过程中目录里多出未在快照中的项 → 立即中止并回滚。"""
    if os.name != "nt":
        pytest.skip("句柄级删除只在 Windows 分支执行")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-unknown-child")
    real_delete = hygiene._windows_delete_verified_file
    state = {"injected": False}

    def delete_hook(path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        target = Path(os.fspath(path))
        if (
            not state["injected"]
            and target.parent.name.startswith(".vd-quarantine-dir-")
            and target.name.startswith(".vd-quarantine-file-")
        ):
            state["injected"] = True
            (target.parent / "unknown-child.bin").write_bytes(b"unknown-bytes")
        return real_delete(path, **kwargs)

    monkeypatch.setattr(hygiene, "_windows_delete_verified_file", delete_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["injected"]
    assert candidate.exists()
    matches = list(candidate.rglob("unknown-child.bin"))
    assert len(matches) == 1 and matches[0].read_bytes() == b"unknown-bytes"
    assert excinfo.value.removed == []
    assert "未知子项" in excinfo.value.failures[0].reason


def test_prune_failure_restores_original_names_and_leaf_bytes(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1 失败回滚：删除失败时隔离项必须回滚到原路径/原名，字节保留且 cleanup_failed。"""
    candidate = _make_owned_dir(tmp_path, "vd-scoped-locked")
    payload_bytes = (candidate / "payload.bin").read_bytes()
    real_unlink = os.unlink

    def unlink_trap(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        target = Path(os.fspath(path))
        if target.name.startswith(".vd-quarantine-file-"):
            raise PermissionError("injected unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink_trap)
    if os.name == "nt":
        def handle_delete_trap(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise PermissionError("injected handle delete failure")

        monkeypatch.setattr(hygiene, "_windows_delete_verified_file", handle_delete_trap)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert candidate.exists()
    assert (candidate / hygiene.OWNER_MARKER).is_file()
    assert (candidate / "payload.bin").read_bytes() == payload_bytes
    assert excinfo.value.removed == []
    assert not any(p.name.startswith(".vd-quarantine-") for p in tmp_path.iterdir())


def test_scoped_swap_between_validations_preserves_foreign_active_and_keep(
    tmp_path: Path, monkeypatch,
) -> None:
    """F4：第一次校验→第二次校验间换成 foreign 目录；foreign ACTIVE/keep 都不得被提前删除。"""
    foreign = tmp_path / "foreign-with-active"
    foreign.mkdir()
    (foreign / "keep.txt").write_bytes(b"foreign-keep-bytes")
    (foreign / hygiene.ACTIVE_MARKER).write_text(
        f"pid={os.getpid()}\nupdated={time.time():.3f}\ntoken=foreign\n", encoding="utf-8"
    )
    seen: dict[str, Path] = {}
    moved = tmp_path / "moved-our-root"
    real_assert = scoped._assert_owned_run_root
    calls = {"count": 0}

    def assert_then_swap(base, root, token):  # noqa: ANN001, ANN202
        result = real_assert(base, root, token)
        calls["count"] += 1
        if calls["count"] == 1:
            seen["root"] = root
            os.replace(root, moved)
            os.replace(foreign, root)
        return result

    monkeypatch.setattr(scoped, "_assert_owned_run_root", assert_then_swap)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        scoped.run_scoped([], runner=lambda env, args: 0, temp_dir=tmp_path)
    root = seen["root"]
    assert calls["count"] == 1
    assert (root / "keep.txt").read_bytes() == b"foreign-keep-bytes"
    assert (root / hygiene.ACTIVE_MARKER).exists(), "foreign .vd-active 在二次校验前绝不能被 unlink"
    assert moved.exists() and (moved / hygiene.OWNER_MARKER).is_file()
    assert "cleanup_failed" in str(excinfo.value)


# ─── 7. 2026-12-16 task-267：F1a 预隔离身份清单、F1b 句柄级/身份复核删除 ──────────────


def test_prune_pre_snapshot_child_foreign_dir_preserves_victim_bytes(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1a：root 隔离前把 candidate/sub 换成 foreign 目录 → 清单不一致，回滚且字节保留。"""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-presnap-dir")
    (candidate / "sub").mkdir()
    (candidate / "sub" / "inner.txt").write_bytes(b"inner-bytes")
    _age_tree(candidate)
    moved = tmp_path / "moved-original-sub"
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if not state["swapped"] and Path(src) == candidate:
            state["swapped"] = True
            real_replace(candidate / "sub", moved)
            real_replace(victim, candidate / "sub")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert excinfo.value.removed == []
    assert candidate.exists(), "失败后 root 必须回滚"
    assert (candidate / "sub" / "keep.txt").read_bytes() == b"victim-keep-bytes", (
        "attacker 把 victim 目录 rename 进候选后，字节必须保留（随回滚位于 candidate/sub）"
    )
    assert (moved / "inner.txt").read_bytes() == b"inner-bytes"


def test_prune_pre_snapshot_child_foreign_file_preserves_victim_bytes(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1a：root 隔离前把 victim 文件换到 payload.bin → 清单身份不一致，回滚且字节保留。"""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-presnap-file")
    original_payload = (candidate / "payload.bin").read_bytes()
    moved = tmp_path / "moved-original-payload"
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if not state["swapped"] and Path(src) == candidate:
            state["swapped"] = True
            real_replace(candidate / "payload.bin", moved)
            real_replace(victim / "keep.txt", candidate / "payload.bin")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert excinfo.value.removed == []
    assert candidate.exists()
    assert (candidate / "payload.bin").read_bytes() == b"victim-keep-bytes"
    assert moved.read_bytes() == original_payload


def test_prune_snapshot_lstat_child_foreign_dir_preserves_victim_bytes(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1a：隔离后首次清单 lstat 前把 sub 换成 foreign 目录 → 清单不一致，回滚且字节保留。"""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-snaplst-dir")
    (candidate / "sub").mkdir()
    (candidate / "sub" / "inner.txt").write_bytes(b"inner-bytes")
    _age_tree(candidate)
    moved = tmp_path / "moved-original-sub"
    real_lstat = os.lstat
    real_replace = os.replace
    state = {"swapped": False}

    def lstat_hook(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        target = Path(os.fspath(path))
        if (
            not state["swapped"]
            and target.name == "sub"
            and target.parent.name.startswith(".vd-quarantine-dir-")
        ):
            state["swapped"] = True
            real_replace(target, moved)
            real_replace(victim, target)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert excinfo.value.removed == []
    assert candidate.exists()
    assert (candidate / "sub" / "keep.txt").read_bytes() == b"victim-keep-bytes"
    assert (moved / "inner.txt").read_bytes() == b"inner-bytes"


def test_prune_handle_delete_swap_to_victim_file_never_deletes_victim(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1b：删除前把 quarantine 文件换成 victim 文件 → 句柄身份复核拒绝，victim 字节保留。"""
    if os.name != "nt":
        pytest.skip("句柄级删除只在 Windows 分支执行")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-handle-victim")
    (candidate / "payload.bin").write_bytes(b"original-readable-payload")
    os.chmod(candidate / "payload.bin", stat.S_IREAD)
    _age_tree(candidate)
    payload_info = os.lstat(candidate / "payload.bin")
    payload_identity = (payload_info.st_dev, payload_info.st_ino)
    moved = tmp_path / "moved-original-payload"
    real_delete = hygiene._windows_delete_verified_file
    state = {"swapped": False}

    def delete_hook(path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        target = Path(os.fspath(path))
        if not state["swapped"] and kwargs.get("expected_identity") == payload_identity:
            state["swapped"] = True
            os.replace(target, moved)
            os.replace(victim / "keep.txt", target)
        return real_delete(path, **kwargs)

    monkeypatch.setattr(hygiene, "_windows_delete_verified_file", delete_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert excinfo.value.removed == []
    assert candidate.exists()
    assert (candidate / "payload.bin").read_bytes() == b"victim-keep-bytes"
    assert moved.read_bytes() == b"original-readable-payload"


def test_prune_handle_delete_hardlink_swap_preserves_victim_metadata(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1b：quarantine 文件被换成 victim 只读 hardlink → 身份不符，绝不 chmod/改共享 inode 属性。"""
    if os.name != "nt":
        pytest.skip("句柄级删除只在 Windows 分支执行")
    victim = tmp_path / "victim"
    victim.mkdir()
    precious = victim / "precious.bin"
    precious.write_bytes(b"precious-victim-bytes")
    os.chmod(precious, stat.S_IREAD)
    before = os.stat(precious)
    before_fact = (
        bool(before.st_mode & stat.S_IWRITE),
        getattr(before, "st_file_attributes", 0),
    )
    candidate = _make_owned_dir(tmp_path, "vd-scoped-handle-hardlink")
    (candidate / "payload.bin").write_bytes(b"original-readable-payload")
    os.chmod(candidate / "payload.bin", stat.S_IREAD)
    _age_tree(candidate)
    payload_info = os.lstat(candidate / "payload.bin")
    payload_identity = (payload_info.st_dev, payload_info.st_ino)
    moved = tmp_path / "moved-original-payload"
    real_delete = hygiene._windows_delete_verified_file
    state = {"swapped": False}

    def delete_hook(path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        target = Path(os.fspath(path))
        if not state["swapped"] and kwargs.get("expected_identity") == payload_identity:
            state["swapped"] = True
            os.replace(target, moved)
            os.link(precious, target)
        return real_delete(path, **kwargs)

    monkeypatch.setattr(hygiene, "_windows_delete_verified_file", delete_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"]
    assert excinfo.value.removed == []
    after = os.stat(precious)
    assert (bool(after.st_mode & stat.S_IWRITE), getattr(after, "st_file_attributes", 0)) == before_fact
    assert precious.read_bytes() == b"precious-victim-bytes"
    assert moved.read_bytes() == b"original-readable-payload"


def test_prune_readonly_file_deletes_via_handle_without_path_unlink_or_chmod(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1b：只读文件走句柄级属性清理+删除，不再对 quarantine 路径调用 os.unlink/os.chmod。"""
    if os.name != "nt":
        pytest.skip("句柄级删除只在 Windows 分支执行")
    candidate = _make_owned_dir(tmp_path, "vd-scoped-readonly-handle")
    os.chmod(candidate / "payload.bin", stat.S_IREAD)
    _age_tree(candidate)
    path_calls: list[tuple[str, str]] = []
    real_unlink = os.unlink
    real_chmod = os.chmod

    def unlink_trap(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        target = Path(os.fspath(path))
        if target.name.startswith(".vd-quarantine-file-"):
            path_calls.append(("unlink", target.name))
            raise AssertionError("quarantine 文件不得再走按路径 os.unlink")
        return real_unlink(path, *args, **kwargs)

    def chmod_trap(path, mode, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        target = Path(os.fspath(path))
        if target.name.startswith(".vd-quarantine-file-"):
            path_calls.append(("chmod", target.name))
            raise AssertionError("quarantine 文件不得再走按路径 os.chmod")
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink_trap)
    monkeypatch.setattr(os, "chmod", chmod_trap)
    removed = hygiene.prune(
        tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0
    )
    assert [c.path.name for c in removed] == ["vd-scoped-readonly-handle"]
    assert not os.path.lexists(candidate)
    assert path_calls == []


def test_scoped_child_swap_between_validations_preserves_foreign_bytes(
    tmp_path: Path, monkeypatch,
) -> None:
    """F1a+F4：两次归属校验间把 root/sub 换成 foreign 目录 → 清单不一致即 cleanup_failed。"""
    foreign = tmp_path / "foreign-child"
    foreign.mkdir()
    (foreign / "keep.txt").write_bytes(b"foreign-child-bytes")
    (foreign / hygiene.ACTIVE_MARKER).write_text(
        f"pid={os.getpid()}\nupdated={time.time():.3f}\ntoken=foreign\n", encoding="utf-8"
    )
    seen: dict[str, Path] = {}
    moved = tmp_path / "moved-original-sub"
    real_assert = scoped._assert_owned_run_root
    calls = {"count": 0}

    def runner(env, args):  # noqa: ANN001, ANN202
        root = Path(env["VD_TEST_RUN_ROOT"])
        seen["root"] = root
        (root / "sub").mkdir()
        (root / "sub" / "inner.bin").write_bytes(b"inner-bytes")
        return 0

    def assert_then_swap(base, root, token):  # noqa: ANN001, ANN202
        result = real_assert(base, root, token)
        calls["count"] += 1
        if calls["count"] == 1:
            os.replace(root / "sub", moved)
            os.replace(foreign, root / "sub")
        return result

    monkeypatch.setattr(scoped, "_assert_owned_run_root", assert_then_swap)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        scoped.run_scoped([], runner=runner, temp_dir=tmp_path)
    root = seen["root"]
    assert calls["count"] == 2, "第一次校验通过后第二次数值校验应发现清单已变化"
    assert (root / "sub" / "keep.txt").read_bytes() == b"foreign-child-bytes"
    assert (root / "sub" / hygiene.ACTIVE_MARKER).exists()
    assert (moved / "inner.bin").read_bytes() == b"inner-bytes"
    assert "cleanup_failed" in str(excinfo.value)


# ─── 8. 2026-12-16 task-268：scan 清单不可得必须 fail-closed（不得以 revalidation 清单为基线）──


@pytest.mark.parametrize("mode", ["scandir_perm", "lstat_enoent"])
def test_prune_scan_manifest_failure_with_revalidation_swap_fails_closed(
    tmp_path: Path, monkeypatch, mode: str,
) -> None:
    """F1a fail-open 反例：扫描清单失败 + revalidation 窗口换入 victim → 拒绝删除、字节保留。

    lstat_enoent 注入会真实 unlink 子项，从而由文件系统刷新候选目录 mtime；hook 随后把
    候选目录 mtime 还原为拨旧值，避免 `_is_active(active_grace_seconds=0.0)` 因
    `now - mtime` 的 1 ULP 负差把候选保守当 active 跳过而让本用例间歇性不进入
    manifest_unavailable 分支（只修测试注入副作用，不改产品 active/future 保护）。
    """
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"victim-keep-bytes")
    candidate = tmp_path / "vd-scoped-failopen"
    candidate.mkdir()
    (candidate / hygiene.OWNER_MARKER).write_text("owner=test\n", encoding="utf-8")
    (candidate / "sub").mkdir()
    (candidate / "sub" / "inner.txt").write_bytes(b"inner-bytes")
    (candidate / "payload.bin").write_bytes(b"p" * 64)
    (candidate / "transient.bin").write_bytes(b"transient")
    _age_tree(candidate)
    candidate_stamp_ns = (candidate.stat().st_atime_ns, candidate.stat().st_mtime_ns)
    assert time.time() - candidate.stat().st_mtime > 60, "fixture 候选目录必须先拨旧"
    moved = tmp_path / "moved-original-sub"
    real_scandir, real_lstat, real_replace = os.scandir, os.lstat, os.replace
    state = {
        "perm": False,
        "transient": False,
        "scandir_cand": 0,
        "swapped": False,
        "mtime_restored_ns": None,
    }

    def swap_now() -> None:
        state["swapped"] = True
        real_replace(candidate / "sub", moved)
        real_replace(victim, candidate / "sub")

    def scandir_hook(path="."):  # noqa: ANN001, ANN202
        target = Path(os.fspath(path))
        if target == candidate / "sub" and mode == "scandir_perm" and not state["perm"]:
            state["perm"] = True
            raise PermissionError("injected transient unreadable subdir during scan")
        if target == candidate:
            state["scandir_cand"] += 1
            if state["scandir_cand"] == 3 and not state["swapped"]:
                swap_now()
        return real_scandir(path)

    def lstat_hook(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        target = Path(os.fspath(path))
        if (
            target == candidate / "transient.bin"
            and mode == "lstat_enoent"
            and not state["transient"]
        ):
            state["transient"] = True
            os.unlink(target)
            # unlink 会把候选目录 mtime 刷成“现在”；恢复旧 mtime，确保 _is_active
            # 不会因 1 ULP 负差保守跳过候选（确定性进入 revalidation/manifest 分支）。
            os.utime(candidate, ns=candidate_stamp_ns)
            state["mtime_restored_ns"] = os.stat(candidate).st_mtime_ns
            raise FileNotFoundError(2, "injected vanished child during scan", str(target))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir_hook)
    monkeypatch.setattr(os, "lstat", lstat_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert state["swapped"], "revalidation 窗口交换未触发：测试前提不成立"
    if mode == "lstat_enoent":
        assert state["mtime_restored_ns"] == candidate_stamp_ns[1], (
            "注入 hook 必须还原候选目录旧 mtime，不得把候选刷成 active 而被跳过"
        )
        assert candidate_stamp_ns[1] < time.time_ns() - 60 * 10**9
    assert excinfo.value.removed == [], "扫描清单不可得时绝不能报告已删除"
    assert candidate.exists(), "失败后候选必须保留"
    assert (candidate / "sub" / "keep.txt").read_bytes() == b"victim-keep-bytes", (
        "victim 字节必须保留在回滚/候选位置"
    )
    assert (moved / "inner.txt").read_bytes() == b"inner-bytes"
    assert "manifest_unavailable" in excinfo.value.failures[0].reason


def test_prune_manual_candidate_without_manifest_only_allowed_in_dry_run(
    tmp_path: Path, monkeypatch,
) -> None:
    """手册 Candidate(manifest=None)：dry-run 只读盘点可保留；--execute 必须拒绝且不删。"""
    candidate = _make_owned_dir(tmp_path, "vd-scoped-manual-none")
    payload_bytes = (candidate / "payload.bin").read_bytes()
    crafted = hygiene.Candidate(
        path=candidate, size_bytes=1, age_seconds=10**6, reason="owned"
    )
    assert crafted.manifest is None
    monkeypatch.setattr(hygiene, "scan", lambda *args, **kwargs: [crafted])

    dry = hygiene.prune(
        tmp_path, older_than_minutes=0.0, dry_run=True, active_grace_seconds=0.0
    )
    assert [c.path.name for c in dry] == ["vd-scoped-manual-none"]
    assert candidate.exists(), "dry-run 只报不删"

    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=0.0, dry_run=False, active_grace_seconds=0.0)
    assert excinfo.value.removed == []
    assert candidate.exists(), "手工 Candidate(manifest=None) 不得在 execute 路径被删除"
    assert (candidate / "payload.bin").read_bytes() == payload_bytes
    assert "manifest_unavailable" in excinfo.value.failures[0].reason


def test_scan_manifest_failure_keeps_dry_run_inventory_but_execute_refuses(
    tmp_path: Path, monkeypatch,
) -> None:
    """扫描清单持续不可得：scan/dry-run 仍可只读盘点；execute 必须 fail-closed 且不删。"""
    candidate = _make_owned_dir(tmp_path, "vd-scoped-scan-fail")
    (candidate / "sub").mkdir()
    (candidate / "sub" / "inner.txt").write_bytes(b"inner-bytes")
    _age_tree(candidate)
    payload_bytes = (candidate / "payload.bin").read_bytes()
    real_scandir = os.scandir

    def scandir_hook(path="."):  # noqa: ANN001, ANN202
        target = Path(os.fspath(path))
        if target == candidate / "sub":
            raise PermissionError("persistent unreadable subdir")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_hook)
    scanned = hygiene.scan(tmp_path)
    assert [c.path.name for c in scanned] == ["vd-scoped-scan-fail"]
    assert scanned[0].manifest is None, "清单捕获失败必须显式体现为 manifest=None"
    assert scanned[0].size_bytes >= 0

    dry = hygiene.prune(
        tmp_path, older_than_minutes=60, dry_run=True, active_grace_seconds=0.0
    )
    assert [c.path.name for c in dry] == ["vd-scoped-scan-fail"], "dry-run 只读盘点可保留"
    assert candidate.exists() and (candidate / "payload.bin").read_bytes() == payload_bytes

    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        hygiene.prune(tmp_path, older_than_minutes=60, dry_run=False, active_grace_seconds=0.0)
    assert excinfo.value.removed == []
    assert candidate.exists() and (candidate / "payload.bin").read_bytes() == payload_bytes
    assert "清单" in excinfo.value.failures[0].reason


def test_scoped_swap_after_validation_preserves_foreign_active_and_keep(
    tmp_path: Path, monkeypatch,
) -> None:
    """F4：二次校验后、隔离删除前换成 foreign 目录；身份不匹配即回滚，foreign ACTIVE 保留。"""
    foreign = tmp_path / "foreign-with-active"
    foreign.mkdir()
    (foreign / "keep.txt").write_bytes(b"foreign-keep-bytes")
    (foreign / hygiene.ACTIVE_MARKER).write_text(
        f"pid={os.getpid()}\nupdated={time.time():.3f}\ntoken=foreign\n", encoding="utf-8"
    )
    seen: dict[str, Path] = {}
    moved = tmp_path / "moved-our-root"
    real_replace = os.replace
    state = {"swapped": False}

    def replace_hook(src, dst, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        source = Path(src)
        if (
            not state["swapped"]
            and source.parent == tmp_path
            and source.name.startswith(scoped.SCRATCH_PREFIX)
        ):
            state["swapped"] = True
            real_replace(source, moved)
            real_replace(foreign, source)
        return real_replace(src, dst, *args, **kwargs)

    def runner(env, args):  # noqa: ANN001, ANN202
        seen["root"] = Path(env["VD_TEST_RUN_ROOT"])
        return 0

    monkeypatch.setattr(os, "replace", replace_hook)
    with pytest.raises(hygiene.CleanupFailedError) as excinfo:
        scoped.run_scoped([], runner=runner, temp_dir=tmp_path)
    root = seen["root"]
    assert state["swapped"]
    assert (root / "keep.txt").read_bytes() == b"foreign-keep-bytes"
    assert (root / hygiene.ACTIVE_MARKER).exists(), "foreign .vd-active 必须保留"
    assert moved.exists() and (moved / hygiene.OWNER_MARKER).is_file()
    assert "cleanup_failed" in str(excinfo.value)
