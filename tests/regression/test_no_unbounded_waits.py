"""不许有无上限的等待（2026-12-02，reports/202 §8.3）。

静态审计（`.planning/audit-stall-20261202.md`）点名的两处结构性风险：
1. `DuckDBStore._write_lock` 的超时检查原来只写在 `except FileExistsError` 分支末尾，
   而两条 `continue`（清僵尸锁 / 清损坏锁）会在**检查之前**跳回循环顶部 ——
   两个进程反复抢同一把锁文件时可以无限自旋；
2. `BaoStockAdapter` 用 `with self._fetch_lock:` 把**网络 IO** 包在锁里，
   其它线程只能无限等（`manager.py` 反向等这把锁）。

这两处都是"结构位置"问题（不是取值问题），所以用**结构断言**钉住：
真正的回归会立刻出现在断言里，而不用等到线上偶发卡死才被发现。
"""

from __future__ import annotations

import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_write_lock_checks_deadline_before_any_continue() -> None:
    """`_write_lock` 的超时判断必须在 `try` 之前（循环顶部），不能只在 except 分支里。"""
    src = (REPO / "app/core/storage/duckdb_store.py").read_text(encoding="utf-8")
    start = src.index("def _write_lock(")
    body = src[start : src.index("def ", src.index("yield", start))]
    deadline_check = body.index("if time.monotonic() > deadline:")
    first_try = body.index("try:", body.index("while True:"))
    assert deadline_check < first_try, (
        "超时检查必须在循环顶部（try 之前）：放在 except 分支里时，"
        "两条 continue 会绕过它 → 锁文件被反复重建时可以无限自旋"
    )
    # 并且只应出现一次（旧实现的那份应当已被删除，避免"两处判断"漂移）
    assert body.count("if time.monotonic() > deadline:") == 1


def test_baostock_lock_acquisition_has_budget() -> None:
    """baostock 会话锁必须带预算获取，不许再 `with self._fetch_lock:` 跑网络 IO。"""
    from app.core.adapters import baostock_adapter as bs

    assert bs._BAOSTOCK_LOCK_WAIT_SECONDS > 0
    src = Path(bs.__file__).read_text(encoding="utf-8")
    assert "_fetch_lock.acquire(timeout=" in src, "必须用带预算的 acquire"
    assert "with self._fetch_lock:" not in src, "不许再用无上限的 with 持锁跑网络 IO"
    assert "_fetch_lock.release()" in src, "拿到锁必须有配对的 release"


def test_fetch_request_remaining_seconds_is_clamped() -> None:
    """baostock 的等待预算就来自这里：默认值、剩余值、已过期三种边界。"""
    from app.core.adapters.base import FetchRequest

    req = FetchRequest(data_type="price_daily", stock_codes=["000001"])
    assert req.remaining_seconds(120.0) == 120.0
    req.extra_params["deadline_monotonic"] = time.monotonic() + 5
    assert 0 < req.remaining_seconds(120.0) <= 5.0
    req.extra_params["deadline_monotonic"] = time.monotonic() - 1
    assert req.remaining_seconds(120.0) == 0.0


# ── 不许给子进程新分配控制台（2026-12-04，reports/203 §6）──────────────────
# 父进程没有控制台时（更新子进程用 DETACHED_PROCESS 起），Windows 会给控制台子
# 程序**新分配**一个控制台；本机默认终端是 Windows Terminal → 屏幕上多一个可见
# 的 "Terminal" 窗口（实测 13:27:46 更新启动同一秒，属主是 `git`）。
# 所以 app/ 里所有 spawn 都必须显式带 DETACHED_PROCESS（或由调用方保证有控制台）。


def test_all_subprocess_spawns_suppress_console() -> None:
    """`app/` 下每一处真实调用 subprocess.run/Popen 都要带 creationflags。"""
    import ast

    offenders: list[str] = []
    for path in sorted((REPO / "app").rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr in {"run", "Popen"}
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
            ):
                continue
            if not any(kw.arg == "creationflags" for kw in node.keywords):
                offenders.append(f"{path.relative_to(REPO)}:{node.lineno}")
    assert not offenders, (
        "这些 subprocess 调用没带 creationflags：父进程无控制台时会给子进程新分配"
        "一个控制台，在本机（默认终端 = Windows Terminal）就会弹窗："
        + chr(10) + "  " + (chr(10) + "  ").join(offenders)
    )


def test_git_spawn_uses_detached_process() -> None:
    """`shared_data_roots()` 里的 `git rev-parse` 必须 DETACHED（只要 stdout，不要控制台）。"""
    src = (REPO / "app/core/storage/path_policy.py").read_text(encoding="utf-8")
    start = src.index('["git", "rev-parse"')
    window = src[start : start + 700]
    assert "DETACHED_PROCESS" in window, "git 子进程必须用 DETACHED_PROCESS，否则会弹终端窗口"
