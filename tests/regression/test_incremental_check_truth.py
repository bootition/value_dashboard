"""2026-12-10 P0：增量检查误判 `needs_update=False` + 价格阶段静默 38 分钟。

## 现场事实（已核实）

* 交易日历 `MAX(trade_date)=2026-12-31`，12-09 / 12-10 都在日历里；
* 本地行情 `MAX(price_daily_raw)=2026-12-08` → **真正缺 12-09、12-10 两天**；
* 17:42:59 日志：`增量检查完成: needs_update=False, new_trading_days=0`；
* 之后 `[增量] 检查需要价格更新的股票...` → **38 分钟没有任何输出**；
* 同时 Web 侧算出 `到期(raw)：2026-12-10 覆盖率 raw=0.0% → 该跑整轮`。

## 错因（本文件钉住的那条算式）

`_check_new_trading_days()` 旧实现 = `远端日历 − 本地 trading_dates 表`。
12-09/12-10 早已被 `_update_trading_dates()` 写进本地日历 → 差集恒为空。
真实缺口在**价格水位**上，必须用"本地 `MAX(price_daily_raw)` 之后、≤ 目标交易日"
的交易日个数（`update_parts.calendar.trading_days_after_local_price` 唯一实现）。

## 用例编号与任务书编号一一对应

1. 12-08 → 12-10（收盘后）：`needs_update=True` 且 `new_trading_days == 2`；
2. 已到 12-10：`False / 0`；
3. 盘中（<15:30）：目标日退到 12-09，缺口仍算对；
4. 日历为空 / 日历最大日早于本地：不崩、不误报；
5. 价格进度：假 owner 跑 200 只、每 50 只一行，断言行数与内容；
6. 检查结论 vs 实际抓取范围不一致 → WARNING（防"说不用更、实际全量抓"）。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

import pytest

from app.core import update as update_module
from app.core.update import IncrementalUpdater
from app.core.update_parts import prices_step
from tests.support.seed import Seed
from tests.support.seed_sqlite import SeedSqlite

_CODES = ("600519", "000001")


def _seed_market(
    duckdb_store: Any,
    sqlite_store: Any,
    *,
    trading_dates: list[str],
    raw_latest: str,
    qfq_latest: str | None = None,
) -> None:
    """两只上市股票 + 指定交易日历 + raw/qfq 各一行（同一天）。"""
    qfq_latest = qfq_latest or raw_latest
    with duckdb_store.transaction() as conn:
        seed = Seed(duckdb_store).join(conn)
        for code in _CODES:
            seed.stock(code)
            seed.prices(code, [(raw_latest, 10.0)], table="price_daily_raw")
            seed.prices(code, [(qfq_latest, 10.0)], table="price_daily_qfq")
    if trading_dates:
        SeedSqlite(sqlite_store).trading_dates(trading_dates)


def _check(duckdb_store: Any, sqlite_store: Any) -> dict:
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store)
    return updater.run_incremental_check(include_announcements=False)


def _freeze_now(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(update_module, "cn_now", lambda: moment)


def test_missing_two_days_after_local_raw_watermark(
    duckdb_store: Any, sqlite_store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用例 1：日历有 12-09/12-10、raw 停在 12-08、今天 12-10 收盘后 → 缺 2 天。"""
    _seed_market(
        duckdb_store, sqlite_store,
        trading_dates=["2026-12-08", "2026-12-09", "2026-12-10"],
        raw_latest="2026-12-08",
    )
    _freeze_now(monkeypatch, datetime(2026, 12, 10, 16, 0))

    report = _check(duckdb_store, sqlite_store)

    assert report["target_trade_date"] == "2026-12-10"
    assert report["new_trading_days"] == ["2026-12-09", "2026-12-10"], (
        "new_trading_days 必须是'本地 MAX(price_daily_raw) 之后、≤ 目标交易日'的交易日"
    )
    assert report["needs_update"] is True
    # 同一时刻 Web 侧覆盖率门禁的原话：目标日 raw=0.0% → 该跑整轮。
    assert report["price_coverage"]["raw_ratio"] == 0.0


def test_no_update_when_local_raw_reaches_target_day(
    duckdb_store: Any, sqlite_store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用例 2：raw+qfq 都已到 12-10 → 不缺交易日、覆盖率达标 → 不用更新。"""
    _seed_market(
        duckdb_store, sqlite_store,
        trading_dates=["2026-12-08", "2026-12-09", "2026-12-10"],
        raw_latest="2026-12-10",
    )
    _freeze_now(monkeypatch, datetime(2026, 12, 10, 16, 0))

    report = _check(duckdb_store, sqlite_store)

    assert report["new_trading_days"] == []
    assert report["needs_update"] is False
    assert report["price_coverage"]["raw_ratio"] == 1.0


def test_intraday_target_is_previous_session(
    duckdb_store: Any, sqlite_store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用例 3：12-10 盘中（<15:30）目标日 = 12-09，缺口仍从 raw 水位算。"""
    _seed_market(
        duckdb_store, sqlite_store,
        trading_dates=["2026-12-08", "2026-12-09", "2026-12-10"],
        raw_latest="2026-12-08",
    )
    _freeze_now(monkeypatch, datetime(2026, 12, 10, 10, 0))

    report = _check(duckdb_store, sqlite_store)

    assert report["target_trade_date"] == "2026-12-09"
    assert report["new_trading_days"] == ["2026-12-09"]
    assert report["needs_update"] is True


def test_empty_calendar_does_not_crash_or_false_positive(
    duckdb_store: Any, sqlite_store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用例 4a：日历为空 → 不崩、不把"日历没数据"报成"缺到今天"。"""
    _seed_market(duckdb_store, sqlite_store, trading_dates=[], raw_latest="2026-12-08")
    _freeze_now(monkeypatch, datetime(2026, 12, 10, 16, 0))

    report = _check(duckdb_store, sqlite_store)

    assert report["target_trade_date"] is None
    assert report["new_trading_days"] == []
    assert report["needs_update"] is False


def test_calendar_older_than_local_prices_is_not_a_gap(
    duckdb_store: Any, sqlite_store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用例 4b：日历最大日 12-05 早于本地 raw 12-08 → 日历陈旧，不是缺数据。"""
    _seed_market(
        duckdb_store, sqlite_store,
        trading_dates=["2026-12-04", "2026-12-05"],
        raw_latest="2026-12-08",
    )
    _freeze_now(monkeypatch, datetime(2026, 12, 10, 16, 0))

    report = _check(duckdb_store, sqlite_store)

    assert report["target_trade_date"] == "2026-12-05"
    assert report["new_trading_days"] == []
    assert report["needs_update"] is False


# ─── 用例 5：价格阶段进度输出 ─────────────────────────────────────────


class _FakeMetadata:
    error: str | None = None


class _FakeFetchResult:
    def __init__(self, data: list[dict]) -> None:
        self.data = data
        self.metadata = _FakeMetadata()


class _FakeAdapterManager:
    """按股票代码回放 raw/qfq：`_FAIL_CODES` 返回空数据（= 抓取失败）。"""

    _FAIL_CODES = frozenset({"600003", "600007"})

    def fetch(self, request: Any) -> _FakeFetchResult:
        if request.stock_codes[0] in self._FAIL_CODES:
            return _FakeFetchResult([])
        return _FakeFetchResult([{"trade_date": "2026-12-10", "close": 10.0}])


class _FakeDuck:
    def read_query(self, sql: str, params: Any = None) -> list[dict]:
        return []


class _FakePipelineOwner:
    """`_run_price_pipeline` 需要的最小 owner（离线，不碰真库）。"""

    price_fetch_concurrency = 4
    price_fetch_max_concurrency = 4
    price_fetch_concurrency_step = 1
    price_fetch_scale_up_seconds = 3600
    price_fetch_timeout_seconds = 5
    price_fetch_batch_size = 20
    price_fetch_pipeline_depth = 16
    _PRICE_WRITE_BUFFER_STOCKS = 8
    _PRICE_WRITE_BUFFER_ROWS = 200_000
    _PRICE_WRITE_BUFFER_SECONDS = 5.0
    # 本用例的触发条件：每 50 只一行；时间闸门设到 1 小时，测试在 1 秒内跑完。
    price_progress_log_every = 50
    price_progress_log_seconds = 3600.0

    def __init__(self) -> None:
        self.adapter_mgr = _FakeAdapterManager()
        self.duck = _FakeDuck()
        self.sqlite = None
        self.recorded_failures = 0

    def _persist_price_batch(
        self,
        items: list[tuple],
        success_count: int,
        updated_codes: list[str],
        fail_count: int,
        *,
        buffer: Any,
        flush_buffer: bool,
        failed_codes: list[str],
        before_write: Any,
        batch_sizes: list[int],
    ) -> tuple[int, list[str], int]:
        before_write()
        codes = [item[0] for item in items]
        batch_sizes.append(len(codes))
        updated_codes.extend(codes)
        return success_count + len(codes), updated_codes, fail_count

    def _record_failure_or_missing(self, *args: Any, **kwargs: Any) -> None:
        self.recorded_failures += 1


def test_price_progress_line_every_50_of_200(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """用例 5：200 只、每 50 只一行 → 4 行，内容含总数/百分比/失败数。"""
    owner = _FakePipelineOwner()
    stocks = [
        {
            "stock_code": f"{600000 + index:06d}",
            "latest_raw_date": "2026-12-09",
            "latest_qfq_date": "2026-12-09",
        }
        for index in range(200)
    ]
    scope = prices_step.PriceScope(
        target_stocks=stocks,
        priority_codes=set(),
        pending_qfq_codes=[],
        pending_set=set(),
        pending_in_targets=set(),
        target_date="2026-12-10",
        fallback_start="2026-12-01",
        end_date="2026-12-10",
        xdxr_codes=set(),
        raw_full_refetch=False,
    )
    logger = logging.getLogger("app.core.update")

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        outcome = prices_step._run_price_pipeline(
            owner,
            scope,
            logger=logger,
            source_error_kind=lambda _result: "source_unavailable",
            clock=time.monotonic,
            detail_cb=None,
        )

    progress = [message for message in caplog.messages if "价格进度" in message]
    assert len(progress) == 4, f"每 50 只一行应恰好 4 行，实际 {progress}"
    assert "完成 50/200 (25.0%)" in progress[0]
    assert "完成 100/200 (50.0%)" in progress[1]
    assert "完成 150/200 (75.0%)" in progress[2]
    assert "完成 200/200 (100.0%)" in progress[-1]
    assert "失败 2" in progress[-1], "失败数必须是本步骤真实的失败计数"
    assert "预计剩余 0s" in progress[-1]
    assert outcome.completed == 200
    assert outcome.fail_count == 2


# ─── 用例 6：检查结论 vs 实际抓取范围不一致必须 WARNING ─────────────────


def test_mismatch_between_check_verdict_and_fetch_scope_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """用例 6：检查说"不用更"，价格阶段却选出 5,577 只 → WARNING 留痕。"""
    owner = _FakePipelineOwner()
    owner._incremental_check_report = {
        "needs_update": False,
        "new_trading_days": [],
        "target_trade_date": "2026-12-10",
        "price_coverage": None,
    }
    logger = logging.getLogger("app.core.update")

    with caplog.at_level(logging.WARNING, logger="app.core.update"):
        prices_step._warn_check_scope_mismatch(
            owner,
            logger=logger,
            target_date="2026-12-10",
            latest_local="2026-12-08",
            selected=5577,
        )

    assert any(
        "判定与实际抓取范围不一致" in message and "5577" in message
        for message in caplog.messages
    ), caplog.messages


# ─── 补充：Web 到期门禁与"日历陈旧"同一条边界 ─────────────────────────


def test_web_gate_ignores_stale_calendar_instead_of_full_round(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """日历最大日 12-05 早于本地 raw 12-08 → Web 也不判"该跑整轮"。

    这条与核心侧 `flow.target_date_price_gap`（用例 4b）同一条边界：少了它，
    日历落后一天就会每 5 分钟起一轮整轮（正是"每轮都跑全量"的风险）。
    """

    class _GateDuck:
        db_path = tmp_path / "valuedashboard.duckdb"

        def read_query(self, sql: str, params: Any = None) -> list[dict]:
            assert "latest_raw" in sql, "最新 raw 日必须与覆盖率同一条 SELECT 取回"
            return [{
                "raw_codes": 0,
                "qfq_codes": 0,
                "listed_codes": len(_CODES),
                "latest_raw": "2026-12-08",
            }]

    class _GateSqlite:
        def query(self, sql: str, params: Any = None) -> list[dict]:
            if "auto_update_state" in sql:
                return [{"state": "enabled", "paused": 0}]
            if "retry_list" in sql:
                return [{"due": 0}]
            if "trading_dates" in sql:
                return [{"target_date": "2026-12-05"}]
            raise AssertionError(f"未预期的 SQL: {sql}")

    import app.web.main as web_main

    monkeypatch.setattr(web_main, "cn_now", lambda: datetime(2026, 12, 10, 16, 0))

    assert web_main.auto_update_due_reason(
        _GateDuck(), _GateSqlite(),  # type: ignore[arg-type]
    ) == ""
