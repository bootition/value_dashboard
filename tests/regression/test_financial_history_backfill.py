"""财务历史补齐的回归测试（2026-11 新股 TTM 事故）。

事故形态：38 只 2026-08~10 上市的新股 `income_statement` 只有 1 期 → TTM 算不出
→ `revenue_yoy` 等指标 38 只全空。根因是 `IncrementalUpdater._fetch_financial_trio`
写死 `extra_params={"num": "1"}`，而 sina 会按 `num` 截断历史（缺省才给 1000）；
之后每次刷新又被 `report_date > latest_local` 过滤，旧期**永久**补不回来。

这里钉死三件事：

1. 取多少条由"本地已有几期"决定：1 期 → `"1000"`，12 期 → `"1"`；
2. 历史残缺时**不能**再被 `latest_local` 过滤掉旧期（否则"补齐"只是空转）；
3. 存量补齐集合包含"期数 < 5 的已上市股票"，且不碰未上市（`is_listed=False`）。

隔离：全部用假 `adapter_mgr`（不发任何网络请求）+ `duckdb_store` fixture 的临时库，
不读写 `data/` 正式库。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.adapters.base import FetchRequest, FetchResult, SourceMetadata
from app.core.storage.duckdb_store import DuckDBStore
from app.core.update import IncrementalUpdater
from app.core.update_parts import financial_history, prices_step
from tests.support.seed import Seed

TRIO = ("balance_sheet", "income_statement", "cash_flow")
THIN_PERIODS = ("2026-09-30",)
# 12 期 > _FINANCIAL_HISTORY_READY_PERIODS(10)：历史够用，只该取最新 1 期。
READY_PERIODS = (
    "2023-03-31", "2023-06-30", "2023-09-30", "2023-12-31",
    "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31",
    "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31",
)


def _result(rows: list[dict[str, Any]]) -> FetchResult:
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return FetchResult(
        data=rows,
        metadata=SourceMetadata(
            source="akshare_eastmoney",
            fetch_time=datetime.now(UTC),
            raw_response_hash=hashlib.sha256(raw).hexdigest(),
            confidence="approximate",
        ),
        raw_response=raw,
    )


class RecordingAdapterManager:
    """记录每个请求的 `extra_params["num"]`，返回固定行（绝不连真源）。"""

    def __init__(self, rows_by_type: dict[str, list[dict[str, Any]]]) -> None:
        self._rows_by_type = rows_by_type
        self.requests: list[FetchRequest] = []

    def fetch(self, request: FetchRequest) -> FetchResult:
        self.requests.append(request)
        return _result(self._rows_by_type.get(request.data_type, []))

    @property
    def nums(self) -> dict[str, Any]:
        return {
            request.data_type: request.extra_params.get("num")
            for request in self.requests
        }


def _new_updater(duck: Any, adapter_mgr: Any) -> IncrementalUpdater:
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    updater.duck = duck
    updater.adapter_mgr = adapter_mgr
    return updater


def _seed_periods(seed: Seed, code: str, periods: tuple[str, ...]) -> None:
    """三表各播 `periods` 期（核心字段给齐，避免落到"缺核心字段"路径）。"""
    for period in periods:
        seed.balance(code, period, total_assets=100.0, total_liabilities=20.0, total_equity=80.0)
        seed.income(code, period, revenue=100.0, parent_net_profit=10.0)
        seed.cash_flow(code, period, cf_from_operating=10.0)


def test_fetch_trio_requests_full_history_when_local_periods_are_thin(
    duckdb_store: DuckDBStore,
) -> None:
    """本地 1 期 → 必须向源要全量历史（`num="1000"`），并把旧期一起收下。"""
    seed = Seed(duckdb_store)
    seed.stock("301999", name="新股", exchange="SZSE", is_listed=True)
    _seed_periods(seed, "301999", THIN_PERIODS)
    # 源侧一次给回 3 期（含本地已有的最新一期和两期更早的历史）。
    rows = [{"report_date": period, "total_assets": 1.0} for period in
            ("2008-12-31", "2025-12-31", "2026-09-30")]
    adapter = RecordingAdapterManager({data_type: rows for data_type in TRIO})
    updater = _new_updater(duckdb_store, adapter)

    outcomes, fetched = updater._fetch_financial_trio("301999")

    assert adapter.nums == {data_type: "1000" for data_type in TRIO}
    assert [outcome["status"] for outcome in outcomes] == ["success"] * 3
    # 历史残缺时**不得**再按 latest_local 过滤：旧期也必须进 fetched，
    # 否则 upsert 只写回最新 1 期，38 只新股的历史永远是 1 期。
    for data_type in TRIO:
        _, new_rows = fetched[data_type]
        assert [row["report_date"] for row in new_rows] == [
            "2008-12-31", "2025-12-31", "2026-09-30",
        ]


def test_fetch_trio_requests_single_period_when_history_is_ready(
    duckdb_store: DuckDBStore,
) -> None:
    """本地 12 期 → 只取最新 1 期（`num="1"`），且只写比本地更新的报告期。"""
    seed = Seed(duckdb_store)
    seed.stock("600000", name="老股", exchange="SSE", is_listed=True)
    _seed_periods(seed, "600000", READY_PERIODS)
    rows = [{"report_date": "2026-03-31"}, {"report_date": "2025-12-31"}]
    adapter = RecordingAdapterManager({data_type: rows for data_type in TRIO})
    updater = _new_updater(duckdb_store, adapter)

    outcomes, fetched = updater._fetch_financial_trio("600000")

    assert adapter.nums == {data_type: "1" for data_type in TRIO}
    assert [outcome["status"] for outcome in outcomes] == ["success"] * 3
    for data_type in TRIO:
        _, new_rows = fetched[data_type]
        assert [row["report_date"] for row in new_rows] == ["2026-03-31"]


def test_count_financial_periods_counts_rows_and_returns_zero_on_error(
    duckdb_store: DuckDBStore,
) -> None:
    """期数统计：正常数得出来；查询抛异常时保守返回 0（→ 走全量重取）。"""
    seed = Seed(duckdb_store)
    seed.stock("600001", name="x", exchange="SSE", is_listed=True)
    _seed_periods(seed, "600001", READY_PERIODS)
    updater = _new_updater(duckdb_store, RecordingAdapterManager({}))

    assert financial_history.count_financial_periods(updater, "600001", "income_statement") == 12
    assert financial_history.count_financial_periods(updater, "000404", "income_statement") == 0
    # 非三表 data_type 直接 0，不打库。
    assert financial_history.count_financial_periods(updater, "600001", "price_daily") == 0
    # `update.py` 的同名薄委托必须仍转发到同一份实现（签名不变）。
    assert updater._count_financial_periods("600001", "income_statement") == 12

    class BrokenDuck:
        def read_query(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("duck down")

    broken = _new_updater(BrokenDuck(), RecordingAdapterManager({}))
    assert financial_history.count_financial_periods(broken, "600001", "income_statement") == 0


def test_fetch_trio_falls_back_to_full_history_when_count_query_fails(
    duckdb_store: DuckDBStore,
) -> None:
    """期数统计失败 → 按 0 期处理 → 仍然要全量历史（多取幂等，少取是永久缺口）。"""

    class BrokenDuck:
        def read_query(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("duck down")

    rows = [{"report_date": "2026-09-30"}]
    adapter = RecordingAdapterManager({data_type: rows for data_type in TRIO})
    updater = _new_updater(BrokenDuck(), adapter)

    outcomes, fetched = updater._fetch_financial_trio("301998")

    assert adapter.nums == {data_type: "1000" for data_type in TRIO}
    assert [outcome["status"] for outcome in outcomes] == ["success"] * 3
    assert fetched


def test_thin_history_codes_cover_listed_stocks_only(duckdb_store: DuckDBStore) -> None:
    """薄历史集合 = 已上市 且 某表 1~4 期；已退市/历史够用的都不进。"""
    seed = Seed(duckdb_store)
    seed.stock("301997", name="薄", exchange="SZSE", is_listed=True)
    _seed_periods(seed, "301997", ("2026-09-30",))
    seed.stock("600002", name="够用", exchange="SSE", is_listed=True)
    _seed_periods(seed, "600002", READY_PERIODS)
    seed.stock("000003", name="已退市", exchange="SZSE", is_listed=False)
    _seed_periods(seed, "000003", ("2025-12-31",))
    updater = _new_updater(duckdb_store, RecordingAdapterManager({}))

    assert financial_history.thin_codes(updater) == ["301997"]
    assert updater._financial_history_thin_codes() == ["301997"]

    class BrokenDuck:
        def read_query(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("duck down")

    # 统计失败时保守返回空集合，绝不悄悄变成"全市场都要补"。
    assert financial_history.thin_codes(
        _new_updater(BrokenDuck(), RecordingAdapterManager({})),
    ) == []


def test_replenish_backfills_thin_history_stocks_and_reports_counts(
    duckdb_store: DuckDBStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`replenish_missing_core_data` 必须把薄历史股票纳入，并回报 history_backfill。"""
    seed = Seed(duckdb_store)
    # 301996：核心字段齐、价格齐，只差历史 → 旧判据选不到它。
    seed.stock("301996", name="薄历史", exchange="SZSE", is_listed=True)
    _seed_periods(seed, "301996", THIN_PERIODS)
    seed.prices("301996", [("2026-09-30", 10.0)], table="price_daily_raw")
    seed.prices("301996", [("2026-09-30", 10.0)], table="price_daily_qfq")
    # 600003：历史够用、价格齐 → 不该被选中。
    seed.stock("600003", name="完整", exchange="SSE", is_listed=True)
    _seed_periods(seed, "600003", READY_PERIODS)
    seed.prices("600003", [("2026-09-30", 10.0)], table="price_daily_raw")
    seed.prices("600003", [("2026-09-30", 10.0)], table="price_daily_qfq")
    # 000004：已退市，不补。
    seed.stock("000004", name="已退市", exchange="SZSE", is_listed=False)
    _seed_periods(seed, "000004", ("2025-12-31",))

    updater = _new_updater(duckdb_store, RecordingAdapterManager({}))
    trio_calls: list[str] = []
    refetch_calls: list[tuple[str, str]] = []

    def refetch_trio(stock_code: str) -> list[dict[str, Any]]:
        trio_calls.append(stock_code)
        return [{"status": "success", "data_type": data_type} for data_type in TRIO]

    def refetch_one(stock_code: str, data_type: str) -> dict[str, Any]:
        refetch_calls.append((stock_code, data_type))
        return {"status": "success"}

    monkeypatch.setattr(updater, "refetch_financial_trio", refetch_trio)
    monkeypatch.setattr(updater, "refetch_one", refetch_one)

    report = updater.replenish_missing_core_data()

    assert trio_calls == ["301996"]
    assert refetch_calls == []
    assert report["targeted"] == 1
    assert report["completed_codes"] == ["301996"]
    assert report["history_backfill"] == {
        "candidates": 1,
        "succeeded": 1,
        "failed": [],
    }


def test_replenish_reports_failed_history_backfill_codes(
    duckdb_store: DuckDBStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史补齐失败必须出现在 history_backfill.failed 里，而不是只留在日志。"""
    seed = Seed(duckdb_store)
    seed.stock("301995", name="薄历史", exchange="SZSE", is_listed=True)
    _seed_periods(seed, "301995", THIN_PERIODS)
    seed.prices("301995", [("2026-09-30", 10.0)], table="price_daily_raw")
    seed.prices("301995", [("2026-09-30", 10.0)], table="price_daily_qfq")
    updater = _new_updater(duckdb_store, RecordingAdapterManager({}))
    monkeypatch.setattr(
        updater,
        "refetch_financial_trio",
        lambda stock_code: [
            {"status": "failed", "data_type": "cash_flow", "error": "empty result"},
        ],
    )
    monkeypatch.setattr(updater, "refetch_one", lambda *args: {"status": "success"})

    report = updater.replenish_missing_core_data()

    assert report["status"] == "partial"
    assert report["history_backfill"] == {
        "candidates": 1,
        "succeeded": 0,
        "failed": ["301995"],
    }


def test_fetch_num_and_rows_to_write_pin_the_two_decisions() -> None:
    """`num` 取几期、哪些行该落库，是两个纯函数（事故的两半分都在这里）。"""
    assert financial_history.fetch_num(0) == "1000"
    assert financial_history.fetch_num(1) == "1000"
    # 门槛是 10 期（读满 TTM 的 2 倍余量）：9 期仍算残缺，10 期起只取最新 1 期。
    assert financial_history.fetch_num(9) == "1000"
    assert financial_history.fetch_num(10) == "1"
    assert financial_history.fetch_num(12) == "1"
    rows = [{"report_date": "2008-12-31"}, {"report_date": "2026-09-30"}]
    # 历史残缺 → 整段返回（含本地已有期；upsert 幂等且空值不清旧列）
    assert financial_history.rows_to_write(1, rows, "2026-09-30") == rows
    # 历史够用 → 只写比本地更新的期（本次没有更新的期）
    assert financial_history.rows_to_write(12, rows, "2026-09-30") == []
    assert financial_history.rows_to_write(12, rows, None) == rows


class _LagDuck:
    """`qfq_lag_summary` 只读一条 SQL：按给定行原样返回。"""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def read_query(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return self._rows


def test_qfq_lag_summary_discloses_raw_lag_codes() -> None:
    """源侧 raw 未到目标日时，摘要必须带上**具体代码**（前 10 个），而不只是只数。"""
    rows = [
        {"stock_code": "600381", "latest_raw": "2026-11-12", "latest_qfq": "2026-11-12"},
        {"stock_code": "603398", "latest_raw": None, "latest_qfq": None},
        {"stock_code": "600519", "latest_raw": "2026-11-13", "latest_qfq": "2026-11-13"},
    ]
    owner = SimpleNamespace(duck=_LagDuck(rows))

    summary = prices_step.qfq_lag_summary(
        owner, ["600381", "603398", "600519"], "2026-11-13",
        logger=logging.getLogger("test_qfq_lag"),
    )

    assert summary["raw_lag_count"] == 2
    assert summary["raw_lag_codes"] == ["600381", "603398"]
    # 600381 的 qfq 与自己的 raw 齐平（604398 连 qfq 行都没有，按"缺数据必须
    # 可见"计真滞后）——这里钉的是 raw 侧明细，不是降级判据。
    assert summary["qfq_lag_codes"] == ["603398"]


class _HaltedPriceAdapter:
    """600381/603398 停牌：源侧 raw/qfq 都停在昨天；其余票跟上目标日。"""

    def __init__(self, halted: set[str]) -> None:
        self.halted = halted
        self.requests: list[FetchRequest] = []

    def fetch(self, request: FetchRequest) -> FetchResult:
        self.requests.append(request)
        code = request.stock_codes[0]
        trade_date = "2026-11-12" if code in self.halted else "2026-11-13"
        return _result([{"trade_date": trade_date, "close": 10.0, "volume": 100.0}])


def test_source_lag_log_prints_the_codes(
    duckdb_store: DuckDBStore,
    sqlite_store: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """要真跑一遍价格步骤：那条 INFO 里的 `codes=[...]` 必须是真实代码。"""
    halted = ["600381", "603398"]
    seed = Seed(duckdb_store)
    for code in (*halted, "600519"):
        seed.stock(code, name=code, exchange="SSE", is_listed=True)
        seed.prices(code, [("2026-11-12", 9.0)], table="price_daily_raw")
        seed.prices(code, [("2026-11-12", 9.0)], table="price_daily_qfq")
    updater = IncrementalUpdater(
        duck=duckdb_store, sqlite=sqlite_store,
        adapter_mgr=_HaltedPriceAdapter(set(halted)),
    )
    updater._latest_expected_trading_date = lambda today: "2026-11-13"
    updater._get_latest_local_price_date = lambda: "2026-11-12"

    # 日志通道仍是 `app.core.update` 那一个（`prices_step` 由调用方注入 logger）。
    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = updater._update_prices_incremental(max_stocks=0)

    assert report["raw_lag_count"] == len(halted)
    messages = [
        record.getMessage() for record in caplog.records
        if "源侧尚未发布到目标日" in record.getMessage()
    ]
    assert messages, "源侧滞后时必须留下可定位的日志"
    assert "codes=['600381', '603398']" in messages[-1], messages[-1]
