"""定期报告更正/修订（restatement）刷新的回归测试（2026-12 002714 事故）。

事故一：2026-12-04 的 `2026年第三季度报告（更正后）` 公告被正常发现、Sina 也
重新抓回 2026-09-30 一行，但被 `rows_to_write` 的 `report_date > latest_local`
过滤掉；随后 `_refresh_financials` 仍以"本地已有最新期"判成功，公告被永久
标 seen，`interest_expense` 旧值永久保留。

事故二（2026-12-17 新证据）：Sina num=1000 返回 60 期，若全历史 diff，会把
本地 NULL 的历史明细缺口当成"更正"（1205 项/60 期）。因此这里钉死：

1. 更正公告要从标题/类别解析目标报告期；只有目标期进入 diff/落库；
2. 无目标期时保守：只比较本地本来有行、本来非 NULL 的字段，绝不插入新期/NULL→值；
3. 2026Q3 同时变化 interest_expense 与 interest_income 两字段；
4. 源仍返回旧值/同值 → 不得 succeeded / 不得标 seen；累计有限轮次后转终态；
5. 普通定期报告保持原过滤与原成功判据；终态公告不再被重新发现。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from typing import Any

from app.core.adapters.base import FetchRequest, FetchResult, SourceMetadata
from app.core.storage.duckdb_store import DuckDBStore
from app.core.update import IncrementalUpdater
from app.core.update_parts import announcement, financial_history
from app.core.update_parts.announcement import (
    RESTATEMENT_MAX_VERIFY_ATTEMPTS,
    is_restatement_announcement,
    parse_announcement_report_period,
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
OLD_INTEREST_INCOME = 202391626.58
NEW_INTEREST_INCOME = 62726575.06
TARGET_PERIOD = "2026-09-30"
TRADING_DATES = (
    date(2026, 10, 30), date(2026, 11, 2), date(2026, 12, 4), date(2026, 12, 7),
)


def _meta() -> dict[str, Any]:
    return {
        "announcement_id": "1225706704",
        "announcement_date": date(2026, 12, 4),
        "title": "2026年第三季度报告（更正后）",
        "target_report_date": date(2026, 9, 30),
        "period_ambiguous": False,
    }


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
            code, period, revenue=100.0, interest_expense=100.0,
            interest_income=100.0, selling_expenses=42.0,
        )
        seed.cash_flow(code, period, cf_from_operating=10.0)


def _prepare(duckdb_store: DuckDBStore) -> None:
    seed = Seed(duckdb_store)
    seed.stock(CODE, name="牧原股份", exchange="SZSE", is_listed=True)
    _seed_periods(seed, CODE, READY_PERIODS)
    seed.income(
        CODE, "2026-09-30", overwrite=True,
        revenue=100.0, interest_expense=OLD_INTEREST,
        interest_income=OLD_INTEREST_INCOME, selling_expenses=42.0,
    )
    # 历史明细缺口：本地只有 revenue，interest_expense/interest_income 为 NULL。
    seed.income(CODE, "2019-12-31", revenue=1.0)


def _source_rows() -> dict[str, list[dict[str, Any]]]:
    """模拟 Sina num=1000 的 60 期全历史：只有 2026-09-30 两个字段是目标期变更。

    另刻意加入：
    * 2019-12-31（本地 NULL 字段，源有值）→ 不得当更正；
    * 2018-12-31（本地整期缺失，源有值）→ 不得插新期；
    * 2024-12-31（本地非 NULL、源不同）→ 非目标期，不得进入本次更正。
    """
    income = [
        {"stock_code": CODE, "report_date": "2026-09-30", "revenue": 100.0,
         "interest_expense": NEW_INTEREST, "interest_income": NEW_INTEREST_INCOME,
         "selling_expenses": 42.0},
        {"stock_code": CODE, "report_date": "2025-12-31", "revenue": 100.0,
         "interest_expense": 100.0, "interest_income": 100.0, "selling_expenses": 42.0},
        {"stock_code": CODE, "report_date": "2024-12-31", "revenue": 100.0,
         "interest_expense": 555.0, "interest_income": 100.0, "selling_expenses": 42.0},
        {"stock_code": CODE, "report_date": "2019-12-31", "revenue": 1.0,
         "interest_expense": 888.0, "interest_income": 777.0, "selling_expenses": 66.0},
        {"stock_code": CODE, "report_date": "2018-12-31", "revenue": 9.0,
         "interest_expense": 999.0, "interest_income": 888.0, "selling_expenses": 1.0},
    ]
    other = [
        {"stock_code": CODE, "report_date": "2026-09-30",
         "total_assets": 100.0, "total_liabilities": 20.0, "total_equity": 80.0},
        {"stock_code": CODE, "report_date": "2025-12-31",
         "total_assets": 100.0, "total_liabilities": 20.0, "total_equity": 80.0},
        {"stock_code": CODE, "report_date": "2019-12-31",
         "total_assets": 5.0, "total_liabilities": 1.0, "total_equity": 4.0},
    ]
    return {
        "balance_sheet": other,
        "income_statement": income,
        "cash_flow": [
            {"stock_code": CODE, "report_date": "2026-09-30", "cf_from_operating": 10.0},
            {"stock_code": CODE, "report_date": "2025-12-31", "cf_from_operating": 10.0},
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


# ── 1) 报告期解析 + 公告识别 ────────────────────────────────────────────


def test_parse_announcement_report_period_from_title_and_category() -> None:
    assert parse_announcement_report_period("2026年第三季度报告（更正后）") == (
        date(2026, 9, 30), False,
    )
    assert parse_announcement_report_period("2026年半年度报告（修订版）") == (
        date(2026, 6, 30), False,
    )
    assert parse_announcement_report_period("2026年第一季度报告（更正后）") == (
        date(2026, 3, 31), False,
    )
    assert parse_announcement_report_period("2025年年度报告（更正公告）") == (
        date(2025, 12, 31), False,
    )
    assert parse_announcement_report_period("2026年半年度报告摘要（更正后）") == (
        date(2026, 6, 30), False,
    )
    # 多个不同期间 → 保守标 ambiguous，不猜。
    assert parse_announcement_report_period("2024年年度报告及2025年第一季度报告（更正后）") == (
        None, True,
    )
    # 只有"前期差错更正"没有期间：无标题结果，不猜。
    assert parse_announcement_report_period("关于前期会计差错更正的公告") == (None, False)
    # 标题无期间时，类别 + 公告日可推出（q3 在当年 12 月 → 当年 09-30）。
    assert parse_announcement_report_period(
        "关于定期报告的更正公告", announcement_date=date(2026, 12, 4),
        announcement_category="q3",
    ) == (date(2026, 9, 30), False)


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
    assert is_restatement_announcement({
        "title": "pending financial announcement", "restatement": True,
    }) is True
    assert is_restatement_announcement({
        "title": "关于2026年第三季度报告的更正公告", "_announcement_category": "q3",
    }) is True


# ── 2) 纯函数：只留目标期/真实变化字段 ─────────────────────────────────


def test_restatement_rows_to_write_target_only_and_true_old_values() -> None:
    local = {
        "2026-09-30": {
            "stock_code": CODE, "report_date": "2026-09-30",
            "interest_expense": OLD_INTEREST, "interest_income": OLD_INTEREST_INCOME,
            "revenue": 100.0, "selling_expenses": 42.0, "report_type": None,
        },
        "2024-12-31": {
            "stock_code": CODE, "report_date": "2024-12-31",
            "interest_expense": 100.0, "interest_income": 100.0, "revenue": 100.0,
        },
        "2019-12-31": {
            "stock_code": CODE, "report_date": "2019-12-31",
            "interest_expense": None, "interest_income": None, "revenue": 1.0,
        },
    }
    rows = [
        {"stock_code": CODE, "report_date": "2026-09-30",
         "interest_expense": NEW_INTEREST, "interest_income": NEW_INTEREST_INCOME,
         "revenue": 100.0, "selling_expenses": None},
        {"stock_code": CODE, "report_date": "2024-12-31",
         "interest_expense": 555.0, "interest_income": 100.0, "revenue": 100.0},
        {"stock_code": CODE, "report_date": "2019-12-31",
         "interest_expense": 888.0, "interest_income": 777.0, "revenue": 1.0},
        {"stock_code": CODE, "report_date": "2018-12-31",
         "interest_expense": 999.0, "interest_income": 888.0, "revenue": 9.0},
    ]

    changed_rows, changed_fields = financial_history.restatement_rows_to_write(
        rows, local, stock_code=CODE, target_report_date=TARGET_PERIOD,
    )

    assert changed_fields == {
        "2026-09-30": ["interest_expense", "interest_income"],
    }
    assert len(changed_rows) == 1
    slim = changed_rows[0]
    assert slim["report_date"] == "2026-09-30"
    assert slim["interest_expense"] == NEW_INTEREST
    assert slim["interest_income"] == NEW_INTEREST_INCOME
    assert "revenue" not in slim and "selling_expenses" not in slim
    # 真实旧值（不是 NULL/其他期），原始行完整保留。
    assert slim[financial_history.RESTATEMENT_OLD_KEY] == {
        "interest_expense": OLD_INTEREST, "interest_income": OLD_INTEREST_INCOME,
    }
    assert slim[financial_history.RESTATEMENT_RAW_KEY]["revenue"] == 100.0
    # 非目标期即使本地有差异也不进入本次更正。
    assert all(row["report_date"] == "2026-09-30" for row in changed_rows)

    # 无目标期（如"关于前期会计差错更正的公告"）：保守模式 → 只比本地
    # 非 NULL 的既有行；2019 的 NULL 与 2018 的缺行都不扩散。
    conservative, conservative_fields = financial_history.restatement_rows_to_write(
        rows, local, stock_code=CODE,
    )
    assert set(conservative_fields) == {"2026-09-30", "2024-12-31"}
    assert "2019-12-31" not in conservative_fields
    assert "2018-12-31" not in conservative_fields
    # 多个期间/歧义 → 整批保守跳过。
    assert financial_history.restatement_rows_to_write(
        rows, local, stock_code=CODE, target_report_date=TARGET_PERIOD,
        ambiguous_period=True,
    ) == ([], {})


# ── 3) 取数：全量历史，仅目标期变化行 ───────────────────────────────────


def test_fetch_trio_restatement_requests_full_history_and_returns_only_target_diff(
    duckdb_store: DuckDBStore,
) -> None:
    _prepare(duckdb_store)
    adapter = _AdapterManager(_source_rows())
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    updater.duck = duckdb_store
    updater.adapter_mgr = adapter

    outcomes, fetched = updater._fetch_financial_trio(
        CODE, restatement=True, target_report_date=TARGET_PERIOD,
    )

    # 历史已足够（15+ 期）也必须取全量：更正可能改往年旧期。
    assert adapter.nums == {data_type: "1000" for data_type in TRIO}
    assert [outcome["status"] for outcome in outcomes] == ["success"] * 3
    # 只有 income_statement 有目标期变化；balance/cash 全同 → skipped。
    assert set(fetched) == {"income_statement"}
    assert [o["data_type"] for o in outcomes if o.get("skipped")] == [
        "balance_sheet", "cash_flow",
    ]
    income_rows = fetched["income_statement"][1]
    assert len(income_rows) == 1
    assert income_rows[0]["report_date"] == "2026-09-30"
    assert income_rows[0]["interest_expense"] == NEW_INTEREST
    assert income_rows[0]["interest_income"] == NEW_INTEREST_INCOME
    assert income_rows[0][financial_history.RESTATEMENT_OLD_KEY] == {
        "interest_expense": OLD_INTEREST, "interest_income": OLD_INTEREST_INCOME,
    }
    assert "revenue" not in income_rows[0]
    income_outcome = next(o for o in outcomes if o["data_type"] == "income_statement")
    assert income_outcome["changed_fields"] == {
        "2026-09-30": ["interest_expense", "interest_income"],
    }


def test_fetch_trio_restatement_ambiguous_period_skips_everything(
    duckdb_store: DuckDBStore,
) -> None:
    _prepare(duckdb_store)
    adapter = _AdapterManager(_source_rows())
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    updater.duck = duckdb_store
    updater.adapter_mgr = adapter

    outcomes, fetched = updater._fetch_financial_trio(
        CODE, restatement=True, period_ambiguous=True,
    )

    assert fetched == {}
    assert all(o.get("skipped") for o in outcomes)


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

    assert adapter.nums == {data_type: "1" for data_type in TRIO}
    assert fetched == {}
    assert all(o.get("skipped") for o in outcomes)
    rows = duckdb_store.read_query(
        "SELECT interest_expense FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )
    assert rows[0]["interest_expense"] == OLD_INTEREST


# ── 4) 落库：两字段都写；只写变化列；保持 raw_data；幂等 ────────────────


def test_refresh_financials_restatement_persists_two_fields_and_is_idempotent(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    _prepare(duckdb_store)
    adapter = _AdapterManager(_source_rows())
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store, adapter_mgr=adapter)
    kwargs = {
        "restatement_codes": {CODE},
        "restatement_announcements": {CODE: _meta()},
        "restatement_trading_dates": TRADING_DATES,
    }

    result = updater._refresh_financials([CODE], **kwargs)

    assert result["succeeded_codes"] == [CODE]
    assert result["changed_codes"] == [CODE]
    assert result["restatement_results"] == {CODE: "changed"}
    assert result["failed_codes"] == []
    rows = duckdb_store.read_query(
        "SELECT interest_expense, interest_income, selling_expenses, raw_data "
        "FROM income_statement WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )
    assert rows[0]["interest_expense"] == NEW_INTEREST
    assert rows[0]["interest_income"] == NEW_INTEREST_INCOME
    assert rows[0]["selling_expenses"] == 42.0
    raw = json.loads(rows[0]["raw_data"])
    assert raw["interest_expense"] == NEW_INTEREST and raw["revenue"] == 100.0
    assert financial_history.RESTATEMENT_RAW_KEY not in raw
    # 非目标期/本地 NULL 期/缺失期保持原样（不被本次更正污染）。
    assert duckdb_store.read_query(
        "SELECT interest_expense FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2024-12-31'", [CODE],
    )[0]["interest_expense"] == 100.0
    assert duckdb_store.read_query(
        "SELECT interest_expense, interest_income FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2019-12-31'", [CODE],
    )[0] == {"interest_expense": None, "interest_income": None}
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2018-12-31'", [CODE],
    )[0]["c"] == 0
    # fetch_batch 只为 income_statement 建 1 批，row_count=1；source_audit 两字段。
    batches = duckdb_store.read_query(
        "SELECT data_type, row_count, source FROM fetch_batch ORDER BY data_type"
    )
    assert batches == [{"data_type": "income_statement", "row_count": 1, "source": "sina"}]
    audits = duckdb_store.read_query(
        "SELECT field_name, value FROM source_audit "
        "WHERE stock_code = ? AND report_date = '2026-09-30' ORDER BY field_name", [CODE],
    )
    assert audits == [
        {"field_name": "interest_expense", "value": NEW_INTEREST},
        {"field_name": "interest_income", "value": NEW_INTEREST_INCOME},
    ]

    # 第二次抓同一份源数据：本地已无差异 → no_diff、不 succeeded、不新增批次/版本。
    versions_before = duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_statement_version"
    )[0]["c"]
    events_before = duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_revision_event"
    )[0]["c"]
    batches_before = duckdb_store.read_query("SELECT COUNT(*) AS c FROM fetch_batch")[0]["c"]
    rerun = updater._refresh_financials([CODE], **kwargs)
    assert rerun["succeeded_codes"] == []
    assert rerun["restatement_results"] == {CODE: "no_diff"}
    assert rerun["pending_codes"] == [CODE]
    assert duckdb_store.read_query("SELECT COUNT(*) AS c FROM fetch_batch")[0]["c"] == batches_before
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_statement_version"
    )[0]["c"] == versions_before
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_revision_event"
    )[0]["c"] == events_before


def test_refresh_financials_restatement_partial_failure_writes_nothing(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """三表任一失败 → 本轮一行不落、无版本、failed。"""
    _prepare(duckdb_store)
    rows = _source_rows()
    rows["cash_flow"] = []
    adapter = _AdapterManager(rows)
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store, adapter_mgr=adapter)

    result = updater._refresh_financials(
        [CODE], restatement_codes={CODE},
        restatement_announcements={CODE: _meta()},
        restatement_trading_dates=TRADING_DATES,
    )

    assert result["succeeded_codes"] == []
    assert result["restatement_results"] == {CODE: "failed"}
    assert result["failed_codes"] == [CODE]
    assert duckdb_store.read_query(
        "SELECT interest_expense FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )[0]["interest_expense"] == OLD_INTEREST
    assert duckdb_store.read_query("SELECT COUNT(*) AS c FROM fetch_batch")[0]["c"] == 0
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_statement_version"
    )[0]["c"] == 0
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_revision_event"
    )[0]["c"] == 0


# ── 5) flow：无差异 → pending 不标 seen；到点转有限终态 ──────────────────


def _pending_payload(sqlite_store: Any) -> dict[str, Any]:
    rows = sqlite_store.query(
        "SELECT data_type, retry_count, max_retries, extra_json FROM retry_list "
        "WHERE stock_code = ? AND data_type = 'announcements'", [CODE],
    )
    assert len(rows) == 1
    return {"row": rows[0], "payload": json.loads(rows[0]["extra_json"])}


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
    state = _pending_payload(sqlite_store)
    assert state["payload"]["restatement"] is True
    assert state["payload"]["attempts"] == 1
    assert not state["payload"].get("restatement_terminal")
    assert state["payload"]["announcement_ids"] == [CORRECTION_ID]
    assert state["payload"]["announcement_date"] == "2026-12-04"
    assert state["payload"]["target_report_date"] == "2026-09-30"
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

    assert sqlite_store.query("SELECT * FROM announcement_registry") == []
    state = _pending_payload(sqlite_store)
    assert state["payload"]["restatement_terminal"] is True
    assert state["payload"]["attempts"] == RESTATEMENT_MAX_VERIFY_ATTEMPTS
    assert state["row"]["retry_count"] == RESTATEMENT_MAX_VERIFY_ATTEMPTS
    assert updater._pending_announcement_items() == []


def test_terminal_restatement_announcement_is_not_rediscovered(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """终态公告仍在 45 天窗口内：公告发现必须把它当已处理，否则又循环重试。"""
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
            "announcement_date": "2026-12-04",
            "announcement_title": "2026年第三季度报告（更正后）",
            "target_report_date": "2026-09-30",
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
    assert items[0]["announcement_date"] == "2026-12-04"
    assert items[0]["target_report_date"] == "2026-09-30"
    assert announcement.terminal_announcement_ids(sqlite_store) == {"a-dead"}
