"""更新子进程 `wait()` 的硬上限 + 心跳 + 锁范围（2026-12-02 audit H1）。

事故链（`.planning/audit-stall-20261202.md` H1）：

    app/web/main.py:208  returncode = process.wait()   # 无 timeout，实测一轮 45–52 分钟
    app/web/main.py:492  with _auto_update_spawn_lock: # 这把锁把整个 wait() 包住
                             run_auto_update_child(...)

子进程"活着但不动"时 `wait()` 永不返回 → 锁永不释放 → 调度器不再 tick →
`_auto_update_child_active` 永远 True（复位在 wait 之后）→ trigger 永远
`already_running` → **全程零日志**。

本文件钉住修好后的契约（全部用假 Popen，**绝不真起进程、不碰 data/**）：

1. 正常退出：`_auto_update_child_active` 复位、日志有"完成"、不误杀；
2. 子进程永不退出：超过 `_AUTO_UPDATE_CHILD_MAX_SECONDS` → `kill()` 被调用 →
   `_active` 复位 → returncode 可辨识（-9，落在 `update_child_exit_-9` 里）；
3. 心跳：`wait()` 阻塞两个心跳间隔 → 至少两条"更新子进程运行中"；
4. `Popen` 抛错：`_active` 同样复位，且走 launch_failed 回收路径；
5. 锁范围：Popen 时 `_auto_update_spawn_lock` 被持有，`wait()` 期间必须**没有**。
"""

from __future__ import annotations

import contextlib
import io
import logging
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from app.core import log_setup
from app.core import update as update_module
from app.core.storage import update_lock
from app.web import main as web_main

FAKE_PID = 424242


class FakeDuck:
    """`run_auto_update_child` 只读 `duck.db_path`，其余都不碰。"""

    db_path = Path("unused/valuedashboard.duckdb")


class FakeProcess:
    """假 Popen：等多久、退不退出、被不被杀全由用例决定。"""

    def __init__(
        self,
        *,
        returncode: int = 0,
        never_exits: bool = False,
        spin_seconds: float = 0.0,
        ignore_kill: bool = False,
    ) -> None:
        self.pid = FAKE_PID
        self.returncode = returncode
        self.never_exits = never_exits
        self.spin_seconds = spin_seconds
        self.ignore_kill = ignore_kill
        self.killed = False
        self.wait_calls: list[float | None] = []
        self.wait_with_spawn_lock: list[bool] = []

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        # 关键断言素材：wait() 期间 spawn 锁绝不能被持有（audit H1 的根因）。
        self.wait_with_spawn_lock.append(web_main._auto_update_spawn_lock.locked())
        if self.killed and not self.ignore_kill:
            return -9
        if self.never_exits:
            time.sleep(min(0.02, timeout if timeout is not None else 0.02))
            raise subprocess.TimeoutExpired(cmd="fake-auto-update", timeout=timeout)
        if self.spin_seconds:
            time.sleep(self.spin_seconds)
        return self.returncode

    def kill(self) -> None:
        self.killed = True

    def poll(self) -> int | None:
        if self.killed and not self.ignore_kill:
            return -9
        if self.never_exits or self.ignore_kill:
            return None
        return self.returncode


@dataclass
class Fakes:
    recoveries: list[dict[str, Any]] = field(default_factory=list)
    spawn_lock_states: list[bool] = field(default_factory=list)


def install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    process: FakeProcess | None = None,
    popen_error: Exception | None = None,
) -> Fakes:
    """把"起真进程 / 碰真库"全部换掉，只留 `run_auto_update_child` 的骨架。"""
    fakes = Fakes()
    monkeypatch.setattr(web_main, "_auto_update_child_active", False)
    monkeypatch.setattr(update_lock, "any_write_lock_active", lambda _db_path: False)

    class _FakeUpdater:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def _reconcile_crashed_incremental_jobs(self) -> int:
            return 0

    def _fake_recover(
        _duck: Any,
        _sqlite: Any,
        *,
        reason: str,
        expected_owner_pid: int | None = None,
    ) -> bool:
        fakes.recoveries.append({"reason": reason, "pid": expected_owner_pid})
        return True

    def _fake_popen(*_args: Any, **_kwargs: Any) -> FakeProcess:
        fakes.spawn_lock_states.append(web_main._auto_update_spawn_lock.locked())
        if popen_error is not None:
            raise popen_error
        assert process is not None
        return process

    monkeypatch.setattr(update_module, "IncrementalUpdater", _FakeUpdater)
    monkeypatch.setattr(
        log_setup, "open_child_log", lambda _path: contextlib.nullcontext(io.StringIO())
    )
    monkeypatch.setattr(web_main, "recover_interrupted_auto_update", _fake_recover)
    monkeypatch.setattr(web_main.subprocess, "Popen", _fake_popen)
    return fakes


def run_child() -> bool:
    return web_main.run_auto_update_child(FakeDuck(), object())  # type: ignore[arg-type]


def test_normal_exit_resets_active_and_logs_done(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """a) 正常退出：`_active` 复位、日志有"完成"、没被误杀。"""
    process = FakeProcess(returncode=0)
    fakes = install_fakes(monkeypatch, process=process)
    monkeypatch.setattr(web_main, "_AUTO_UPDATE_CHILD_HEARTBEAT_SECONDS", 0.05)

    with caplog.at_level(logging.INFO):
        assert run_child() is True

    assert web_main._auto_update_child_active is False
    assert process.killed is False
    assert "自动更新子进程完成 exit=0" in caplog.text
    assert "标志已复位" in caplog.text
    assert fakes.recoveries == []  # 正常退出不该走崩溃回收
    # 锁范围：Popen 时在锁内（判重 + 起进程），wait() 时必须在锁外。
    assert fakes.spawn_lock_states == [True]
    assert process.wait_with_spawn_lock == [False]


def test_hung_child_is_killed_and_returncode_is_identifiable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """b) 子进程永不退出：到上限强杀、复位、returncode 可辨识为 -9。"""
    process = FakeProcess(never_exits=True)
    fakes = install_fakes(monkeypatch, process=process)
    monkeypatch.setattr(web_main, "_AUTO_UPDATE_CHILD_MAX_SECONDS", 0.2)
    monkeypatch.setattr(web_main, "_AUTO_UPDATE_CHILD_HEARTBEAT_SECONDS", 0.02)

    with caplog.at_level(logging.INFO):
        assert run_child() is True

    assert process.killed is True, "超过上限必须强杀"
    assert web_main._auto_update_child_active is False, "强杀后 finally 必须复位"
    assert "超过上限" in caplog.text
    assert "被强杀" in caplog.text
    assert "标志已复位" in caplog.text
    assert fakes.recoveries == [
        {"reason": "update_child_exit_-9", "pid": FAKE_PID}
    ], "强杀必须用刚 reap 到的 pid 走崩溃回收"
    assert process.wait_with_spawn_lock and not any(process.wait_with_spawn_lock)


def test_heartbeat_logs_while_wait_is_blocked(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """c) wait() 一口气阻塞两个多心跳间隔 → 至少两条"更新子进程运行中"。"""
    heartbeat = 0.02
    process = FakeProcess(returncode=0, spin_seconds=heartbeat * 2.5)
    install_fakes(monkeypatch, process=process)
    monkeypatch.setattr(web_main, "_AUTO_UPDATE_CHILD_HEARTBEAT_SECONDS", heartbeat)
    monkeypatch.setattr(web_main, "_AUTO_UPDATE_CHILD_MAX_SECONDS", 5.0)

    with caplog.at_level(logging.INFO):
        assert run_child() is True

    heartbeats = [
        record.getMessage()
        for record in caplog.records
        if "更新子进程运行中" in record.getMessage()
    ]
    assert len(heartbeats) >= 2, heartbeats
    assert all(f"pid={FAKE_PID}" in line for line in heartbeats)
    assert all("（上限 5 秒）" in line for line in heartbeats)


def test_kill_timeout_never_reclaims_a_live_lock(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """b-2) kill() 没杀死、wait(30s) 也超时时，**不许**按"已 reap"回收僵尸锁。

    否则子进程还活着，父进程却把它写的 `.value-dashboard.update.lock` 删了 →
    下一次触发会以为没人持锁，可能起第二个写者。安全做法：只复位内存标志，
    锁留给"真的死掉"之后的常规回收；日志写清"仍在运行，跳过回收"。
    """
    process = FakeProcess(never_exits=True, ignore_kill=True)
    fakes = install_fakes(monkeypatch, process=process)
    monkeypatch.setattr(web_main, "_AUTO_UPDATE_CHILD_MAX_SECONDS", 0.2)
    monkeypatch.setattr(web_main, "_AUTO_UPDATE_CHILD_HEARTBEAT_SECONDS", 0.02)

    with caplog.at_level(logging.INFO):
        assert run_child() is True

    assert process.killed is True, "至少发出过 kill()"
    assert web_main._auto_update_child_active is False
    assert "放弃等待" in caplog.text
    assert "仍在运行，跳过僵尸锁回收" in caplog.text
    assert fakes.recoveries == [], "没确认退出就不许用证据模式抢锁"


def test_popen_failure_still_resets_active(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """d) 连进程都没起来（Popen 抛错）→ `_active` 也必须复位。"""
    fakes = install_fakes(monkeypatch, popen_error=OSError("spawn boom"))

    with caplog.at_level(logging.INFO):
        assert run_child() is False

    assert web_main._auto_update_child_active is False
    assert "自动更新子进程启动失败" in caplog.text
    assert "标志已复位" in caplog.text
    assert fakes.recoveries, "起不来也要走 launch_failed 回收（清僵尸状态）"
    assert fakes.recoveries[0]["reason"].startswith("update_child_launch_failed")
    assert fakes.spawn_lock_states == [True]


class _StopLoop(Exception):
    """从假 `time.sleep` 抛出，终止调度器的 `while True`。"""


class _FakeTime:
    """调度器专用假时钟：第二次 sleep 抛 `_StopLoop`。"""

    def __init__(self) -> None:
        self.sleeps = 0

    def sleep(self, _seconds: float) -> None:
        self.sleeps += 1
        if self.sleeps >= 2:
            raise _StopLoop

    def monotonic(self) -> float:
        return 1_000.0


def test_scheduler_does_not_hold_spawn_lock_while_child_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """e) 调度器调用 `run_auto_update_child` 时，spawn 锁必须是空闲的。

    旧实现是 `with _auto_update_spawn_lock: run_auto_update_child(...)` ——
    这把锁会被整个 `wait()` 一直持有。现在锁只在 Popen 那一小段里出现。
    """
    observed: list[bool] = []

    def _fake_child(*_args: Any, **_kwargs: Any) -> bool:
        observed.append(web_main._auto_update_spawn_lock.locked())
        return True

    monkeypatch.setattr(web_main, "auto_update_due_reason", lambda *_a, **_k: "raw")
    monkeypatch.setattr(web_main, "auto_update_is_due", lambda *_a, **_k: True)
    monkeypatch.setattr(web_main, "run_auto_update_child", _fake_child)
    monkeypatch.setattr(web_main, "time", _FakeTime())

    with pytest.raises(_StopLoop):
        web_main._auto_update_scheduler_loop(object(), object())  # type: ignore[arg-type]

    assert observed == [False], "调度器不许持 spawn 锁调用子进程（会把 wait() 一起包住）"


# ── 更新子进程不许经 venv trampoline 启动（2026-12-04，reports/203 §6）──────
# uv 生成的 `.venv\Scripts\python.exe` 是 47 KB 的 trampoline 存根，它会
# CREATE_NEW_CONSOLE 再拉起真正的解释器 → 子进程拿到新控制台 → 本机默认终端是
# Windows Terminal → 屏幕上多出一个可见的 Terminal 窗口（实测 13:22:26）。


def test_update_child_uses_base_interpreter_not_venv_stub(monkeypatch) -> None:
    """在 venv 里必须用 `sys._base_executable` + 补 PYTHONPATH，而不是 sys.executable。"""
    import sys as _sys
    from pathlib import Path as _Path

    from app.web import main as web_main

    fake_base = _Path(_sys.executable)  # 一定存在的可执行文件
    monkeypatch.setattr(_sys, "_base_executable", str(fake_base), raising=False)
    monkeypatch.setattr(_sys, "prefix", str(_Path(_sys.executable).parent), raising=False)
    monkeypatch.setattr(_sys, "base_prefix", "C:/definitely/not/the/same", raising=False)
    monkeypatch.setattr(web_main, "is_frozen_runtime", lambda: False)

    interpreter, env = web_main._update_child_interpreter()

    assert interpreter == str(fake_base), "必须用真实解释器，不能是 venv 存根"
    assert env.get("VIRTUAL_ENV"), "必须把 venv 前缀传给子进程"
    # PYTHONPATH 只在 venv 真有 site-packages 时才补（本仓库的 venv 有）
    site = _Path(_sys.prefix) / "Lib" / "site-packages"
    if site.is_dir():
        assert "site-packages" in env.get("PYTHONPATH", "")


def test_update_child_keeps_sys_executable_when_not_in_venv(monkeypatch) -> None:
    """不在 venv 里（或 frozen）时保持原样，别把解释器换成别的东西。"""
    import sys as _sys

    from app.web import main as web_main

    monkeypatch.setattr(_sys, "prefix", "X:/same", raising=False)
    monkeypatch.setattr(_sys, "base_prefix", "X:/same", raising=False)
    monkeypatch.setattr(web_main, "is_frozen_runtime", lambda: False)

    interpreter, env = web_main._update_child_interpreter()

    assert interpreter == _sys.executable
    assert env == {}


def test_auto_update_command_returns_extra_env() -> None:
    """`_auto_update_command()` 必须把额外环境变量带出来给 Popen 用。"""
    from app.web import main as web_main

    cmd, project_root, extra_env = web_main._auto_update_command()

    assert cmd[1:4] == ["-m", "app.cli.main", "data"]
    assert isinstance(extra_env, dict)
    assert project_root.is_dir()
