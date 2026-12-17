"""行为契约：子进程日志按大小轮转 + 已知第三方噪音抑制。

背景（主控实测 2026-11，见 ``app/core/log_setup.py`` 模块 docstring）：
``data/logs/auto-update-child.log`` 39 天长到 108.9 MB / 142 万行，因为它是
自动更新子进程 stdout 的重定向目标、打开方式是完全不轮转的 ``open("a")``。

全部用例只用 ``tmp_path``：不联网、不碰 ``data/`` 正式库、不起子进程。
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import app.core.log_setup as log_setup
from app.core.log_setup import open_child_log, silence_known_noise

#: 过滤器里那条 message 前缀（**从这里取**，不手抄第二个副本：文案改了用例要跟着改，
#: 但"用例里的字面量和实现里的字面量不一致"本身就该红）。
_PANDAS_COPY_MESSAGE = log_setup._PANDAS_COPY_WARNING

#: pandas 2.x 的**真实** message（实测 2.3.3：``_check_setitem_copy`` 拼的 ``t``
#: 第一个字符就是换行）。只把 ``being`` 换成 ``trying to be`` 仍然匹配不上这条。
_REAL_PANDAS_COPY_WARNING = (
    "\nA value is trying to be set on a copy of a slice from a DataFrame.\n"
    "Try using .loc[row_indexer,col_indexer] = value instead\n\n"
    "See the caveats in the documentation: https://pandas.pydata.org/pandas-docs/"
    "stable/user_guide/indexing.html#returning-a-view-versus-a-copy"
)

#: 旧版 pandas 的文案（不带句号的 "being set" 形态）。
_OLD_PANDAS_COPY_WARNING = "\nA value is being set on a copy of a slice from a DataFrame"

#: 心跳与外部守护（``scripts/watch_service.py``）的契约：行内必须有 ``[heartbeat]``
#: 前缀与 ``pid=<数字>``；``seq=`` / ``at=`` 是本项目自己的判活唯一标记。
_HEARTBEAT_LINE_RE = re.compile(
    r"\[heartbeat\] pid=(\d+) seq=(\d+) at=(\S+) threads=(\d+) 运行中"
)

#: 外部守护的行首时间戳正则（与 ``scripts/watch_service.py::LOG_TIMESTAMP_RE`` 同源）。
_EXTERNAL_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:[.,]\d{1,6})?")

#: 外部守护取进程号的正则（与 ``scripts/watch_service.py::HEARTBEAT_PID_RE`` 同源）。
_EXTERNAL_PID_RE = re.compile(r"pid=(\d+)")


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
    """连调三次不重复加 warnings 过滤器，httpx/httpcore 级别都是 WARNING。

    清单是**混合**的（message 前缀 / akshare 模块 / pandas category），所以幂等
    必须**逐条**判：按"总条数"判会漏装，按"有没有加过"判会重复装。
    """
    silence_known_noise()
    filters_after_first = len(warnings.filters)
    silence_known_noise()
    silence_known_noise()

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    assert len(warnings.filters) == filters_after_first, "重复调用不许再叠过滤器"

    # 清单里每一条都真的装上了，且**每条只有一份**。
    for spec in log_setup._noise_filters():
        assert log_setup._has_noise_filter(*spec), f"漏装过滤器 {spec!r}"
    matched = [
        entry
        for entry in warnings.filters
        if entry[0] == "ignore"
        and getattr(entry[1], "pattern", None) == _PANDAS_COPY_MESSAGE
    ]
    assert len(matched) == 1, "pandas 文案前缀那条只许有一份"


# ─────────────────────────────────────────────────────────────────────────────
# 1b) pandas SettingWithCopyWarning：两种文案 + **前导换行**都要吞掉
#
# 事故形态（2026-12 实测）：过滤器写的是 ``A value is being set on a copy of a
# slice``，而 pandas 抛的是 ``A value is trying to be set on ...``，前缀正则
# 永远匹配不上 → 一轮更新的 stderr 1103 行里有 960 行（87%）是这条噪音。
# 而且 pandas 的 message **以换行开头**，只换词也仍然匹配不上。
# ─────────────────────────────────────────────────────────────────────────────


def test_silence_known_noise_swallows_both_pandas_copy_warnings() -> None:
    """现行文案 + 旧版文案（含前导换行、不含前导换行）都必须被吞掉。"""
    silence_known_noise()

    with warnings.catch_warnings(record=True) as caught:
        warnings.warn(_REAL_PANDAS_COPY_WARNING, UserWarning, stacklevel=1)
        warnings.warn(_OLD_PANDAS_COPY_WARNING, UserWarning, stacklevel=1)
        warnings.warn(
            "A value is trying to be set on a copy of a slice from a DataFrame.",
            UserWarning,
            stacklevel=1,
        )
        warnings.warn(
            "A value is being set on a copy of a slice", UserWarning, stacklevel=1
        )
        warnings.warn("不相关的第三方 warning 必须照抛", UserWarning, stacklevel=1)

    messages = [str(item.message) for item in caught]
    assert messages == ["不相关的第三方 warning 必须照抛"], (
        "两种文案都该被吞、无关 warning 该照抛；实际留下: " + repr(messages)
    )


def test_copy_warning_filters_do_not_swallow_unrelated_warnings() -> None:
    """反面对照：别的警告类型 / 别的 akshare 之外模块的 FutureWarning 不许受影响。"""
    silence_known_noise()

    with warnings.catch_warnings(record=True) as caught:
        warnings.warn("some unrelated RuntimeWarning", RuntimeWarning, stacklevel=1)
        warnings.warn_explicit(
            "我们自己的升级信号",
            FutureWarning,
            "app/core/update_parts/prices_step.py",
            1,
            module="app.core.update_parts.prices_step",
        )

    messages = [str(item.message) for item in caught]
    assert messages == ["some unrelated RuntimeWarning", "我们自己的升级信号"], messages


def test_silence_known_noise_swallows_akshare_future_warning_only() -> None:
    """akshare 内部的 FutureWarning（第三方弃用提示）压掉，**按模块**收窄。"""
    silence_known_noise()

    akshare_module = "akshare.stock_fundamental.stock_gbjg_em"
    with warnings.catch_warnings(record=True) as caught:
        warnings.warn_explicit(
            "akshare 内部弃用提示", FutureWarning, "stock_gbjg_em.py", 1,
            module=akshare_module,
        )
        warnings.warn_explicit(
            "我们自己的升级信号", FutureWarning, "prices_step.py", 2,
            module="app.core.update_parts.prices_step",
        )

    messages = [str(item.message) for item in caught]
    assert messages == ["我们自己的升级信号"], messages


def test_copy_warning_category_filter_uses_already_loaded_pandas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pandas 已在 ``sys.modules`` 时按 **category** 装一条（不猜文案，也不 import）。"""

    class _FakeSettingWithCopyWarning(UserWarning):
        """冒充 ``pandas.errors.SettingWithCopyWarning``（措辞未知也能认出来）。"""

    fake_pandas = SimpleNamespace(
        errors=SimpleNamespace(SettingWithCopyWarning=_FakeSettingWithCopyWarning)
    )
    monkeypatch.setitem(sys.modules, "pandas", fake_pandas)

    assert (
        log_setup._loaded_setting_with_copy_warning() is _FakeSettingWithCopyWarning
    ), "从 sys.modules 里取不到 category，过滤器清单就少一条"
    silence_known_noise()

    with warnings.catch_warnings(record=True) as caught:
        # 措辞完全陌生：只有按 category 认人才能吞掉。
        warnings.warn("pandas 哪天又改了措辞", _FakeSettingWithCopyWarning, stacklevel=1)
        warnings.warn("不相关的第三方 warning 必须照抛", UserWarning, stacklevel=1)

    messages = [str(item.message) for item in caught]
    assert messages == ["不相关的第三方 warning 必须照抛"], messages


def test_silence_known_noise_never_imports_pandas(monkeypatch: pytest.MonkeyPatch) -> None:
    """既有硬约束：启动路径上不许为了装过滤器去 import pandas（太重）。"""
    real_pandas = sys.modules.pop("pandas", None)
    try:
        silence_known_noise()
        assert "pandas" not in sys.modules, "silence_known_noise 不许 import pandas"
        assert log_setup._loaded_setting_with_copy_warning() is None
        # 取不到 category 时，message 前缀那条仍然要在（否则等于没降噪）。
        assert log_setup._has_noise_filter(_PANDAS_COPY_MESSAGE, Warning, "")
    finally:
        if real_pandas is not None:
            # 不能用 monkeypatch.setitem：它记录的是 pop 之后的“缺失”，teardown
            # 会把真实 pandas 再从 sys.modules 删掉，后续重新 import 会拿到半初始化
            # 模块（akshare/_pandas_datetime_CAPI 缺失）。直接恢复原对象。
            sys.modules["pandas"] = real_pandas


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
        filters_after_first = len(warnings.filters)
        cli_main._configure_update_logging()  # 幂等：再跑一次不许继续叠

        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
        # 降噪只动 warnings 过滤器与这两个 logger：增量不超过清单条数，
        # 且第二次调用一条都不许再加（幂等）。
        assert len(warnings.filters) - filters_before <= len(log_setup._noise_filters())
        assert filters_after_first == len(warnings.filters)
        for spec in log_setup._noise_filters():
            assert log_setup._has_noise_filter(*spec), f"漏装过滤器 {spec!r}"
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


# ─────────────────────────────────────────────────────────────────────────────
# 4) 日志链路守护（reports/199 §1：Web 进程日志静默死亡 75 分钟，服务却正常）
#
# 事故形态：`start.bat` 用 `2>>data\logs\start.log` 把 stderr 重定向到文件，写不
# 进去时 logging **静默失败**——进程继续服务，日志 0 字节且没人知道。这组用例钉死
# 四条契约：心跳真的落盘、链路死了自动切兜底并报警、只起一个线程、异常不许杀死线程。
# ─────────────────────────────────────────────────────────────────────────────


class _NoFlushFileHandler(logging.Handler):
    """故意不 flush 的 handler：模拟"字节还压在缓冲里、文件里还读不到"。

    守护线程的判据是**回读主日志末尾找本轮 seq 标记**，所以它必须在心跳之后显式
    flush；少了那一步，正常链路也会被误判成已死。这个 handler 让"flush 有没有做"
    变成可观测的差异。
    """

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.stream = path.open("a", encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        self.stream.write(self.format(record) + "\n")  # 刻意不 flush

    def flush(self) -> None:
        self.stream.flush()

    def close(self) -> None:
        try:
            self.stream.close()
        finally:
            super().close()


class _BlackholeHandler(logging.Handler):
    """写入即丢弃：模拟"handler 还在、日志却一个字节都没进 start.log"。

    刻意不碰任何文件——判活回读因此走 ``内容未落盘``（文件读得到、没有本轮心跳），
    而不是 ``判活回读失败``（文件读不到）。
    """

    def __init__(self) -> None:
        super().__init__()
        self.seen = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.seen += 1  # 收下就丢，绝不落盘

    def flush(self) -> None:  # 黑洞没有缓冲可刷
        return None


class _RootLogSink:
    """把 root logger 的落盘目标换成 tmp 文件，用例结束**精确摘掉自己加的那些**。

    不能"删掉所有不在快照里的 handler"：pytest 的日志捕获 handler 是按阶段增删的，
    误关它会让后续用例的 caplog 静默失效。
    """

    def __init__(self) -> None:
        self.root = logging.getLogger()
        self.original_level = self.root.level
        self.attached: list[logging.Handler] = []

    def attach(self, handler: logging.Handler) -> logging.Handler:
        handler.setFormatter(logging.Formatter("%(message)s"))
        self.root.addHandler(handler)
        self.root.setLevel(logging.INFO)
        self.attached.append(handler)
        return handler

    def file_sink(self, path: Path) -> logging.Handler:
        return self.attach(logging.FileHandler(path, mode="a", encoding="utf-8"))

    def detach_all(self) -> None:
        for handler in self.attached:
            self.root.removeHandler(handler)
            handler.close()
        self.attached.clear()
        self.root.setLevel(self.original_level)


@pytest.fixture()
def log_env() -> Iterator[tuple[ModuleType, _RootLogSink]]:
    """守护线程 + root 落盘目标的隔离区（全部走 ``tmp_path``，不碰 ``data/logs``）。"""
    import app.core.log_setup as log_setup

    log_setup._stop_log_watchdog()  # 回收上一个用例可能漏下的线程 / 兜底 handler
    sink = _RootLogSink()
    try:
        yield log_setup, sink
    finally:
        log_setup._stop_log_watchdog()
        sink.detach_all()


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> bool:
    """等到 ``predicate()`` 为真；守护线程是异步的，不能靠固定 sleep 猜。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_watchdog_heartbeat_lands_in_start_log(
    tmp_path: Path, log_env: tuple[ModuleType, _RootLogSink]
) -> None:
    """判据 1：心跳必须真的写进 ``start.log``（写 + **显式 flush** 都生效）。

    handler 故意不 flush：这行字节能在 0.3s 内落到文件里，只可能是守护线程自己
    flush 出来的。缺了 flush，"守护在跑"就是假象——正是 reports/199 §1 那个形态。
    """
    log_setup, sink = log_env
    start_log = tmp_path / "start.log"
    sink.attach(_NoFlushFileHandler(start_log))

    log_setup.start_log_watchdog(start_log, interval=0.05)

    thread = log_setup._watchdog_thread
    assert thread is not None, "start_log_watchdog 必须真的起线程"
    assert thread.name == "vd-log-watchdog"
    assert thread.daemon is True, "守护线程不能拖住进程退出"

    assert _wait_until(lambda: "[heartbeat]" in _read(start_log)), "0.3s 内必须有心跳"
    time.sleep(0.3)  # 跑够几轮：证明是循环心跳，不是一次性打印
    log_setup._stop_log_watchdog()

    text = _read(start_log)
    assert text.count("[heartbeat]") >= 2, text
    assert "pid=" in text and "threads=" in text
    # 新心跳必须带单调序号 + 时间戳：回读判活找的就是这个唯一标记。
    assert "seq=" in text and "at=" in text, text
    assert _HEARTBEAT_LINE_RE.search(text), f"心跳格式不合契约：{text}"
    seqs = [int(found) for found in re.findall(r"seq=(\d+)", text)]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs), f"seq 必须单调递增：{seqs}"
    # 链路是活的：绝不该装兜底 handler，更不该报警。
    assert not (tmp_path / "app-fallback.log").exists()
    assert "[日志链路失效]" not in text


def test_watchdog_does_not_false_alarm_when_size_is_stale(
    tmp_path: Path,
    log_env: tuple[ModuleType, _RootLogSink],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """判据 2（2026-12-02 17:27:28 误报的复现）：**尺寸卡死但内容正常 → 不许报警**。

    现场：pid=140600 的心跳明明写进了 ``start.log``，``stat().st_size`` 却在前后两次
    读里都是 4329755，旧判据（``after <= before``）因此装了一次摘不掉的兜底 handler，
    之后每条日志双写 ``start.log`` + ``app-fallback.log``。这里把尺寸固定成那个数字、
    让链路真的健康：判活改看内容之后必须一声不响。
    """
    log_setup, sink = log_env
    start_log = tmp_path / "start.log"
    sink.attach(_NoFlushFileHandler(start_log))
    monkeypatch.setattr(log_setup, "_current_log_size", lambda _path: 4329755)

    log_setup.start_log_watchdog(start_log, interval=0.05, grace=0.0)

    assert _wait_until(lambda: _read(start_log).count("[heartbeat]") >= 3), "心跳必须落盘"
    time.sleep(0.2)  # 多跑几轮：任何一轮误判都会留下痕迹
    log_setup._stop_log_watchdog()

    text = _read(start_log)
    assert text.count("[heartbeat]") >= 3, text
    assert "[日志链路失效]" not in text, "尺寸不是证据：内容在，就不许报警"
    assert log_setup._watchdog_fallback_handler is None, "误报一次就会装上一个摘不掉的兜底"
    assert not (tmp_path / "app-fallback.log").exists(), text


def test_watchdog_flags_dead_link_when_heartbeat_never_lands(
    tmp_path: Path, log_env: tuple[ModuleType, _RootLogSink]
) -> None:
    """判据 3：真失效（``内容未落盘``）→ 装兜底 ``RotatingFileHandler`` 并立刻报警。

    root 上只挂一个"写入即丢弃"的黑洞 handler，``start.log`` 里先放几行旧内容：
    文件读得到、却永远不会有本轮 seq —— 就是 §1 的现场（句柄还占着、服务还在
    响应，但日志 75 分钟 0 字节）。
    """
    log_setup, sink = log_env
    start_log = tmp_path / "start.log"
    start_log.write_text("旧内容：链路失效之前的心跳\n", encoding="utf-8")
    sink.attach(_BlackholeHandler())
    fallback = tmp_path / "app-fallback.log"

    log_setup.start_log_watchdog(
        start_log, interval=0.05, grace=0.0, fallback_path=fallback
    )

    assert _wait_until(lambda: "[日志链路失效]" in _read(fallback)), "必须立刻报失效"
    # 线程继续跑：后续心跳由 fallback handler 落盘（而不是线程退出）。
    assert _wait_until(lambda: _read(fallback).count("[heartbeat]") >= 2)

    rotating = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.handlers.RotatingFileHandler)
    ]
    assert len(rotating) == 1, "兜底 handler 只许装一次"
    assert Path(rotating[0].baseFilename).name == "app-fallback.log"
    assert rotating[0].maxBytes == 20 * 1024 * 1024
    assert rotating[0].backupCount == 2
    assert "%(asctime)s" in getattr(rotating[0].formatter, "_fmt", ""), "要用项目统一格式"
    assert log_setup._watchdog_fallback_handler is not None, "失效期间兜底必须挂着"

    log_setup._stop_log_watchdog()
    text = _read(fallback)
    assert "[日志链路失效]" in text
    # 两种死法的文案必须分得开：这里是"文件读得到但本轮心跳没进去"。
    assert "内容未落盘" in text, text
    assert "判活回读失败" not in text, text
    assert "seq=" in text and "KB 两次回读" in text, text
    # 尺寸只剩参考价值：出现过但不能当判据（这里 start.log 一个字节都没变）。
    assert "尺寸仅参考" in text, text
    assert "app-fallback.log" in text
    # 30 分钟内不重复刷屏：首报只允许出现一次。
    assert text.count("[日志链路失效]") == 1, text


def test_watchdog_reports_readback_failure_when_log_file_is_unreadable(
    tmp_path: Path, log_env: tuple[ModuleType, _RootLogSink]
) -> None:
    """判据 3b：回读本身失败（文件不存在）→ 也按失效处理，但文案是 ``判活回读失败``。

    与 ``内容未落盘`` 的区别就是现场诊断的全部：一个说明"日志文件根本读不到"
    （路径被删 / 权限变了 / 盘掉了），另一个说明"文件在、链路没把字节写进去"。
    """
    log_setup, _sink = log_env
    missing = tmp_path / "脱链" / "start.log"  # 目录都不存在 → open() 直接抛 OSError
    fallback = tmp_path / "app-fallback.log"

    log_setup.start_log_watchdog(
        missing, interval=0.05, grace=0.0, fallback_path=fallback
    )

    assert _wait_until(lambda: "[日志链路失效]" in _read(fallback))
    log_setup._stop_log_watchdog()

    text = _read(fallback)
    assert "判活回读失败" in text, text
    assert "内容未落盘" not in text, text
    assert "FileNotFoundError" in text, "回读异常的类型要留在现场证据里"


def test_watchdog_recovers_and_uninstalls_fallback_handler(
    tmp_path: Path, log_env: tuple[ModuleType, _RootLogSink]
) -> None:
    """判据 4：失效装兜底 → 链路恢复 → 摘掉兜底 + 记 ``[日志链路恢复]`` 进主日志。

    这条钉的是 2026-12-02 的第二个后果：兜底 handler 装上就再也摘不掉，此后每条
    日志双写两份、磁盘翻倍，外部守护 ``scripts/watch_service.py`` 也一直 WARN
    ``app-fallback.log`` 存在。
    """
    log_setup, sink = log_env
    start_log = tmp_path / "start.log"
    start_log.write_text("旧内容：链路还没恢复\n", encoding="utf-8")
    blackhole = sink.attach(_BlackholeHandler())
    fallback = tmp_path / "app-fallback.log"
    root = logging.getLogger()

    log_setup.start_log_watchdog(
        start_log, interval=0.05, grace=0.0, fallback_path=fallback
    )
    assert _wait_until(lambda: "[日志链路失效]" in _read(fallback)), "先得真的失效"
    assert _wait_until(lambda: _read(fallback).count("[heartbeat]") >= 2)

    # 恢复链路：摘掉黑洞，把 root 指回真正的 start.log。
    root.removeHandler(blackhole)
    sink.attached.remove(blackhole)
    blackhole.close()
    sink.file_sink(start_log)

    assert _wait_until(lambda: "[日志链路恢复]" in _read(start_log)), "恢复必须被报出来"
    beats_at_recovery = _read(start_log).count("[heartbeat]")
    assert _wait_until(
        lambda: _read(start_log).count("[heartbeat]") >= beats_at_recovery + 2
    ), "恢复后心跳必须继续落主日志"

    # 兜底 handler：模块级标志清空 + 真的从 root 摘掉了。
    assert log_setup._watchdog_fallback_handler is None, "模块级标志必须清空"
    still_attached = [
        handler
        for handler in root.handlers
        if isinstance(handler, logging.handlers.RotatingFileHandler)
        and Path(handler.baseFilename).name == "app-fallback.log"
    ]
    assert not still_attached, "兜底 handler 必须 root.removeHandler + close()"

    # 恢复消息只进主日志；恢复之后兜底文件不再增长（不重复写两份）。
    assert _read(start_log).count("[日志链路恢复]") == 1, _read(start_log)
    assert "[日志链路恢复]" not in _read(fallback), "恢复消息不许再进兜底文件"
    snapshot = _read(fallback)
    time.sleep(0.2)
    assert _read(fallback) == snapshot, "恢复后不许再往兜底文件写"
    log_setup._stop_log_watchdog()


def test_watchdog_treats_content_landing_within_grace_as_healthy(
    tmp_path: Path,
    log_env: tuple[ModuleType, _RootLogSink],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """判据 5：第一次回读读不到、``grace`` 后第二次读到 → 健康，**不许误报**。

    这就是"单次读空不足以判死"的那半秒：NTFS 上刚 flush 完、另开句柄按路径读，
    第一次可能看不到刚写的那一页。给 ``_read_log_tail`` 装一层"首读返回空"的壳。
    """
    log_setup, sink = log_env
    start_log = tmp_path / "start.log"
    sink.file_sink(start_log)
    real_read_tail = log_setup._read_log_tail
    reads = {"count": 0, "empty": 0}

    def first_read_goes_empty(path: Path, *, max_bytes: int) -> str:
        reads["count"] += 1
        if reads["count"] == 1:  # 只让**第一轮的第一读**读空
            reads["empty"] += 1
            return ""
        return real_read_tail(path, max_bytes=max_bytes)

    monkeypatch.setattr(log_setup, "_read_log_tail", first_read_goes_empty)

    log_setup.start_log_watchdog(start_log, interval=0.05, grace=0.15)

    assert _wait_until(lambda: _read(start_log).count("[heartbeat]") >= 3), _read(start_log)
    log_setup._stop_log_watchdog()

    text = _read(start_log)
    assert reads["empty"] == 1, "第一次回读必须真的读到空（否则这条用例没测到 grace）"
    assert reads["count"] >= 2, "读空之后必须再读一次"
    assert "[日志链路失效]" not in text, text
    assert log_setup._watchdog_fallback_handler is None
    assert not (tmp_path / "app-fallback.log").exists(), "grace 内落盘不许装兜底"


def test_watchdog_repeats_unrecovered_notice_only_after_interval(
    tmp_path: Path, log_env: tuple[ModuleType, _RootLogSink], monkeypatch: pytest.MonkeyPatch
) -> None:
    """链路一直不恢复：``[日志链路失效]`` 只报一次，之后只再报"仍未恢复"。

    生产间隔是 30 分钟（``_UNRECOVERED_NOTICE_INTERVAL``），这里压到 0.05s 证明
    复报路径存在、且首报不会被心跳每轮刷屏。失效用黑洞 handler 造（内容判据），
    不再靠尺寸。
    """
    log_setup, sink = log_env
    start_log = tmp_path / "start.log"
    start_log.write_text("旧内容：链路还没恢复\n", encoding="utf-8")
    sink.attach(_BlackholeHandler())
    monkeypatch.setattr(log_setup, "_UNRECOVERED_NOTICE_INTERVAL", 0.05)
    fallback = tmp_path / "app-fallback.log"

    log_setup.start_log_watchdog(
        start_log, interval=0.05, grace=0.0, fallback_path=fallback
    )

    assert _wait_until(lambda: "[日志链路仍未恢复]" in _read(fallback))
    log_setup._stop_log_watchdog()

    text = _read(fallback)
    assert text.count("[日志链路失效]") == 1, text
    assert text.count("[日志链路仍未恢复]") >= 1, text


def test_heartbeat_line_still_matches_external_watchdog_contract() -> None:
    """改版后的心跳仍要过外部守护 ``scripts/watch_service.py`` 的三条正则。

    契约：行含 ``[heartbeat]``、行首是 ``YYYY-MM-DD HH:MM:SS``（``LOG_TIMESTAMP_RE``）、
    行内有 ``pid=(\\d+)``（``HEARTBEAT_PID_RE``）。改文案时这条用例先红。
    """
    from app.core.log_setup import _LOG_FORMAT, _build_heartbeat

    message, marker = _build_heartbeat(42)
    assert marker in message, "回读要找的标记必须原样出现在心跳行里"
    assert marker.startswith("seq=42 at="), marker

    record = logging.LogRecord(
        name="app.core.log_setup",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    line = logging.Formatter(_LOG_FORMAT).format(record)  # 生产 basicConfig 的那份格式

    assert "[heartbeat]" in line, line
    assert _EXTERNAL_TIMESTAMP_RE.match(line) is not None, line
    pid_match = _EXTERNAL_PID_RE.search(line)
    assert pid_match is not None, line
    assert int(pid_match.group(1)) == os.getpid(), line
    assert _HEARTBEAT_LINE_RE.search(line) is not None, line


def test_probe_heartbeat_ignores_stale_seq_from_previous_process(tmp_path: Path) -> None:
    """历史行里的同号 ``seq`` 不算数：标记必须连 ``at=`` 时间戳一起比。

    主日志跨进程共用，重启后 ``seq`` 从 1 重新数；只找 ``seq=1`` 就会被上一轮
    进程留下的旧行骗成"链路健康"——那正是这次要消灭的误判类型。
    """
    from app.core.log_setup import _probe_heartbeat

    log_path = tmp_path / "start.log"
    log_path.write_text(
        "[heartbeat] pid=999 seq=1 at=2026-12-01T22:59:38.000000+08:00 threads=3 运行中\n",
        encoding="utf-8",
    )
    stale_marker = "seq=1 at=2026-12-01T22:59:38.000000+08:00"
    fresh_marker = "seq=1 at=2026-12-02T17:27:28.123456+08:00"

    assert _probe_heartbeat(log_path, stale_marker, grace=0.0) == (True, "", "")
    healthy, reason, _detail = _probe_heartbeat(log_path, fresh_marker, grace=0.0)
    assert healthy is False
    assert reason == "内容未落盘"


def test_fallback_handler_install_and_uninstall_are_idempotent(tmp_path: Path) -> None:
    """兜底 handler：重复安装不叠加；卸载走 removeHandler + close()，且可重复调用。"""
    import app.core.log_setup as log_setup

    log_setup._stop_log_watchdog()
    root = logging.getLogger()
    fallback = tmp_path / "app-fallback.log"
    try:
        assert log_setup._install_fallback_handler(fallback) == "installed"
        handler = log_setup._watchdog_fallback_handler
        assert handler is not None
        assert log_setup._install_fallback_handler(fallback) == "present"
        assert log_setup._install_fallback_handler(fallback) == "present"
        installed = [
            item
            for item in root.handlers
            if isinstance(item, logging.handlers.RotatingFileHandler)
            and Path(item.baseFilename) == fallback.resolve()
        ]
        assert installed == [handler], "重复安装不许叠加 handler"

        assert log_setup._uninstall_fallback_handler() is True
        assert handler not in root.handlers, "必须 root.removeHandler(h)"
        assert handler._closed is True, "必须 h.close()（否则漏句柄、兜底文件被锁）"
        assert log_setup._watchdog_fallback_handler is None, "模块级标志必须清空"
        assert log_setup._uninstall_fallback_handler() is False, "重复卸载必须是幂等空操作"
    finally:
        log_setup._stop_log_watchdog()


def test_start_log_watchdog_is_idempotent(
    tmp_path: Path, log_env: tuple[ModuleType, _RootLogSink]
) -> None:
    """判据 6：连调三次只起 1 个线程（模块级标志 + 锁，线程名唯一）。"""
    log_setup, sink = log_env
    start_log = tmp_path / "start.log"
    sink.file_sink(start_log)

    log_setup.start_log_watchdog(start_log, interval=0.05)
    first = log_setup._watchdog_thread
    log_setup.start_log_watchdog(start_log, interval=0.05)
    log_setup.start_log_watchdog(start_log, interval=0.05, fallback_path=tmp_path / "x.log")

    assert first is not None
    assert log_setup._watchdog_thread is first, "重复调用不许换线程"
    named = [t for t in threading.enumerate() if t.name == "vd-log-watchdog"]
    assert len(named) == 1, named
    # 第二次调用也不能偷偷再装一个兜底 handler。
    log_setup._stop_log_watchdog()
    assert not (tmp_path / "x.log").exists()


def test_start_log_watchdog_never_raises_on_missing_directory(
    tmp_path: Path, log_env: tuple[ModuleType, _RootLogSink]
) -> None:
    """判据 7：``start_log_path`` 指向不存在的深目录时，函数本身不抛、线程也不死。"""
    log_setup, _sink = log_env
    missing = tmp_path / "no" / "such" / "deep" / "start.log"

    log_setup.start_log_watchdog(missing, interval=0.05, grace=0.0)  # 不许抛

    thread = log_setup._watchdog_thread
    assert thread is not None
    time.sleep(0.3)  # 够跑好几轮：每轮回读都抛 OSError（走"判活回读失败"分支）
    assert thread.is_alive(), "异常必须被内部吞掉，线程绝不能死"
