"""靶向测试的**唯一**入口：临时根的生命周期由这个脚本保证，不靠人记得。

## 为什么必须走这个入口（`reports/149`）

靶向测试的标准写法一直是：
```bash
RUN="$(mktemp -d)/vd-xxx" && mkdir -p "$RUN/tmp"
VD_ENV=test VD_TEST_RUN_ROOT="$RUN" ... pytest <files> -q --basetemp="$RUN/tmp"
```
**没有一行负责删。** 19 小时累积 455 个目录 / 74 GB，`%TEMP%` 到 107 GB，
全量回归因为磁盘满报出 50 个 `No space left on device` —— 看起来像代码塌了。

手写 `try/finally` 也救不了：这段命令是**复制粘贴**到 bash 里的，
一旦 agent 中途被打断、超时 killed、或忘了写 `rm -rf`，就漏一次。
**能保证的做法只有一个：把创建与删除放进同一个进程的 `finally`。**

## 2026-12-16（task-262）补强

- `--include-legacy` 真的透传到 `run_scoped(..., include_legacy=...)` → `prune`，不再静默吞掉。
- 清理只用 `temp_hygiene._force_rmtree` 严格删除；删除后 aftercheck `not lexists(root)`；
  校验 owner token / 直接子目录 / 非 reparse；失败记 `cleanup_failed` 并抛 `CleanupFailedError`
  （runner 原本的异常保留为 cause），CLI 返回非零；不再有 `ignore_errors=True` 的假"已删除"。
- `keep=True` 是显式保留请求：只记"已保留、未删除"，不计入删除，也不假装成功清理。

## 用法

```bash
# 跑几个文件（自动建根、跑完必删、顺带回收历史残留）
uv run --locked python scripts/scoped_pytest.py tests/regression/test_foo.py -q

# 传任何 pytest 参数都行（`--basetemp` 由脚本自己管，别再手写）
uv run --locked python scripts/scoped_pytest.py tests/regression -q -k "roce and not slow"

# 只想看看现在堆了多少（不跑测试）
uv run --locked python scripts/scoped_pytest.py --temp-report
```

它每次开跑前会**顺手回收**空闲超过 N 分钟的旧 scratch 根（默认 120 分钟），
所以即使上一次被硬杀，下一次运行也会自己收拾干净 —— **自愈**，不依赖"记得清"。
"""

from __future__ import annotations

import argparse
import logging
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _entry in (str(PROJECT_ROOT), str(SCRIPTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import temp_hygiene  # noqa: E402  （scripts/ 已在 sys.path 上）

logger = logging.getLogger("scoped_pytest")

SCRATCH_PREFIX = "vd-scoped-"
DEFAULT_PRUNE_OLDER_THAN_MINUTES = 120.0


def _make_run_root(base: Path | None = None, *, token: str | None = None) -> Path:
    """建一个**带拥有者标记**的运行根（清理脚本靠这个标记认领）。"""
    run_token = token or uuid.uuid4().hex
    root = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=str(base) if base else None))
    (root / temp_hygiene.OWNER_MARKER).write_text(
        f"owner=scoped_pytest\npid={os.getpid()}\ntoken={run_token}\ncreated={time.time():.3f}\n",
        encoding="utf-8",
    )
    # `.vd-active` 是"正在跑，别删"的信号；清扫按 PID/updated 核验，finally 里先摘掉再删整棵。
    (root / temp_hygiene.ACTIVE_MARKER).write_text(
        f"pid={os.getpid()}\nupdated={time.time():.3f}\ntoken={run_token}\n",
        encoding="utf-8",
    )
    return root


def _default_runner(env: dict[str, str], pytest_args: list[str]) -> int:
    completed = subprocess.run(  # noqa: S603 - 参数由调用方给定，本脚本就是测试入口
        [sys.executable, "-m", "pytest", *pytest_args],
        cwd=str(PROJECT_ROOT),
        env=env,
        check=False,
    )
    return completed.returncode


def _assert_owned_run_root(base: Path, root: Path, token: str) -> None:
    """删除前校验：直接子目录 + 非链接/重解析 + owner token 匹配（防 rename 后误删）。"""
    if not temp_hygiene._is_direct_child(base, root):
        raise temp_hygiene.UnsafePathError(f"运行根不是临时根的直接子目录: {root}")
    if not root.name.startswith(SCRATCH_PREFIX) or root.name in temp_hygiene.SCRATCH_PREFIXES:
        raise temp_hygiene.UnsafePathError(f"运行根名字不符合 scratch 前缀: {root.name!r}")
    temp_hygiene._validate_temp_root(base)
    if not os.path.lexists(root):
        return
    info = os.lstat(root)
    if temp_hygiene._stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise temp_hygiene.UnsafePathError(f"运行根已变成链接/非目录，拒绝删除: {root}")
    marker_state, marker_text = temp_hygiene._owner_marker_fact(root)
    if marker_state != "valid":
        raise temp_hygiene.UnsafePathError(
            f"运行根 owner 标记缺失/不可读（{marker_state}），拒绝删除: {root}"
        )
    if not temp_hygiene._owner_marker_has_token(marker_text, token):
        raise temp_hygiene.UnsafePathError(
            "运行根 owner token 不匹配（目录可能被 rename/替换），拒绝删除"
        )


def _cleanup_failure(root: Path, reason: str, elapsed: float) -> temp_hygiene.CleanupFailedError:
    logger.error(
        "[scoped_pytest] cleanup_failed 运行根 %s 未被删除：%s（耗时 %.1fs）",
        root, reason, elapsed,
    )
    return temp_hygiene.CleanupFailedError([temp_hygiene.CleanupFailure(root, reason)])


def _cleanup_run_root(base: Path, root: Path, *, token: str, elapsed: float) -> None:
    """严格删除运行根：失败/仍存在/链接替换都显式抛 CleanupFailedError。"""
    if not os.path.lexists(root):
        logger.info("运行根已不存在（按已删除计，aftercheck=not exists）：%s（耗时 %.1fs）", root.name, elapsed)
        return
    try:
        _assert_owned_run_root(base, root, token)
    except Exception as error:  # noqa: BLE001 - 任何校验拒绝都必须成为显式清理失败
        reason = f"清理前校验失败：{type(error).__name__}: {error}"
        raise _cleanup_failure(root, reason, elapsed) from error

    with_errors = ""
    try:
        (root / temp_hygiene.ACTIVE_MARKER).unlink(missing_ok=True)
    except OSError as error:
        with_errors = f"（删活性标记失败：{error}）"
    try:
        # 摘掉活性标记后再核验一次（防校验→删除之间的替换/rename）。
        _assert_owned_run_root(base, root, token)
    except Exception as error:  # noqa: BLE001
        reason = f"清理前二次校验失败：{type(error).__name__}: {error}"
        raise _cleanup_failure(root, reason, elapsed) from error
    try:
        temp_hygiene._force_rmtree(root)
    except Exception as error:  # noqa: BLE001 - 删除异常不得被包装成已删除
        if not os.path.lexists(root):
            logger.info(
                "已删除运行根 %s（aftercheck=not exists；删除时抛出 %s，但目录已不存在；耗时 %.1fs）",
                root.name, error, elapsed,
            )
            return
        reason = f"删除异常：{type(error).__name__}: {error}"
        raise _cleanup_failure(root, reason, elapsed) from error
    if not os.path.lexists(root):
        logger.info("已删除运行根 %s（aftercheck=not exists；耗时 %.1fs）%s", root.name, elapsed, with_errors)
        return
    reason = "aftercheck 失败：目录仍存在或已被替换（not root.exists 为假）"
    raise _cleanup_failure(root, reason, elapsed)


def run_scoped(
    pytest_args: list[str],
    *,
    runner=None,
    temp_dir: str | Path | None = None,
    prune_older_than_minutes: float = DEFAULT_PRUNE_OLDER_THAN_MINUTES,
    keep: bool = False,
    include_legacy: bool = False,
) -> int:
    """建根 → 跑 → **无论成败都严格删根**。返回 pytest 退出码。

    `runner(env, args) -> int` 可注入（测试用），默认起子进程跑 pytest。
    `include_legacy` 透传给开跑前的 `temp_hygiene.prune`（默认 False，绝不静默吞参数）。
    清理失败时抛 `temp_hygiene.CleanupFailedError`（runner 原异常保留为 cause）；
    `keep=True` 是显式保留请求，只记录保留、不声称删除。
    """
    older = temp_hygiene._validate_nonnegative_finite(
        prune_older_than_minutes, name="prune_older_than_minutes"
    )
    base = temp_hygiene._normalised_temp_root(temp_dir)
    temp_hygiene._validate_temp_root(base)
    if not base.is_dir():
        raise FileNotFoundError(f"临时根不存在或不是目录: {base}")
    # 自愈：先回收历史残留（含上一次被硬杀留下的），再建自己的。
    reclaimed = temp_hygiene.prune(
        base,
        older_than_minutes=older,
        include_legacy=include_legacy,
        dry_run=False,
        log=logger.info,
    )
    if reclaimed:
        logger.info(
            "回收历史 scratch 根 %d 个 / %s",
            len(reclaimed),
            temp_hygiene.human_gb(sum(c.size_bytes for c in reclaimed)),
        )

    token = uuid.uuid4().hex
    root = _make_run_root(base, token=token)
    pytest_tmp = root / "pytest-tmp"
    pytest_tmp.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        VD_ENV="test",
        VD_TEST_RUN_ROOT=str(root),
        VD_DUCKDB_PATH=str(root / "valuedashboard.duckdb"),
        VD_SQLITE_PATH=str(root / "valuedashboard.sqlite"),
        PYTHONIOENCODING="utf-8",
    )
    args = ["--basetemp", str(pytest_tmp), *pytest_args]
    runner = runner or _default_runner
    started = time.perf_counter()
    try:
        return runner(env, args)
    finally:
        # ↓ 这一段是**唯一**保证删除的地方：正常返回、异常、KeyboardInterrupt 都会走到。
        elapsed = time.perf_counter() - started
        active_error = sys.exc_info()[1]
        if keep:
            logger.warning(
                "已保留运行根（--keep / keep=True 显式请求，未删除）：%s —— 用完请自己 `rm -rf`", root
            )
        else:
            try:
                _cleanup_run_root(base, root, token=token, elapsed=elapsed)
            except temp_hygiene.CleanupFailedError as cleanup_error:
                if active_error is not None and active_error is not cleanup_error:
                    raise cleanup_error from active_error
                raise


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(
        description="跑靶向测试并保证删除临时根（唯一推荐入口）",
        add_help=True,
    )
    parser.add_argument("--temp-report", action="store_true",
                        help="只报告 %%TEMP%% 与 scratch 占用，不跑测试")
    parser.add_argument("--prune-older-than-minutes", type=float,
                        default=DEFAULT_PRUNE_OLDER_THAN_MINUTES,
                        help="开跑前回收空闲超过 N 分钟的旧 scratch 根（默认 120）")
    parser.add_argument("--include-legacy", action="store_true",
                        help="回收时连历史上手搓的 vd-*/vdbatch-* 一起清")
    parser.add_argument("--keep", action="store_true",
                        help="⚠ 调试用：保留运行根（默认必删）")
    known, pytest_args = parser.parse_known_args(
        temp_hygiene._normalise_cli_float_option(argv, "--prune-older-than-minutes")
    )

    if known.temp_report:
        try:
            stats = temp_hygiene.usage()
        except temp_hygiene.UnsafeTempRootError as error:
            print(f"[scoped_pytest] 拒绝执行：{error}", file=sys.stderr)
            return 2
        print(
            f"%TEMP% 合计 {temp_hygiene.human_gb(stats['temp_root_bytes'])} / "
            f"{int(stats['temp_root_dirs'])} 个目录；"
            f"我们造的 {temp_hygiene.human_gb(stats['scratch_bytes'])} / "
            f"{int(stats['scratch_dirs'])} 个"
        )
        return 0

    if not pytest_args:
        parser.error("至少要给一个 pytest 目标（或用 --temp-report）")

    try:
        return run_scoped(
            pytest_args,
            prune_older_than_minutes=known.prune_older_than_minutes,
            keep=known.keep,
            include_legacy=known.include_legacy,
        )
    except (temp_hygiene.InvalidParameterError, temp_hygiene.UnsafeTempRootError) as error:
        print(f"[scoped_pytest] 拒绝执行：{error}", file=sys.stderr)
        return 2
    except temp_hygiene.CleanupFailedError as error:
        print(f"[scoped_pytest] cleanup_failed：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
