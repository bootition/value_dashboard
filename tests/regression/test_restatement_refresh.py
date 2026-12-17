"""定期报告更正/修订（restatement）刷新的回归测试（2026-12 002714 事故）。

事故：2026-12-04 的 `2026年第三季度报告（更正后）` 公告被正常发现、Sina 也
重新抓回 2026-09-30 一行，但被 `rows_to_write` 的 `report_date > latest_local`
过滤掉；随后 `_refresh_financials` 仍以"本地已有最新期"判成功，公告被永久
标 seen，`interest_expense` 旧值永久保留。

这里钉死：

1. restatement 模式要取全量历史（num=1000），同报告期变更行必须进入候选；
2. 只有与本地值确有差异的行/列才写入（含 `raw_data` 保留完整源行）；
3. 源仍返回旧值/同值 → 不得 succeeded / 不得标 seen；累计有限轮次后转终态；
4. 普通定期报告保持原过滤与原成功判据；终态公告不再被重新发现。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from app.core.adapters.base import FetchRequest, FetchResult, SourceMetadata
from app.core.storage.duckdb_store import DuckDBStore
from app.core.update import IncrementalUpdater
from app.core.update_parts import announcement, financial_history
from app.core.update_parts.announcement import (
    RESTATEMENT_MAX_VERIFY_ATTEMPTS,
    is_restatement_announcement,
)
from tests.support.seed import Seed
from tests.support.seed_sqlite import SeedSqlite, sql_now

TRIO = ("balance_sheet", "income_statement", "cash_flow")
CODE = "002714"
CORRECTION_ID = "notice-correction"
READY_PERIODS = (
    "2023-03-31", "2023-06-30", "2023-09-30", "2023-12-31",
    "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31",
    "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31",
    "2026-03-31", "2026-06-30", "2026-09-30",
)
OLD_INTEREST = 1686745877.51
NEW_INTEREST = 1547080825.99


def _result(rows: list[dict[str, Any]], *, source: str = "sina") -> FetchResult:
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return FetchResult(
        data=rows,
        metadata=SourceMetadata(
            source=source,
            fetch_time=datetime.now(UTC),
            raw_response_hash=hashlib.sha256(raw).hexdigest(),
            confidence="strict",
            api_version="test-restatement-1",
        ),
        raw_response=raw,
    )


class _AdapterManager:
    """记录请求并按 data_type 返回固定行；绝不连真源。"""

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


def _seed_periods(seed: Seed, code: str, periods: tuple[str, ...]) -> None:
    for period in periods:
        seed.balance(
            code, period, total_assets=100.0, total_liabilities=20.0, total_equity=80.0,
        )
        seed.income(
            code, period, revenue=100.0, interest_expense=100.0, selling_expenses=42.0,
        )
        seed.cash_flow(code, period, cf_from_operating=10.0)


def _prepare(duckdb_store: DuckDBStore) -> None:
    seed = Seed(duckdb_store)
    seed.stock(CODE, name="牧原股份", exchange="SZSE", is_listed=True)
    _seed_periods(seed, CODE, READY_PERIODS)
    seed.income(
        CODE, "2026-09-30", overwrite=True,
        revenue=100.0, interest_expense=OLD_INTEREST, selling_expenses=42.0,
    )


def _source_rows() -> dict[str, list[dict[str, Any]]]:
    """Sina 返回全量历史：只有 2026-09-30 的 interest_expense 变了。"""
    return {
        "balance_sheet": [
            {"stock_code": CODE, "report_date": "2026-09-30",
             "total_assets": 100.0, "total_liabilities": 20.0, "total_equity": 80.0},
            {"stock_code": CODE, "report_date": "2025-12-31",
             "total_assets": 100.0, "total_liabilities": 20.0, "total_equity": 80.0},
        ],
        "income_statement": [
            {"stock_code": CODE, "report_date": "2026-09-30",
             "revenue": 100.0, "interest_expense": NEW_INTEREST, "selling_expenses": 42.0},
            {"stock_code": CODE, "report_date": "2025-12-31",
             "revenue": 100.0, "interest_expense": 100.0, "selling_expenses": 42.0},
        ],
        "cash_flow": [
            {"stock_code": CODE, "report_date": "2026-09-30",
             "cf_from_operating": 10.0},
            {"stock_code": CODE, "report_date": "2025-12-31",
             "cf_from_operating": 10.0},
        ],
    }


def _flow_mocks(updater: IncrementalUpdater, pending: dict[str, Any]) -> None:
    """只保留公告/财务链路，其余真实步骤在临时库里无输入即为空转。"""
    check = {
        "new_trading_days": [], "retry_tasks": [], "latest_local_price_date": "2026-07-20",
        "announcement_check": {"status": "available"}, "needs_update": True, "blocked": False,
    }
    updater.run_incremental_check = lambda **kwargs: check
    updater._check_new_announcements = lambda persist=False, **kwargs: pending
    updater._refresh_market_actions = lambda codes, **kwargs: {
        "status": "success", "success": len(codes),
    }
    updater._update_prices_incremental = lambda max_stocks, detail_cb=None: {
        "status": "skipped", "success": 0,
    }
    updater._refresh_universe_metadata = lambda: {"status": "skipped", "steps": {}}


# ── 1) 纯函数：识别 + 只留变化行/列 ─────────────────────────────────────


def test_is_restatement_announcement_only_matches_periodic_report_corrections() -> None:
    for title in (
        "2026年第三季度报告（更正后）",
        "2026年半年度报告（修订版）",
        "关于2026年半年度报告的补充公告",
        "2026年年度报告（更正公告）",
    ):
        assert is_restatement_announcement({"title": title}) is True, title
    for title in (
        "2026年第三季度报告",
        "2026年前三季度权益分派实施公告（更正后）",
        "关于召开临时股东大会的通知（补充）",
        "关于签订重大合同的补充公告",
    ):
        assert is_restatement_announcement({"title": title}) is False, title
    # pending 重试项没有原标题时，靠持久化的 restatement 标记恢复类型。
    assert is_restatement_announcement({
        "title": "pending financial announcement", "restatement": True,
    }) is True
    # 财务类别接口命中（标题写法不含标准关键词）时也认。
    assert is_restatement_announcement({
        "title": "关于2026年第三季度报告的更正公告", "_announcement_category": "q3",
    }) is True


def test_restatement_rows_to_write_keeps_only_changed_rows_and_columns() -> None:
    local = {
        "2026-09-30": {
            "stock_code": CODE, "report_date": "2026-09-30",
            "interest_expense": OLD_INTEREST, "revenue": 100.0,
            "selling_expenses": 42.0, "report_type": None,
        },
        "2025-12-31": {
            "stock_code": CODE, "report_date": "2025-12-31",
            "interest_expense": 100.0, "revenue": 100.0,
            "selling_expenses": 42.0, "report_type": None,
        },
    }
    rows = [
        # 只有 interest_expense 与本地不同；selling_expenses 源未给（None）不算变化。
        {"stock_code": CODE, "report_date": "2026-09-30",
         "interest_expense": NEW_INTEREST, "revenue": 100.0, "selling_expenses": None},
        # 与本地完全相同 → 整行丢弃。
        {"stock_code": CODE, "report_date": "2025-12-31",
         "interest_expense": 100.0, "revenue": 100.0, "selling_expenses": 42.0},
        # 本地没有的旧期 → 整行补入（不算"变化列"）。
        {"stock_code": CODE, "report_date": "2024-12-31",
         "interest_expense": 77.0, "revenue": 88.0},
    ]

    changed_rows, changed_fields = financial_history.restatement_rows_to_write(
        rows, local, stock_code=CODE,
    )

    assert changed_fields == {
        "2026-09-30": ["interest_expense"],
        "2024-12-31": ["interest_expense", "revenue"],
    }
    by_date = {row["report_date"]: row for row in changed_rows}
    assert set(by_date) == {"2026-09-30", "2024-12-31"}
    slim = by_date["2026-09-30"]
    assert slim["interest_expense"] == NEW_INTEREST
    assert "revenue" not in slim and "selling_expenses" not in slim
    assert slim[financial_history.RESTATEMENT_RAW_KEY]["revenue"] == 100.0
    assert by_date["2024-12-31"]["interest_expense"] == 77.0
    # 无任何变化时返回空，后续判 no_diff（不得 succeeded）。
    assert financial_history.restatement_rows_to_write(
        [rows[1]], local, stock_code=CODE,
    )[0] == []


# ── 2) 取数：restatement 要全量历史，只返回变化行 ───────────────────────


def test_fetch_trio_restatement_requests_full_history_and_returns_only_diff(
    duckdb_store: DuckDBStore,
) -> None:
    _prepare(duckdb_store)
    adapter = _AdapterManager(_source_rows())
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    updater.duck = duckdb_store
    updater.adapter_mgr = adapter

    outcomes, fetched = updater._fetch_financial_trio(CODE, restatement=True)

    # 历史已足够（15 期）也必须取全量：更正可能改往年旧期。
    assert adapter.nums == {data_type: "1000" for data_type in TRIO}
    assert [outcome["status"] for outcome in outcomes] == ["success"] * 3
    # 只有 income_statement 有变化行，balance/cash_flow 全同 → skipped 且不落库。
    assert set(fetched) == {"income_statement"}
    assert [o["data_type"] for o in outcomes if o.get("skipped")] == [
        "balance_sheet", "cash_flow",
    ]
    income_rows = fetched["income_statement"][1]
    assert len(income_rows) == 1
    assert income_rows[0]["report_date"] == "2026-09-30"
    assert income_rows[0]["interest_expense"] == NEW_INTEREST
    assert "revenue" not in income_rows[0]
    assert income_rows[0][financial_history.RESTATEMENT_RAW_KEY]["revenue"] == 100.0
    income_outcome = next(o for o in outcomes if o["data_type"] == "income_statement")
    assert income_outcome["changed_fields"] == {"2026-09-30": ["interest_expense"]}


def test_fetch_trio_normal_mode_still_skips_same_period(
    duckdb_store: DuckDBStore,
) -> None:
    """反向用例：普通公告（非更正）仍只写比本地更新的报告期，不碰旧期。"""
    _prepare(duckdb_store)
    adapter = _AdapterManager(_source_rows())
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    updater.duck = duckdb_store
    updater.adapter_mgr = adapter

    outcomes, fetched = updater._fetch_financial_trio(CODE)

    # 15 期 >= 10 → num=1；源仍给了 2026-09-30（=latest_local）与旧期 → 全被过滤。
    assert adapter.nums == {data_type: "1" for data_type in TRIO}
    assert fetched == {}
    assert all(o.get("skipped") for o in outcomes)
    # 旧值保持不动。
    rows = duckdb_store.read_query(
        "SELECT interest_expense FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )
    assert rows[0]["interest_expense"] == OLD_INTEREST


# ── 3) 落库：只写变化列、保留完整 raw_data、产生 fetch_batch/audit ──────


def test_refresh_financials_restatement_persists_change_and_is_idempotent(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    _prepare(duckdb_store)
    adapter = _AdapterManager(_source_rows())
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store, adapter_mgr=adapter)

    result = updater._refresh_financials([CODE], restatement_codes={CODE})

    assert result["succeeded_codes"] == [CODE]
    assert result["changed_codes"] == [CODE]
    assert result["restatement_results"] == {CODE: "changed"}
    assert result["failed_codes"] == []
    # 主表：interest_expense 已更新；未变化列（selling_expenses）保留；raw_data 是完整源行。
    rows = duckdb_store.read_query(
        "SELECT interest_expense, selling_expenses, raw_data FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )
    assert rows[0]["interest_expense"] == NEW_INTEREST
    assert rows[0]["selling_expenses"] == 42.0
    raw = json.loads(rows[0]["raw_data"])
    assert raw["interest_expense"] == NEW_INTEREST
    assert raw["revenue"] == 100.0
    assert financial_history.RESTATEMENT_RAW_KEY not in raw
    # 只为 income_statement 建了一个批，row_count=1（变化行数，不是历史总行数）。
    batches = duckdb_store.read_query(
        "SELECT data_type, row_count, source FROM fetch_batch ORDER BY data_type"
    )
    assert batches == [{"data_type": "income_statement", "row_count": 1, "source": "sina"}]
    # source_audit 只记变化列（不是把不变列也写一遍新版本）。
    audits = duckdb_store.read_query(
        "SELECT field_name, value, source FROM source_audit "
        "WHERE stock_code = ? AND report_date = '2026-09-30' ORDER BY field_name", [CODE],
    )
    assert audits == [{"field_name": "interest_expense", "value": NEW_INTEREST, "source": "sina"}]
    # 审计与 fetch_batch 已通过 batch_id 关联。
    linked = duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM source_audit a "
        "JOIN fetch_batch b ON b.batch_id = a.fetch_batch_id "
        "WHERE a.stock_code = ? AND a.field_name = 'interest_expense'", [CODE],
    )
    assert linked[0]["c"] == 1

    # 第二次抓同一份源数据：与本地已无差异 → no_diff、不 succeeded、不产生新批次。
    batches_before = duckdb_store.read_query("SELECT COUNT(*) AS c FROM fetch_batch")[0]["c"]
    audits_before = duckdb_store.read_query("SELECT COUNT(*) AS c FROM source_audit")[0]["c"]
    rerun = updater._refresh_financials([CODE], restatement_codes={CODE})
    assert rerun["succeeded_codes"] == []
    assert rerun["changed_codes"] == []
    assert rerun["restatement_results"] == {CODE: "no_diff"}
    assert rerun["pending_codes"] == [CODE]
    assert duckdb_store.read_query("SELECT COUNT(*) AS c FROM fetch_batch")[0]["c"] == batches_before
    assert duckdb_store.read_query("SELECT COUNT(*) AS c FROM source_audit")[0]["c"] == audits_before


def test_refresh_financials_restatement_partial_failure_writes_nothing(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """三表任一失败 → 本轮一行不落、failed；避免"只修一半后下轮无差异"被误判。"""
    _prepare(duckdb_store)
    rows = _source_rows()
    rows["cash_flow"] = []  # 让 cash_flow 失败
    adapter = _AdapterManager(rows)
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store, adapter_mgr=adapter)

    result = updater._refresh_financials([CODE], restatement_codes={CODE})

    assert result["succeeded_codes"] == []
    assert result["restatement_results"] == {CODE: "failed"}
    assert result["failed_codes"] == [CODE]
    assert duckdb_store.read_query(
        "SELECT interest_expense FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )[0]["interest_expense"] == OLD_INTEREST
    assert duckdb_store.read_query("SELECT COUNT(*) AS c FROM fetch_batch")[0]["c"] == 0


# ── 4) flow：无差异 → pending 不标 seen；到点转有限终态 ──────────────────


def _pending_payload(duckdb_store: DuckDBStore, sqlite_store: Any) -> dict[str, Any]:
    import sqlite3  # noqa: F401 - 只是确保 sqlite_store 可用

    rows = sqlite_store.query(
        "SELECT data_type, retry_count, max_retries, extra_json FROM retry_list "
        "WHERE stock_code = ? AND data_type = 'announcements'", [CODE],
    )
    assert len(rows) == 1
    return {
        "row": rows[0],
        "payload": json.loads(rows[0]["extra_json"]),
    }


def _correction_pending() -> dict[str, Any]:
    item = {
        "announcement_id": CORRECTION_ID, "stock_code": CODE,
        "title": "2026年第三季度报告（更正后）",
        "announcement_time": "2026-12-03 16:00:00+00:00",
        "_announcement_category": "q3",
    }
    return {
        "status": "available", "affected_stock_codes": [CODE],
        "affected_announcements": {CODE: [item]},
        "all_new_announcements": {CODE: [item]},
    }


def test_restatement_no_diff_flow_keeps_pending_and_does_not_mark_seen(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    _prepare(duckdb_store)
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store)
    _flow_mocks(updater, _correction_pending())
    updater._refresh_financials = lambda codes, **kwargs: {
        "status": "success", "succeeded_codes": [], "failed_codes": [],
        "pending_codes": list(codes),
        "restatement_results": {code: "no_diff" for code in codes},
    }

    updater.run_incremental_update()

    assert sqlite_store.query("SELECT * FROM announcement_registry") == []
    state = _pending_payload(duckdb_store, sqlite_store)
    assert state["payload"]["restatement"] is True
    assert state["payload"]["attempts"] == 1
    assert not state["payload"].get("restatement_terminal")
    assert state["payload"]["announcement_ids"] == [CORRECTION_ID]
    assert state["row"]["retry_count"] == 0


def test_restatement_no_diff_flow_reaches_finite_terminal_without_marking_seen(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    _prepare(duckdb_store)
    SeedSqlite(sqlite_store).retry(
        CODE, "announcements", adapter="cninfo",
        error="restatement not yet reflected in source; announcement remains pending",
        retry_count=0, max_retries=RESTATEMENT_MAX_VERIFY_ATTEMPTS,
        last_attempt=sql_now(),
        extra_json=json.dumps({
            "announcement_ids": [CORRECTION_ID], "restatement": True,
            "attempts": RESTATEMENT_MAX_VERIFY_ATTEMPTS - 1,
        }),
    )
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store)
    _flow_mocks(updater, _correction_pending())
    updater._refresh_financials = lambda codes, **kwargs: {
        "status": "success", "succeeded_codes": [], "failed_codes": [],
        "pending_codes": list(codes),
        "restatement_results": {code: "no_diff" for code in codes},
    }

    updater.run_incremental_update()

    # 终态：不标 seen、不再作为 pending 消费、不占重试任务。
    assert sqlite_store.query("SELECT * FROM announcement_registry") == []
    state = _pending_payload(duckdb_store, sqlite_store)
    assert state["payload"]["restatement_terminal"] is True
    assert state["payload"]["attempts"] == RESTATEMENT_MAX_VERIFY_ATTEMPTS
    assert state["row"]["retry_count"] == RESTATEMENT_MAX_VERIFY_ATTEMPTS
    assert updater._pending_announcement_items() == []


def test_terminal_restatement_announcement_is_not_rediscovered(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """终态公告仍在 45 天公告窗口内：公告发现必须把它当已处理，否则又循环重试。"""
    SeedSqlite(sqlite_store).retry(
        CODE, "announcements", adapter="cninfo", error="closed", retry_count=5, max_retries=5,
        last_attempt=sql_now(),
        extra_json=json.dumps({
            "announcement_ids": [CORRECTION_ID], "restatement": True,
            "attempts": RESTATEMENT_MAX_VERIFY_ATTEMPTS, "restatement_terminal": True,
        }),
    )
    announced = [{
        "announcement_id": CORRECTION_ID, "stock_code": CODE,
        "title": "2026年第三季度报告（更正后）",
        "announcement_time": "2026-12-03 16:00:00+00:00",
    }]

    class AnnouncementAdapter:
        def fetch(self, request: FetchRequest) -> FetchResult:
            return _result(announced, source="cninfo")

    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store,
                                 adapter_mgr=AnnouncementAdapter())
    result = updater._check_new_announcements(persist=False)

    assert result["status"] == "available"
    assert result["affected_stock_codes"] == []
    assert result["affected_announcements"] == {}


def test_restatement_changed_flow_marks_announcement_seen(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """实际写入变化的更正：succeeded → flow 才允许标 seen 并清掉 pending。"""
    _prepare(duckdb_store)
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store)
    _flow_mocks(updater, _correction_pending())
    updater._refresh_financials = lambda codes, **kwargs: {
        "status": "success", "succeeded_codes": list(codes), "failed_codes": [],
        "changed_codes": list(codes),
        "restatement_results": {code: "changed" for code in codes},
    }

    updater.run_incremental_update()

    rows = sqlite_store.query(
        "SELECT announcement_id, stock_code FROM announcement_registry"
    )
    assert rows == [{"announcement_id": CORRECTION_ID, "stock_code": CODE}]
    assert sqlite_store.query(
        "SELECT COUNT(*) AS c FROM retry_list WHERE data_type = 'announcements'"
    ) == [{"c": 0}]


def test_pending_announcement_items_carry_restatement_flags_and_skip_terminal(
    sqlite_store: Any,
) -> None:
    seed = SeedSqlite(sqlite_store)
    seed.retry(
        CODE, "announcements", adapter="cninfo", error="pending", last_attempt=sql_now(),
        extra_json=json.dumps({
            "announcement_ids": ["a-live"], "restatement": True, "attempts": 2,
        }),
    )
    seed.retry(
        "600000", "announcements", adapter="cninfo", error="closed", last_attempt=sql_now(),
        retry_count=5, max_retries=5,
        extra_json=json.dumps({
            "announcement_ids": ["a-dead"], "restatement": True,
            "attempts": 5, "restatement_terminal": True,
        }),
    )
    items = announcement.pending_announcement_items(sqlite_store)
    assert [(item["stock_code"], item["announcement_id"]) for item in items] == [
        (CODE, "a-live"),
    ]
    assert items[0]["restatement"] is True
    assert items[0]["attempts"] == 2
    assert announcement.terminal_announcement_ids(sqlite_store) == {"a-dead"}
