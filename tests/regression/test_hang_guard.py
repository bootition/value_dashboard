"""卡死守卫必须真的会开火（2026-12-02，reports/202 §8.2）。

守卫实现：`tests/support/hang_guard.py`（标准库 `threading.Timer` + `faulthandler`
+ `os._exit(97)`）。这里只测**机制本身**：会不会按时开火、能不能被取消、
`VD_TEST_TIMEOUT=0` 时是否完全关闭。不真跑挂死进程 —— 那会把测试进程打死，
且子进程里 conftest 的隔离要求会让用例脆得没有价值。
"""

from __future__ import annotations

import time

from tests.support import hang_guard


def test_configured_timeout_reads_env(monkeypatch) -> None:
    monkeypatch.delenv("VD_TEST_TIMEOUT", raising=False)
    assert hang_guard.configured_timeout() == hang_guard.DEFAULT_TIMEOUT_SECONDS
    monkeypatch.setenv("VD_TEST_TIMEOUT", "42")
    assert hang_guard.configured_timeout() == 42.0
    monkeypatch.setenv("VD_TEST_TIMEOUT", "0")
    assert hang_guard.configured_timeout() == 0.0
    monkeypatch.setenv("VD_TEST_TIMEOUT", "不是数字")
    assert hang_guard.configured_timeout() == hang_guard.DEFAULT_TIMEOUT_SECONDS
    monkeypatch.setenv("VD_TEST_TIMEOUT", "-5")
    assert hang_guard.configured_timeout() == 0.0


def test_guard_fires_after_timeout() -> None:
    """到点必须开火，并且带上 nodeid 与超时秒数。"""
    fired: list[tuple[str, float]] = []
    guard = hang_guard.HangGuard(
        "tests/x.py::test_bad", timeout=0.2,
        on_abort=lambda nodeid, secs: fired.append((nodeid, secs)),
    )
    guard.start()
    time.sleep(0.6)
    guard.cancel()
    assert fired == [("tests/x.py::test_bad", 0.2)]


def test_guard_cancel_prevents_fire() -> None:
    """正常结束路径 cancel 之后不许再开火（否则会误杀下一条用例）。"""
    fired: list[str] = []
    with hang_guard.HangGuard("t", timeout=0.2, on_abort=lambda n, _s: fired.append(n)):
        pass
    time.sleep(0.5)
    assert fired == []


def test_guard_disabled_when_timeout_zero() -> None:
    guard = hang_guard.HangGuard("t", timeout=0, on_abort=lambda n, _s: None)
    guard.start()
    assert guard.armed is False
    guard.cancel()


def test_default_abort_exits_with_97(monkeypatch) -> None:
    """默认动作必须 `os._exit(97)`（scoped_pytest 靠这个退出码判失败）。"""
    captured: list[int] = []
    monkeypatch.setattr(hang_guard.os, "_exit", lambda code: captured.append(code))
    monkeypatch.setattr(hang_guard.faulthandler, "dump_traceback", lambda **_k: None)
    hang_guard.default_abort("tests/x.py::test_bad", 300.0)
    assert captured == [hang_guard.EXIT_CODE == 97 and 97]
