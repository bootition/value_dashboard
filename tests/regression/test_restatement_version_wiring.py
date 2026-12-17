"""重述更新链 → 字段级版本仓的自动落盘/幂等/失败回滚测试（task-5）。

核心不变量：
1. restatement 成功写主表+审计后，同一事务把"实际变化字段"的真实旧值/新值
   写进 financial_statement_version，并生成 financial_revision_event 链；
2. announcement_id / announcement_date / available_at（date-only→next trading day）
   / source 与公告一致；旧值链真实（不把历史 NULL 当旧值）；
3. 002714 手工两版已存在时重放不重复；同源重放幂等；
4. no_diff / partial fail / 版本写入失败 → 不写版本；版本失败与主表同事务
   回滚，绝不"公告标成功但版本缺失"。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.core.financial_versions import (
    FinancialVersionInput,
    as_of_versions,
    get_field_history,
    latest_versions,
    record_versions,
)
from app.core.storage.duckdb_store import DuckDBStore
from app.core.update import IncrementalUpdater
from tests.regression.test_restatement_refresh import (
    CODE,
    NEW_INTEREST,
    NEW_INTEREST_INCOME,
    OLD_INTEREST,
    OLD_INTEREST_INCOME,
    TRADING_DATES,
    _AdapterManager,
    _meta,
    _prepare,
    _source_rows,
)

TARGET = "2026-09-30"
ORIGINAL_AID = "1225639870"
CORRECTION_AID = "1225706704"


def _seed_original_announcement(sqlite_store: Any) -> None:
    sqlite_store.execute(
        "INSERT OR IGNORE INTO announcement_registry "
        "(announcement_id, stock_code, announcement_time, title) VALUES (?, ?, ?, ?)",
        [ORIGINAL_AID, CODE, "2026-10-29 16:00:00+00:00", "2026年第三季度报告"],
    )


def _manual_two_versions(duckdb_store: DuckDBStore) -> None:
    """按正式库手工样本写 002714 interest_expense 两版（source=alphapilot）。"""
    inputs = [
        FinancialVersionInput(
            stock_code=CODE, statement="income_statement", report_date=TARGET,
            field_name="interest_expense", value=OLD_INTEREST,
            announcement_id=ORIGINAL_AID, announcement_date="2026-10-30",
            period_start="2026-01-01", period_end=TARGET, unit="CNY",
            source="alphapilot_free_query", source_version_order=1,
            revision_kind="original", revision_reason="2026 三季报原公告 1225639870",
        ),
        FinancialVersionInput(
            stock_code=CODE, statement="income_statement", report_date=TARGET,
            field_name="interest_expense", value=NEW_INTEREST,
            announcement_id=CORRECTION_AID, announcement_date="2026-12-04",
            period_start="2026-01-01", period_end=TARGET, unit="CNY",
            source="alphapilot_free_query", source_version_order=2,
            revision_kind="correction", revision_reason="2026 三季报更正后公告 1225706704",
        ),
    ]
    result = record_versions(duckdb_store, inputs, trading_dates=TRADING_DATES)
    assert result.inserted == 2
    assert result.inserted_events == 1


def test_restatement_success_auto_writes_versions_events_and_true_old_chain(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    _prepare(duckdb_store)
    _seed_original_announcement(sqlite_store)
    updater = IncrementalUpdater(
        duck=duckdb_store, sqlite=sqlite_store,
        adapter_mgr=_AdapterManager(_source_rows()),
    )

    result = updater._refresh_financials(
        [CODE], restatement_codes={CODE},
        restatement_announcements={CODE: _meta()},
        restatement_trading_dates=TRADING_DATES,
    )

    assert result["succeeded_codes"] == [CODE]
    # 两字段 × (旧值+新值) = 4 个版本；只有目标期，历史 NULL/非目标期没有版本。
    versions = duckdb_store.read_query(
        "SELECT * FROM financial_statement_version "
        "WHERE stock_code = ? ORDER BY field_name, available_at, source_version_order",
        [CODE],
    )
    assert len(versions) == 4
    assert all(row["report_date"] == date(2026, 9, 30) for row in versions)
    by_field: dict[str, list[dict[str, Any]]] = {}
    for row in versions:
        by_field.setdefault(row["field_name"], []).append(row)
    assert set(by_field) == {"interest_expense", "interest_income"}

    expected = {
        "interest_expense": (OLD_INTEREST, NEW_INTEREST),
        "interest_income": (OLD_INTEREST_INCOME, NEW_INTEREST_INCOME),
    }
    for field_name, (old_value, new_value) in expected.items():
        old_row, new_row = by_field[field_name]
        # 旧值版：原公告 id/日期 + next trading day 保守可见时间。
        assert old_row["value"] == old_value
        assert old_row["announcement_id"] == ORIGINAL_AID
        assert old_row["announcement_date"] == date(2026, 10, 30)
        assert old_row["available_at"] == datetime(2026, 11, 2)
        assert old_row["available_precision"] == "date_only_conservative"
        assert old_row["revision_kind"] == "original"
        assert old_row["source_version_order"] == 1
        assert old_row["previous_version_key"] is None
        assert old_row["unit"] == "CNY"
        assert old_row["statement_scope"] == "consolidated"
        assert old_row["period_start"] == date(2026, 1, 1)
        assert old_row["period_end"] == date(2026, 9, 30)
        # 新值版：真实更正公告 + previous 链。
        assert new_row["value"] == new_value
        assert new_row["announcement_id"] == CORRECTION_AID
        assert new_row["announcement_date"] == date(2026, 12, 4)
        assert new_row["available_at"] == datetime(2026, 12, 7)
        assert new_row["revision_kind"] == "correction"
        assert new_row["source_version_order"] == 2
        assert new_row["previous_version_key"] == old_row["version_key"]
        assert new_row["source"] == "sina"

    events = duckdb_store.read_query(
        "SELECT * FROM financial_revision_event WHERE stock_code = ? ORDER BY field_name",
        [CODE],
    )
    assert len(events) == 2
    for event, field_name in zip(events, ("interest_expense", "interest_income"), strict=True):
        old_row, new_row = by_field[field_name]
        assert event["announcement_id"] == CORRECTION_AID
        assert event["announcement_date"] == date(2026, 12, 4)
        assert event["available_at"] == datetime(2026, 12, 7)
        assert event["previous_version_key"] == old_row["version_key"]
        assert event["new_version_key"] == new_row["version_key"]
        assert event["revision_kind"] == "correction"

    # PIT：更正可见前（12-04）仍是旧值；12-07 起两个字段都是新值。
    before = as_of_versions(
        duckdb_store, "2026-12-04", stock_code=CODE,
        statement="income_statement", report_date=TARGET,
    )
    assert {row.field_name: row.value for row in before} == {
        "interest_expense": OLD_INTEREST,
        "interest_income": OLD_INTEREST_INCOME,
    }
    after = as_of_versions(
        duckdb_store, "2026-12-07", stock_code=CODE,
        statement="income_statement", report_date=TARGET,
    )
    assert {row.field_name: row.value for row in after} == {
        "interest_expense": NEW_INTEREST,
        "interest_income": NEW_INTEREST_INCOME,
    }
    latest = latest_versions(
        duckdb_store, stock_code=CODE, statement="income_statement", report_date=TARGET,
    )
    assert {row.field_name: row.value for row in latest} == {
        "interest_expense": NEW_INTEREST,
        "interest_income": NEW_INTEREST_INCOME,
    }


def test_manual_two_versions_replay_is_idempotent_and_auto_adds_missing_field(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """002714 手工已有 interest_expense 两版：自动重放不重复，只补缺的 interest_income。"""
    _prepare(duckdb_store)
    _seed_original_announcement(sqlite_store)
    _manual_two_versions(duckdb_store)
    before = duckdb_store.read_query(
        "SELECT field_name, COUNT(*) AS c FROM financial_statement_version "
        "WHERE stock_code = ? GROUP BY 1 ORDER BY 1", [CODE],
    )
    assert before == [{"field_name": "interest_expense", "c": 2}]
    old_manual = get_field_history(
        duckdb_store, CODE, "income_statement", TARGET, "interest_expense",
    )
    assert [row.value for row in old_manual] == [OLD_INTEREST, NEW_INTEREST]
    old_keys = [row.version_key for row in old_manual]

    updater = IncrementalUpdater(
        duck=duckdb_store, sqlite=sqlite_store,
        adapter_mgr=_AdapterManager(_source_rows()),
    )
    kwargs = {
        "restatement_codes": {CODE},
        "restatement_announcements": {CODE: _meta()},
        "restatement_trading_dates": TRADING_DATES,
    }
    result = updater._refresh_financials([CODE], **kwargs)
    assert result["succeeded_codes"] == [CODE]

    after = duckdb_store.read_query(
        "SELECT field_name, COUNT(*) AS c FROM financial_statement_version "
        "WHERE stock_code = ? GROUP BY 1 ORDER BY 1", [CODE],
    )
    assert after == [
        {"field_name": "interest_expense", "c": 2},  # 手工两版：未多插
        {"field_name": "interest_income", "c": 2},   # 自动补旧值+新值
    ]
    expense_after = get_field_history(
        duckdb_store, CODE, "income_statement", TARGET, "interest_expense",
    )
    assert [row.version_key for row in expense_after] == old_keys
    income_after = get_field_history(
        duckdb_store, CODE, "income_statement", TARGET, "interest_income",
    )
    assert [row.value for row in income_after] == [OLD_INTEREST_INCOME, NEW_INTEREST_INCOME]
    assert income_after[0].previous_version_key is None
    assert income_after[1].previous_version_key == income_after[0].version_key
    # 事件：手工 expense 1 条 + 自动 income 1 条。
    assert duckdb_store.read_query(
        "SELECT field_name, COUNT(*) AS c FROM financial_revision_event "
        "WHERE stock_code = ? GROUP BY 1 ORDER BY 1", [CODE],
    ) == [
        {"field_name": "interest_expense", "c": 1},
        {"field_name": "interest_income", "c": 1},
    ]

    # 再次重放：主表已无差异 → no_diff；版本/事件数量不变。
    versions_before = duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_statement_version"
    )[0]["c"]
    events_before = duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_revision_event"
    )[0]["c"]
    rerun = updater._refresh_financials([CODE], **kwargs)
    assert rerun["restatement_results"] == {CODE: "no_diff"}
    assert rerun["succeeded_codes"] == []
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_statement_version"
    )[0]["c"] == versions_before
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_revision_event"
    )[0]["c"] == events_before


def test_version_write_failure_rolls_back_main_table_audit_and_versions(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """无交易日历 → 版本写失败：主表/审计/版本全回滚，code 不 succeeded。"""
    _prepare(duckdb_store)
    _seed_original_announcement(sqlite_store)
    updater = IncrementalUpdater(
        duck=duckdb_store, sqlite=sqlite_store,
        adapter_mgr=_AdapterManager(_source_rows()),
    )

    result = updater._refresh_financials(
        [CODE], restatement_codes={CODE},
        restatement_announcements={CODE: _meta()},
        restatement_trading_dates=[],  # 显式空日历 → resolve_availability 必失败
    )

    assert result["succeeded_codes"] == []
    assert result["restatement_results"] == {CODE: "failed"}
    assert result["failed_codes"] == [CODE]
    # 主表仍是旧值（与版本同一事务回滚）。
    rows = duckdb_store.read_query(
        "SELECT interest_expense, interest_income FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )
    assert rows == [{
        "interest_expense": OLD_INTEREST, "interest_income": OLD_INTEREST_INCOME,
    }]
    for table in (
        "fetch_batch", "source_audit",
        "financial_statement_version", "financial_revision_event",
    ):
        assert duckdb_store.read_query(f"SELECT COUNT(*) AS c FROM {table}")[0]["c"] == 0


def test_missing_announcement_metadata_fails_without_writing(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """提供 restatement code 却无公告上下文：不能静默成功（否则无版本）。"""
    _prepare(duckdb_store)
    updater = IncrementalUpdater(
        duck=duckdb_store, sqlite=sqlite_store,
        adapter_mgr=_AdapterManager(_source_rows()),
    )

    result = updater._refresh_financials([CODE], restatement_codes={CODE})

    assert result["succeeded_codes"] == []
    assert result["restatement_results"] == {CODE: "failed"}
    assert duckdb_store.read_query(
        "SELECT interest_expense FROM income_statement "
        "WHERE stock_code = ? AND report_date = '2026-09-30'", [CODE],
    )[0]["interest_expense"] == OLD_INTEREST
    assert duckdb_store.read_query("SELECT COUNT(*) AS c FROM fetch_batch")[0]["c"] == 0
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_statement_version"
    )[0]["c"] == 0
