"""多进程池的 worker 不许弹终端窗口（2026-12-04，reports/205）。

事故：`StatisticsBuilder.rebuild_incremental` 用 `ProcessPoolExecutor(max_workers=12)`；
Windows 的 spawn 走 `_winapi.CreateProcess(..., creationflags=0, ...)`，而更新子进程本身是
DETACHED（无控制台）→ 每个 worker 被**新分配一个控制台** → 本机默认终端是
Windows Terminal → **一次弹出十几个 "Terminal" 窗口**（25ms 采样实录：14:16:23
6×`CASCADIA_HOSTING_WINDOW_CLASS` + 6×属主为 python 的 `PseudoConsoleWindow`）。

修法：`spawn_workers_without_console()` 给 spawn 的 `CreateProcess` 补
`CREATE_NO_WINDOW`（控制台对象照建，但永不显示窗口）。实测补丁前后 6 worker：
6 个可见窗口 → **0 个**。
"""

from __future__ import annotations

import os

import pytest

from app.core import statistics as stats_module

CREATE_NO_WINDOW = 0x08000000


def test_context_patches_and_restores_create_process(monkeypatch) -> None:
    """进入上下文要打补丁，退出必须还原（不许污染进程内其它 spawn）。"""
    if os.name != "nt":
        pytest.skip("仅 Windows 有多进程 spawn 的控制台问题")

    import multiprocessing.popen_spawn_win32 as spawn_win32

    calls: list[int] = []

    def fake_create_process(app, cmd, pa, ta, inherit, flags, env, cwd, si):  # noqa: ANN001
        calls.append(flags or 0)
        return (None, None, 1234, 5678)

    monkeypatch.setattr(spawn_win32._winapi, "CreateProcess", fake_create_process, raising=False)
    original = spawn_win32._winapi.CreateProcess

    with stats_module.spawn_workers_without_console():
        patched = spawn_win32._winapi.CreateProcess
        assert patched is not original, "上下文期间必须换成补丁版"
        patched(None, None, None, None, False, 0, None, None, None)
        patched(None, None, None, None, False, 0x00000010, None, None, None)

    assert spawn_win32._winapi.CreateProcess is original, "退出后必须还原"
    assert calls[0] & CREATE_NO_WINDOW, "flags=0 时要补上 CREATE_NO_WINDOW"
    assert calls[1] & CREATE_NO_WINDOW and calls[1] & 0x00000010, "已有 flags 要按位或，不能覆盖"


def test_context_is_safe_off_windows(monkeypatch) -> None:
    """非 Windows 平台必须是 no-op（不能因为引用 win32 模块而炸）。"""
    monkeypatch.setattr(stats_module.os, "name", "posix", raising=False)
    with stats_module.spawn_workers_without_console():
        pass  # 不抛即通过


def test_statistics_pool_is_wrapped() -> None:
    """结构断言：ProcessPoolExecutor 必须在 `spawn_workers_without_console()` 里创建。"""
    from pathlib import Path

    src = (Path(stats_module.__file__)).read_text(encoding="utf-8")
    idx = src.index("ProcessPoolExecutor(")
    window = src[max(0, idx - 300) : idx]
    assert "spawn_workers_without_console()" in window, (
        "创建进程池时必须包在 spawn_workers_without_console() 里，否则一次弹十几个终端窗口"
    )
