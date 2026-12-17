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
from app.core.financial_versions.ingest import repair_unknown_old_version_visibilities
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


# ── 6) registry 无原公告时：financial_report_dates 回退 + 212 条修复 ─────


def _seed_frd(
    duckdb_store: DuckDBStore, report_date: str, announce_date,
    *, source: str = "eastmoney_f10",
) -> None:
    duckdb_store.write_query(
        "INSERT INTO financial_report_dates "
        "(stock_code, report_date, announce_date, source, fetch_time, batch_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [CODE, report_date, announce_date, source, datetime(2026, 12, 17), "test-frd"],
    )


def test_registry_missing_old_value_uses_financial_report_dates_fallback(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    _prepare(duckdb_store)
    # 注意：这里不往 announcement_registry 插原公告（模拟 registry 查不到）。
    _seed_frd(duckdb_store, TARGET, date(2026, 10, 30))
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
    for field_name, (old_value, new_value) in {
        "interest_expense": (OLD_INTEREST, NEW_INTEREST),
        "interest_income": (OLD_INTEREST_INCOME, NEW_INTEREST_INCOME),
    }.items():
        history = get_field_history(
            duckdb_store, CODE, "income_statement", TARGET, field_name,
        )
        assert [row.value for row in history] == [old_value, new_value]
        old_row, new_row = history
        # FRD 回退：原公告 id 不编造（NULL/unknown），但真实原公告日 + next_trading_day。
        assert old_row.announcement_id is None
        assert old_row.revision_kind == "unknown"
        assert old_row.announcement_date == date(2026, 10, 30)
        assert old_row.available_at == datetime(2026, 11, 2)
        assert old_row.available_precision == "date_only_conservative"
        assert old_row.previous_version_key is None
        assert new_row.announcement_id == CORRECTION_AID
        assert new_row.previous_version_key == old_row.version_key
    # 更正前（12-04）as-of 能查到旧值；12-07 起是新值。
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


def test_frd_announce_date_after_correction_is_not_used(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """FRD 的公告日晚于更正日 → 不可信，不用；也不得把更正日当旧可见日。"""
    _prepare(duckdb_store)
    _seed_frd(duckdb_store, TARGET, date(2026, 12, 10))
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
    versions = duckdb_store.read_query(
        "SELECT field_name, value, announcement_id, revision_kind, announcement_date, "
        "available_at, previous_version_key FROM financial_statement_version "
        "WHERE stock_code = ? ORDER BY field_name", [CODE],
    )
    # 无可靠原公告 → 不写旧值版；只写 2 个更正新版，且没有任何 old 用 12-10 当可见日。
    assert len(versions) == 2
    assert [row["field_name"] for row in versions] == [
        "interest_expense", "interest_income",
    ]
    for row in versions:
        assert row["value"] in {NEW_INTEREST, NEW_INTEREST_INCOME}
        assert row["announcement_id"] == CORRECTION_AID
        assert row["revision_kind"] == "correction"
        assert row["announcement_date"] != date(2026, 12, 10)
        assert row["previous_version_key"] is None
    before = as_of_versions(
        duckdb_store, "2026-12-04", stock_code=CODE,
        statement="income_statement", report_date=TARGET,
    )
    assert before == []  # 既不伪造旧值可见性，新版也尚未可用


def test_auto_calendar_covers_original_date_far_before_correction_window(
    duckdb_store: DuckDBStore, sqlite_store: Any,
) -> None:
    """未显式注入日历时：旧值原公告日可能在更正日 ±20 天窗口之外，仍须正确算可见日。"""
    _prepare(duckdb_store)
    _seed_original_announcement(sqlite_store)
    for trade_date in (date(2026, 10, 30), date(2026, 11, 2), date(2026, 12, 4), date(2026, 12, 7)):
        duckdb_store.write_query(
            "INSERT INTO price_daily_raw (stock_code, trade_date) VALUES (?, ?)",
            [CODE, trade_date],
        )
    updater = IncrementalUpdater(
        duck=duckdb_store, sqlite=sqlite_store,
        adapter_mgr=_AdapterManager(_source_rows()),
    )

    result = updater._refresh_financials(
        [CODE], restatement_codes={CODE},
        restatement_announcements={CODE: _meta()},
        restatement_trading_dates=None,  # 走默认 price_daily_raw 日历
    )

    assert result["succeeded_codes"] == [CODE]
    old_row = duckdb_store.read_query(
        "SELECT announcement_date, available_at, announcement_id, revision_kind "
        "FROM financial_statement_version WHERE stock_code = ? AND field_name = "
        "'interest_expense' AND revision_kind = 'original'", [CODE],
    )[0]
    # 原公告日 10-30 在更正日 12-04 的 -20 天窗口之外；仍必须取 11-02，而非窗口首日。
    assert old_row["announcement_date"] == date(2026, 10, 30)
    assert old_row["available_at"] == datetime(2026, 11, 2)
    assert old_row["announcement_id"] == ORIGINAL_AID


def _seed_unknown_old_pair(duckdb_store: DuckDBStore) -> tuple[str, str, datetime, datetime]:
    """预置旧逻辑产物：unknown 旧值版挂在更正日、新版挂在严格更正公告上。"""
    old_input = FinancialVersionInput(
        stock_code=CODE, statement="income_statement", report_date=TARGET,
        field_name="interest_expense", value=OLD_INTEREST,
        announcement_id=None, announcement_date="2026-12-04",
        period_start="2026-01-01", period_end=TARGET, unit="CNY",
        source="sina", source_version_order=1, revision_kind="unknown",
        revision_reason="pre-correction value; original announcement not resolved",
    )
    new_input = FinancialVersionInput(
        stock_code=CODE, statement="income_statement", report_date=TARGET,
        field_name="interest_expense", value=NEW_INTEREST,
        announcement_id=CORRECTION_AID, announcement_date="2026-12-04",
        period_start="2026-01-01", period_end=TARGET, unit="CNY",
        source="sina", source_version_order=2, revision_kind="correction",
        revision_reason="2026年第三季度报告（更正后）",
    )
    imported = record_versions(duckdb_store, [old_input, new_input], trading_dates=TRADING_DATES)
    assert imported.inserted == 2 and imported.inserted_events == 1
    old_before = duckdb_store.read_query(
        "SELECT version_key, value, ingested_at, previous_version_key, announcement_date, "
        "available_at FROM financial_statement_version WHERE announcement_id IS NULL"
    )[0]
    return (
        old_before["version_key"], old_before["value"], old_before["ingested_at"],
        old_before["available_at"],
    )


def test_repair_unknown_old_versions_uses_frd_and_restores_as_of_visibility(
    duckdb_store: DuckDBStore,
) -> None:
    _prepare(duckdb_store)
    old_key, old_value, old_ingested, old_avail_before = _seed_unknown_old_pair(duckdb_store)
    _seed_frd(duckdb_store, TARGET, date(2026, 10, 30))
    event_before = duckdb_store.read_query(
        "SELECT * FROM financial_revision_event ORDER BY event_key"
    )
    # 修复前：更正前 12-04 的 as-of 查不到旧值（旧版 available_at 也是 12-07）。
    assert old_avail_before == datetime(2026, 12, 7)
    assert as_of_versions(
        duckdb_store, "2026-12-04", stock_code=CODE,
        statement="income_statement", report_date=TARGET,
    ) == []

    dry = repair_unknown_old_version_visibilities(
        duckdb_store, apply=False, trading_dates=TRADING_DATES,
    )
    assert dry["candidates"] == 1
    assert dry["updatable"] == 1 and dry["applied"] == 0
    assert dry["unrepairable"] == []
    assert duckdb_store.read_query(
        "SELECT announcement_date FROM financial_statement_version WHERE version_key = ?",
        [old_key],
    )[0]["announcement_date"] == date(2026, 12, 4)  # dry-run 不写

    result = repair_unknown_old_version_visibilities(
        duckdb_store, apply=True, trading_dates=TRADING_DATES,
    )
    assert result["applied"] == 1
    old_after = duckdb_store.read_query(
        "SELECT version_key, value, ingested_at, previous_version_key, announcement_date, "
        "available_at, available_precision, announcement_id, revision_kind "
        "FROM financial_statement_version WHERE version_key = ?", [old_key],
    )[0]
    # 只改日期三列；version_key/值/ingested_at/链/announcement_id/kind 原样。
    assert old_after["version_key"] == old_key
    assert old_after["value"] == old_value
    assert old_after["ingested_at"] == old_ingested
    assert old_after["previous_version_key"] is None
    assert old_after["announcement_id"] is None
    assert old_after["revision_kind"] == "unknown"
    assert old_after["announcement_date"] == date(2026, 10, 30)
    assert old_after["available_at"] == datetime(2026, 11, 2)
    assert old_after["available_precision"] == "date_only_conservative"
    # 事件链/新版全部原样。
    assert duckdb_store.read_query(
        "SELECT * FROM financial_revision_event ORDER BY event_key"
    ) == event_before
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS c FROM financial_statement_version"
    )[0]["c"] == 2
    # 修复后：更正前 12-04 的 as-of 能看到旧值；12-07 起看到新值。
    before = as_of_versions(
        duckdb_store, "2026-12-04", stock_code=CODE,
        statement="income_statement", report_date=TARGET,
    )
    assert [(row.field_name, row.value) for row in before] == [
        ("interest_expense", OLD_INTEREST),
    ]
    after = as_of_versions(
        duckdb_store, "2026-12-07", stock_code=CODE,
        statement="income_statement", report_date=TARGET,
    )
    assert [(row.field_name, row.value) for row in after] == [
        ("interest_expense", NEW_INTEREST),
    ]

    # 幂等：第二次运行 applied=0、already_ok=1，不再改行。
    again = repair_unknown_old_version_visibilities(
        duckdb_store, apply=True, trading_dates=TRADING_DATES,
    )
    assert again["candidates"] == 1
    assert again["already_ok"] == 1
    assert again["updatable"] == 0 and again["applied"] == 0


def test_repair_leaves_rows_unrepairable_when_no_frd_or_late_frd(
    duckdb_store: DuckDBStore,
) -> None:
    _prepare(duckdb_store)
    _seed_unknown_old_pair(duckdb_store)
    # 先无 FRD：不可靠修复，不写。
    none = repair_unknown_old_version_visibilities(
        duckdb_store, apply=True, trading_dates=TRADING_DATES,
    )
    assert none["updatable"] == 0 and none["applied"] == 0
    assert len(none["unrepairable"]) == 1
    assert duckdb_store.read_query(
        "SELECT announcement_date FROM financial_statement_version WHERE announcement_id IS NULL"
    )[0]["announcement_date"] == date(2026, 12, 4)
    # 只有晚于更正日的 FRD → 同样不用（不猜更早、不用更正日）。
    _seed_frd(duckdb_store, TARGET, date(2026, 12, 10))
    late = repair_unknown_old_version_visibilities(
        duckdb_store, apply=True, trading_dates=TRADING_DATES,
    )
    assert late["updatable"] == 0 and late["applied"] == 0
    assert len(late["unrepairable"]) == 1
    assert duckdb_store.read_query(
        "SELECT announcement_date FROM financial_statement_version WHERE announcement_id IS NULL"
    )[0]["announcement_date"] == date(2026, 12, 4)
