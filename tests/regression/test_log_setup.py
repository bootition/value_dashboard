"""行为契约：子进程日志按大小轮转 + 已知第三方噪音抑制。

背景（主控实测 2026-11，见 ``app/core/log_setup.py`` 模块 docstring）：
``data/logs/auto-update-child.log`` 39 天长到 108.9 MB / 142 万行，因为它是
自动更新子进程 stdout 的重定向目标、打开方式是完全不轮转的 ``open("a")``。

全部用例只用 ``tmp_path``：不联网、不碰 ``data/`` 正式库、不起子进程。
"""

from __future__ import annotations

import json
import logging
import warnings
from pathlib import Path

import pytest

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


# ─────────────────────────────────────────────────────────────────────────────
# 2) CLI 把逐股 results 压成摘要（reports/197 §4：整份 report 占日志 61%）
# ─────────────────────────────────────────────────────────────────────────────

def _sample_update_report() -> dict:
    """一份形状与 ``IncrementalUpdater`` 真报告一致的最小样本。"""
    return {
        "status": "partial",
        "started_at": "2026-11-30T09:00:00+00:00",
        "finished_at": "2026-11-30T09:31:07+00:00",
        "steps": {
            "business_overview": {
                "status": "partial",
                "targeted": 3,
                "succeeded": 2,
                "failed": 1,
                "failed_codes": ["600519"],
                "results": {
                    "000001": {"status": "success", "rows": 12},
                    "000002": {"status": "success", "rows": 12},
                    "600519": {"status": "failed", "error": "timeout"},
                },
            },
        },
    }


def test_compact_update_report_summarizes_results_and_keeps_other_fields() -> None:
    """逐股 results → {count, status_counts, sample_codes}；其它字段原样保留。"""
    from app.cli.main import _compact_update_report

    report = _sample_update_report()
    compacted = _compact_update_report(report)

    step = compacted["steps"]["business_overview"]
    assert step["results"] == {
        "count": 3,
        "status_counts": {"success": 2, "failed": 1},
        "sample_codes": ["000001", "000002", "600519"],
    }
    # 其它字段（含 step 级与报告级标量）原样保留。
    assert step["status"] == "partial"
    assert step["targeted"] == 3
    assert step["failed"] == 1
    assert step["failed_codes"] == ["600519"]
    assert compacted["status"] == "partial"
    assert compacted["finished_at"] == "2026-11-30T09:31:07+00:00"
    # 纯函数：入参不被就地改写（调用方可能还要用原报告）。
    assert set(report["steps"]["business_overview"]["results"]) == {
        "000001", "000002", "600519",
    }


def test_compact_update_report_keeps_steps_without_results_unchanged() -> None:
    """没有 results（或 report 压根没有 steps）时结构一个字都不改。"""
    from app.cli.main import _compact_update_report

    report = {
        "status": "success",
        "steps": {
            "stock_list": {"status": "success", "added": 0},
            "prices": {"status": "success", "updated": 4417},
        },
    }
    assert _compact_update_report(report) == report

    no_steps = {"status": "skipped", "reason": "another_update_running"}
    assert _compact_update_report(no_steps) == no_steps


def test_compact_update_report_summarizes_list_results_by_code() -> None:
    """results 是 list 时同样压：count 用条数，sample_codes 取元素里的代码。"""
    from app.cli.main import _compact_update_report

    report = {
        "status": "success",
        "steps": {
            "dividends": {
                "status": "success",
                "results": [
                    {"stock_code": "000001", "status": "success"},
                    {"stock_code": "000002", "status": "skipped"},
                ],
            },
        },
    }
    results = _compact_update_report(report)["steps"]["dividends"]["results"]

    assert results == {
        "count": 2,
        "status_counts": {"success": 1, "skipped": 1},
        "sample_codes": ["000001", "000002"],
    }


def test_compacted_report_keeps_protocol_command_and_error_semantics() -> None:
    """压缩不改 ``make_response("data.update", …)`` 的 command 名与状态推导。"""
    from app.cli.main import _compact_update_report
    from app.cli.protocol import make_response

    report = _sample_update_report()
    before = make_response("data.update", report)
    after = make_response("data.update", _compact_update_report(report))

    assert after["command"] == before["command"] == "data.update"
    assert after["result"]["status"] == before["result"]["status"] == "partial"
    assert after["result"]["error_code"] is None

    failed = make_response(
        "data.update", _compact_update_report({"status": "failed", "steps": {}})
    )
    assert failed["result"]["status"] == "error"


# ─────────────────────────────────────────────────────────────────────────────
# 3) 子进程入口也必须降噪 + DuckDB 持锁噪音压成一行
# ─────────────────────────────────────────────────────────────────────────────

def test_configure_update_logging_silences_third_party_noise() -> None:
    """``python -m app.cli.main``（自动更新子进程）也要把 httpx 降到 WARNING。

    上一轮只在 ``app/web/main.py::run_server()`` 里调 ``silence_known_noise()``，
    子进程漏了：httpx 逐请求 INFO 占 auto-update-child.log 的 12.2%。
    """
    from app.cli import main as cli_main

    root = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    original_handlers = root.handlers[:]
    original_level = root.level
    original_httpx_level = httpx_logger.level
    original_httpcore_level = httpcore_logger.level
    root.handlers.clear()
    httpx_logger.setLevel(logging.NOTSET)
    httpcore_logger.setLevel(logging.NOTSET)
    filters_before = len(warnings.filters)
    try:
        cli_main._configure_update_logging()

        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
        # 降噪只动 warnings 过滤器与这两个 logger：最多各加一条过滤器。
        assert len(warnings.filters) - filters_before <= 1
    finally:
        root.handlers[:] = original_handlers
        root.setLevel(original_level)
        httpx_logger.setLevel(original_httpx_level)
        httpcore_logger.setLevel(original_httpcore_level)


def test_lock_noise_summary_is_one_line_without_process_path() -> None:
    """DuckDB 的三行锁消息压成一行，且不打印持锁进程的路径 / PID。"""
    from app.core.storage.duckdb_store import DuckDBReadLockedError, _one_line_lock_reason

    raw = (
        r'IO Error: Cannot open file "D:\proj\data\valuedashboard.duckdb": '
        "另一个程序正在使用此文件，进程无法访问。\n"
        "\n"
        "File is already open in \n"
        r"C:\Users\q\AppData\Roaming\uv\python\cpython-3.12.12\python.exe (PID 42368)"
    )
    summary = _one_line_lock_reason(DuckDBReadLockedError(raw))

    assert "\n" not in summary
    assert "另一个程序正在使用此文件" in summary
    for banned in ("File is already open in", "python.exe", "PID", "AppData"):
        assert banned not in summary, f"日志摘要不应包含 {banned!r}: {summary}"


@pytest.mark.parametrize(
    ("argv", "expected_command"),
    [
        (["data", "update"], "data.update"),
        (["data", "auto-update", "run"], "data.auto-update.run"),
    ],
)
def test_cli_echoes_compacted_report(
    argv: list[str], expected_command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两条把报告写进 auto-update-child.log 的命令都必须输出压缩后的报告。"""
    from typer.testing import CliRunner

    import app.core.update as update_module
    from app.cli import main as cli_main

    class _FakeUpdater:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def run_incremental_update(self, max_stocks: int = 0) -> dict:
            return _sample_update_report()

    class _FakeController:
        def run_once(self, *, max_stocks: int = 0) -> dict:
            return _sample_update_report()

    monkeypatch.setattr(cli_main, "_database_context", lambda: (None, None, None))
    monkeypatch.setattr(update_module, "IncrementalUpdater", _FakeUpdater)
    monkeypatch.setattr(cli_main, "_auto_update_controller", lambda: _FakeController())
    # 子进程日志配置会装 root handler / 开 faulthandler，测试里不需要。
    monkeypatch.setattr(cli_main, "_configure_update_logging", lambda: None)

    result = CliRunner().invoke(cli_main.app, argv)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["command"] == expected_command
    step = payload["result"]["data"]["steps"]["business_overview"]
    assert step["status"] == "partial"
    assert step["results"] == {
        "count": 3,
        "status_counts": {"success": 2, "failed": 1},
        "sample_codes": ["000001", "000002", "600519"],
    }
    # 逐股明细本身不再进 stdout（= 运维日志）。
    assert '"rows"' not in result.stdout
