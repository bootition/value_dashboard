"""行为契约：子进程日志按大小轮转 + 已知第三方噪音抑制。

背景（主控实测 2026-11，见 ``app/core/log_setup.py`` 模块 docstring）：
``data/logs/auto-update-child.log`` 39 天长到 108.9 MB / 142 万行，因为它是
自动更新子进程 stdout 的重定向目标、打开方式是完全不轮转的 ``open("a")``。

全部用例只用 ``tmp_path``：不联网、不碰 ``data/`` 正式库、不起子进程。
"""

from __future__ import annotations

import logging
import warnings
from pathlib import Path

from app.core.log_setup import open_child_log, silence_known_noise

_PANDAS_COPY_MESSAGE = r"A value is being set on a copy of a slice"


def test_open_child_log_appends_without_rotation_under_limit(tmp_path: Path) -> None:
    """文件小于上限时不轮转，且保持追加语义（旧内容不丢）。"""
    path = tmp_path / "auto-update-child.log"
    path.write_text("旧内容\n", encoding="utf-8")

    with open_child_log(path, max_bytes=1024) as handle:
        handle.write("新内容\n")

    assert path.read_text(encoding="utf-8") == "旧内容\n新内容\n"
    assert not (tmp_path / "auto-update-child.log.1").exists()


def test_open_child_log_rotates_oversized_file_and_rebuilds_empty(tmp_path: Path) -> None:
    """超限时生成 ``.1``、原文件重建为空，新写入落在新文件里。"""
    path = tmp_path / "auto-update-child.log"
    oversized = ("历史行" * 50) + "\n"
    path.write_text(oversized, encoding="utf-8")
    assert path.stat().st_size > 100

    with open_child_log(path, max_bytes=100, backups=3) as handle:
        # 打开时已经轮转完毕：当前文件是新建的空文件。
        assert path.exists()
        assert path.stat().st_size == 0
        handle.write("轮转后的新内容\n")

    backup = tmp_path / "auto-update-child.log.1"
    assert backup.exists()
    assert backup.read_text(encoding="utf-8") == oversized
    assert path.read_text(encoding="utf-8") == "轮转后的新内容\n"


def test_open_child_log_keeps_at_most_backups_history_files(tmp_path: Path) -> None:
    """``backups=2`` 时最多只留 ``.1`` / ``.2`` 两份历史，``.3`` 永不出现。"""
    path = tmp_path / "auto-update-child.log"

    for round_index in range(4):
        path.write_text(f"第{round_index}轮\n" + "x" * 200, encoding="utf-8")
        with open_child_log(path, max_bytes=100, backups=2) as handle:
            handle.write(f"新{round_index}\n")

    assert (tmp_path / "auto-update-child.log.1").exists()
    assert (tmp_path / "auto-update-child.log.2").exists()
    assert not (tmp_path / "auto-update-child.log.3").exists()


def test_silence_known_noise_is_idempotent() -> None:
    """连调两次不重复加 warnings 过滤器，httpx/httpcore 级别都是 WARNING。"""
    silence_known_noise()
    filters_after_first = len(warnings.filters)
    silence_known_noise()

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    assert len(warnings.filters) == filters_after_first

    matched = [
        entry
        for entry in warnings.filters
        if entry[0] == "ignore"
        and getattr(entry[1], "pattern", None) == _PANDAS_COPY_MESSAGE
    ]
    assert len(matched) == 1
