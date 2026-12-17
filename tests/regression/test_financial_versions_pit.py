"""字段级财报版本仓的 PIT / as-of / 幂等 / 投影测试（真实更正样本 002714.SZ）。

样本来源：docs/reports/213 §2、docs/evidence/evidence-alpha-live-correction-2026-12-17.json
（AlphaPilot 真实原始记录，只读核对）：

* 002714.SZ / 2026-09-30 / interest_expense：
  - 原公告 1225639870（2026-10-30）值 1686745877.51；
  - 更正公告 1225706704（2026-12-04）值 1547080825.99。
* 公告只有日期，没有时分秒 → 可见时间保守取公告日后的下一个交易日 00:00：
  2026-10-30(五) → 2026-11-02(一)；2026-12-04(五) → 2026-12-07(一)。
* 其余 22 项仍属原公告。**证据 JSON 只有 interest_expense 两条原始记录**，没有其余
  22 项的真实数值；本文件用同报告期 22 个真实 income_statement 列名 + 明确标注的
  测试占位值（1000.0 起）验证「不同 item 独立、不受利息费用更正影响」，占位值不冒充
  源数据。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.core.financial_versions import (
    EVENT_TABLE,
    VERSION_TABLE,
    FinancialVersionInput,
    apply_current_projection,
    as_of_versions,
    get_field_history,
    latest_versions,
    list_revision_events,
    next_trading_day,
    normalize_cutoff,
    record_versions,
)
from app.core.storage.duckdb_store import DuckDBStore

STOCK_SYMBOL = "002714.SZ"
STOCK_CODE = "002714"
REPORT_DATE = date(2026, 9, 30)
PERIOD_START = date(2026, 1, 1)
ORIGINAL_ANNOUNCEMENT = "1225639870"
CORRECTION_ANNOUNCEMENT = "1225706704"
ORIGINAL_ANNOUNCED = date(2026, 10, 30)
CORRECTION_ANNOUNCED = date(2026, 12, 4)
ORIGINAL_VALUE = 1686745877.51
CORRECTION_VALUE = 1547080825.99

#: 2026-10-30 / 2026-12-04 都是周五；下一个交易日为下周一。
ORIGINAL_VISIBLE = datetime(2026, 11, 2, 0, 0)
CORRECTION_VISIBLE = datetime(2026, 12, 7, 0, 0)
TRADING_DATES = (
    date(2026, 10, 30),
    date(2026, 11, 2),
    date(2026, 12, 4),
    date(2026, 12, 7),
)

INGESTED_ORIGINAL = datetime(2026, 10, 31, 9, 0, 0)
INGESTED_CORRECTION = datetime(2026, 12, 5, 9, 0, 0)
INGESTED_REPLAY = datetime(2026, 12, 17, 12, 0, 0)

EVIDENCE_REF = (
    "docs/evidence/evidence-alpha-live-correction-2026-12-17.json"
    "#alpha_real_correction_versions"
)

#: 其余 22 项的**真实列名**（与 income_statement DDL 一致）；数值是测试占位值。
OTHER_FIELDS: tuple[str, ...] = (
    "total_operating_revenue",
    "revenue",
    "total_operating_cost",
    "cost_of_revenue",
    "taxes_and_surcharges",
    "selling_expenses",
    "administrative_expenses",
    "rd_expenses",
    "financial_expenses",
    "interest_income",
    "asset_impairment_loss",
    "credit_impairment_loss",
    "exchange_gain",
    "investment_income",
    "operating_profit",
    "non_operating_income",
    "non_operating_expenses",
    "total_profit",
    "income_tax",
    "net_profit",
    "parent_net_profit",
    "minority_shareholder_profit",
)
OTHER_VALUES: dict[str, float] = {
    field: float(1000 + index) for index, field in enumerate(OTHER_FIELDS)
}
assert len(OTHER_FIELDS) == 22  # 与样本说明「其余 22 项」对齐


def _original_input(**overrides: Any) -> FinancialVersionInput:
    payload: dict[str, Any] = {
        "stock_code": STOCK_SYMBOL,
        "statement": "income_statement",
        "report_date": REPORT_DATE,
        "field_name": "interest_expense",
        "value": "1686745877.51",
        "announcement_id": ORIGINAL_ANNOUNCEMENT,
        "announcement_date": ORIGINAL_ANNOUNCED,
        "period_start": PERIOD_START,
        "period_end": REPORT_DATE,
        "unit": "CNY",
        "source": "alphapilot",
        "source_version_order": 1,
        "revision_kind": "original",
        "normalization_rule": "yuan_as_reported",
        "raw_evidence_ref": EVIDENCE_REF,
    }
    payload.update(overrides)
    return FinancialVersionInput(**payload)


def _correction_input(**overrides: Any) -> FinancialVersionInput:
    payload: dict[str, Any] = {
        "value": "1547080825.99",
        "announcement_id": CORRECTION_ANNOUNCEMENT,
        "announcement_date": CORRECTION_ANNOUNCED,
        "source_version_order": 2,
        "revision_kind": "correction",
        "revision_reason": (
            "同报告期 interest_expense 出现第二份公告 1225706704（AlphaPilot 原始记录）"
        ),
    }
    payload.update(overrides)
    return _original_input(**payload)


def _other_inputs() -> list[FinancialVersionInput]:
    """22 个其它科目：同一原公告、原公告日，值与 interest_expense 更正无关。"""
    return [
        FinancialVersionInput(
            stock_code=STOCK_SYMBOL,
            statement="income_statement",
            report_date=REPORT_DATE,
            field_name=field,
            value=value,
            announcement_id=ORIGINAL_ANNOUNCEMENT,
            announcement_date=ORIGINAL_ANNOUNCED,
            period_start=PERIOD_START,
            period_end=REPORT_DATE,
            unit="CNY",
            source="fixture_other_items",
            source_version_order=1,
            revision_kind="original",
            normalization_rule="yuan_as_reported",
        )
        for field, value in OTHER_VALUES.items()
    ]


def _import_original_set(store: DuckDBStore) -> None:
    result = record_versions(
        store,
        [*_other_inputs(), _original_input()],
        trading_dates=TRADING_DATES,
        ingested_at=INGESTED_ORIGINAL,
    )
    assert result.inserted == 23
    assert result.skipped == 0


def _import_correction(store: DuckDBStore) -> None:
    result = record_versions(
        store,
        [_correction_input()],
        trading_dates=TRADING_DATES,
        ingested_at=INGESTED_CORRECTION,
    )
    assert result.inserted == 1
    assert result.inserted_events == 1


def _by_field(records: list[Any]) -> dict[str, Any]:
    return {record.field_name: record for record in records}


def _count(store: DuckDBStore, table: str) -> int:
    return int(store.read_query(f"SELECT count(*) AS n FROM {table}")[0]["n"])


def _seed_income_projection(store: DuckDBStore) -> None:
    """给隔离库的 income_statement 铺一行（原公告值）+ 一行对照股票。"""
    columns = ["stock_code", "report_date", "interest_expense", *OTHER_FIELDS]
    placeholders = ", ".join("?" for _ in columns)
    main_values = [STOCK_CODE, REPORT_DATE, ORIGINAL_VALUE, *OTHER_VALUES.values()]
    control_values = [
        "600519",
        REPORT_DATE,
        777.0,
        *[float(9000 + index) for index in range(len(OTHER_FIELDS))],
    ]
    with store.transaction() as connection:
        connection.execute(
            f"INSERT INTO income_statement ({', '.join(columns)}) VALUES ({placeholders})",
            main_values,
        )
        connection.execute(
            f"INSERT INTO income_statement ({', '.join(columns)}) VALUES ({placeholders})",
            control_values,
        )


# ---------------------------------------------------------------------------
# 日期只有「公告日」→ 保守可见时间
# ---------------------------------------------------------------------------


def test_date_only_visibility_is_next_trading_day_not_announcement_day(
    duckdb_store: DuckDBStore,
) -> None:
    """公告日当天（及之前）不可见；下一个交易日 00:00 起才可见，精度标 date_only_conservative。"""
    _import_original_set(duckdb_store)

    # 2026-10-30（公告日，周五）结束前、周末：都还没有任何可见版本。
    assert as_of_versions(duckdb_store, date(2026, 10, 30)) == []
    assert as_of_versions(duckdb_store, datetime(2026, 11, 1, 23, 59, 59)) == []

    at_monday = as_of_versions(duckdb_store, datetime(2026, 11, 2, 0, 0))
    records = _by_field(at_monday)
    assert len(records) == 23
    original = records["interest_expense"]
    assert original.value == ORIGINAL_VALUE
    assert original.announcement_id == ORIGINAL_ANNOUNCEMENT
    assert original.announcement_date == ORIGINAL_ANNOUNCED
    assert original.available_at == ORIGINAL_VISIBLE
    assert original.available_precision == "date_only_conservative"
    assert original.ingested_at == INGESTED_ORIGINAL
    assert original.ingested_at != original.available_at
    assert original.stock_code == STOCK_CODE  # 源 002714.SZ 归一成 6 位，与三表可 join
    assert original.source_symbol == STOCK_SYMBOL
    assert original.unit == "CNY"
    assert original.period_start == PERIOD_START
    assert original.period_end == REPORT_DATE

    # date cutoff = 当日北京时间结束，因此 11-02 当日收盘可见。
    assert len(as_of_versions(duckdb_store, date(2026, 11, 2))) == 23


def test_date_only_requires_trading_calendar(duckdb_store: DuckDBStore) -> None:
    """只给公告日期却没有交易日历：必须报错，绝不拿公告日/自然日顶替可见时间。"""
    with pytest.raises(ValueError, match="trading_dates"):
        record_versions(duckdb_store, [_original_input()])
    assert _count(duckdb_store, VERSION_TABLE) == 0

    with pytest.raises(ValueError, match="交易日历"):
        record_versions(
            duckdb_store,
            [_original_input()],
            trading_dates=[date(2026, 10, 30)],
        )
    assert _count(duckdb_store, VERSION_TABLE) == 0

    assert next_trading_day(date(2026, 10, 30), TRADING_DATES) == date(2026, 11, 2)
    assert next_trading_day(date(2026, 12, 4), TRADING_DATES) == date(2026, 12, 7)
    with pytest.raises(ValueError):
        next_trading_day(date(2026, 12, 4), [date(2026, 12, 4)])


def test_explicit_datetime_available_at_is_exact_and_timezone_aware(
    duckdb_store: DuckDBStore,
) -> None:
    """精确知道时分秒时按那一刻可见；带时区的输入/ cutoff 先换算北京时间。"""
    explicit_utc = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)  # = 北京 20:00
    record_versions(
        duckdb_store,
        [
            FinancialVersionInput(
                stock_code=STOCK_SYMBOL,
                statement="income_statement",
                report_date=REPORT_DATE,
                field_name="revenue",
                value=42.0,
                announcement_id="EXPLICIT-1",
                announcement_date=CORRECTION_ANNOUNCED,
                available_at=explicit_utc,
                source="fixture_explicit_time",
            )
        ],
        ingested_at=INGESTED_CORRECTION,
    )
    history = get_field_history(
        duckdb_store, STOCK_CODE, "income_statement", REPORT_DATE, "revenue"
    )
    assert len(history) == 1
    assert history[0].available_at == datetime(2026, 12, 4, 20, 0)
    assert history[0].available_precision == "datetime"
    assert history[0].ingested_at == INGESTED_CORRECTION

    assert as_of_versions(
        duckdb_store, datetime(2026, 12, 4, 11, 59, tzinfo=UTC)
    ) == []
    assert len(as_of_versions(
        duckdb_store, datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    )) == 1
    assert len(as_of_versions(duckdb_store, datetime(2026, 12, 4, 19, 59, 59))) == 0
    assert len(as_of_versions(duckdb_store, datetime(2026, 12, 4, 20, 0))) == 1
    assert len(as_of_versions(duckdb_store, date(2026, 12, 4))) == 1
    assert as_of_versions(duckdb_store, date(2026, 12, 3)) == []

    # date cutoff = 当日北京时间 23:59:59.999999。
    assert normalize_cutoff(date(2026, 12, 4)) == datetime(2026, 12, 4, 23, 59, 59, 999999)
    assert normalize_cutoff(explicit_utc) == datetime(2026, 12, 4, 20, 0)
    assert normalize_cutoff(None) is None

    # 只给日期不能冒充精确 available_at（语义不明确 → 拒绝）。
    with pytest.raises(ValueError, match="announcement_date"):
        record_versions(
            duckdb_store,
            [_original_input(available_at=date(2026, 12, 4))],
            trading_dates=TRADING_DATES,
        )
    with pytest.raises(ValueError, match="announcement_date"):
        record_versions(
            duckdb_store,
            [_original_input(available_at="2026-12-04")],
            trading_dates=TRADING_DATES,
        )


# ---------------------------------------------------------------------------
# 真实样本：更正前只能旧值，公开后可取新值，其它 22 项独立
# ---------------------------------------------------------------------------


def test_before_correction_is_visible_only_old_value(duckdb_store: DuckDBStore) -> None:
    """更正公告日（2026-12-04）结束前仍只能看到原公告旧值，不能提前用新值。"""
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    for cutoff in (
        date(2026, 12, 4),
        datetime(2026, 12, 4, 23, 59, 59, 999999),
        datetime(2026, 12, 6, 23, 59, 59),  # 周末，下一个交易日尚未开始
    ):
        records = _by_field(as_of_versions(duckdb_store, cutoff))
        assert len(records) == 23, f"cutoff={cutoff!r} 应返回 23 个字段"
        interest = records["interest_expense"]
        assert interest.value == ORIGINAL_VALUE, f"cutoff={cutoff!r} 提前泄露更正值"
        assert interest.announcement_id == ORIGINAL_ANNOUNCEMENT
        assert interest.available_at == ORIGINAL_VISIBLE


def test_after_correction_is_visible_new_value(duckdb_store: DuckDBStore) -> None:
    """2026-12-07 00:00（下一个交易日）起可见新值；不早一秒。"""
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    records = _by_field(as_of_versions(duckdb_store, date(2026, 12, 7)))
    interest = records["interest_expense"]
    assert interest.value == CORRECTION_VALUE
    assert interest.announcement_id == CORRECTION_ANNOUNCEMENT
    assert interest.announcement_date == CORRECTION_ANNOUNCED
    assert interest.available_at == CORRECTION_VISIBLE
    assert interest.available_precision == "date_only_conservative"
    assert interest.revision_kind == "correction"
    assert interest.ingested_at == INGESTED_CORRECTION

    at_midnight = _by_field(
        as_of_versions(duckdb_store, datetime(2026, 12, 7, 0, 0, 0))
    )
    assert at_midnight["interest_expense"].value == CORRECTION_VALUE

    # cutoff 恰好早 1 微秒仍是旧值。
    just_before = _by_field(
        as_of_versions(duckdb_store, datetime(2026, 12, 6, 23, 59, 59, 999999))
    )
    assert just_before["interest_expense"].value == ORIGINAL_VALUE


def test_correction_only_changes_interest_expense_other_22_items_stay_original(
    duckdb_store: DuckDBStore,
) -> None:
    """更正只影响 interest_expense：其它 22 项值/公告编号/可见时间都仍属原公告。"""
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    records = _by_field(as_of_versions(duckdb_store, date(2026, 12, 7)))
    assert len(records) == 23
    assert records["interest_expense"].value == CORRECTION_VALUE
    assert records["interest_expense"].announcement_id == CORRECTION_ANNOUNCEMENT

    for field in OTHER_FIELDS:
        record = records[field]
        assert record.value == OTHER_VALUES[field], f"{field} 的值被利息更正污染"
        assert record.announcement_id == ORIGINAL_ANNOUNCEMENT, f"{field} 被挂到更正公告"
        assert record.announcement_date == ORIGINAL_ANNOUNCED
        assert record.available_at == ORIGINAL_VISIBLE

    # 更正前的同一个 cutoff：全部 23 项都是原公告（包括 interest_expense）。
    before = _by_field(as_of_versions(duckdb_store, date(2026, 12, 4)))
    assert all(r.announcement_id == ORIGINAL_ANNOUNCEMENT for r in before.values())
    assert before["interest_expense"].value == ORIGINAL_VALUE


def test_latest_view_takes_correction_without_cutoff(duckdb_store: DuckDBStore) -> None:
    """当前视图（不限制 cutoff）按字段取最新：interest_expense 新值，其余 22 项旧值。"""
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    latest = _by_field(latest_versions(duckdb_store))
    assert len(latest) == 23
    assert latest["interest_expense"].value == CORRECTION_VALUE
    assert latest["interest_expense"].announcement_id == CORRECTION_ANNOUNCEMENT
    for field in OTHER_FIELDS:
        assert latest[field].value == OTHER_VALUES[field]
        assert latest[field].announcement_id == ORIGINAL_ANNOUNCEMENT
    # as_of_versions(None) 与 latest_versions 同义。
    assert as_of_versions(duckdb_store, None) == list(latest.values())


def test_as_of_filters_are_scoped(duckdb_store: DuckDBStore) -> None:
    """fields / statement / stock_code / report_date 过滤不会串字段或串股票。"""
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    only_interest = as_of_versions(
        duckdb_store, date(2026, 12, 7), fields=["interest_expense"]
    )
    assert [record.field_name for record in only_interest] == ["interest_expense"]
    assert only_interest[0].value == CORRECTION_VALUE

    assert as_of_versions(duckdb_store, date(2026, 12, 7), fields=[]) == []
    assert as_of_versions(
        duckdb_store, date(2026, 12, 7), statement="balance_sheet"
    ) == []
    assert as_of_versions(
        duckdb_store, date(2026, 12, 7), stock_code="600519"
    ) == []
    assert as_of_versions(
        duckdb_store, date(2026, 12, 7), report_date=date(2026, 9, 29)
    ) == []


# ---------------------------------------------------------------------------
# 幂等 / 重复导入 / 版本链 / 事件
# ---------------------------------------------------------------------------


def test_duplicate_import_is_idempotent_no_duplicate_business_version(
    duckdb_store: DuckDBStore,
) -> None:
    """同公告同值重复导入（跨批次、同批重复、换 source）不新增业务版本/事件。"""
    _import_original_set(duckdb_store)
    assert _count(duckdb_store, VERSION_TABLE) == 23
    assert _count(duckdb_store, EVENT_TABLE) == 0

    # 同一批里把更正版本重复两次：只落一条业务版本 + 一条事件。
    result = record_versions(
        duckdb_store,
        [_correction_input(), _correction_input()],
        trading_dates=TRADING_DATES,
        ingested_at=INGESTED_CORRECTION,
    )
    assert result.inserted == 1
    assert result.skipped == 1
    assert result.inserted_events == 1
    assert _count(duckdb_store, VERSION_TABLE) == 24
    assert _count(duckdb_store, EVENT_TABLE) == 1

    # 整批重放（且更正换 source / 证据说明 / source_version_order）：全部幂等。
    replay_correction = _correction_input(
        source="alphapilot_replayed",
        raw_evidence_ref="docs/evidence/replayed.json",
        source_version_order=99,
    )
    replay = record_versions(
        duckdb_store,
        [*_other_inputs(), _original_input(), replay_correction],
        trading_dates=TRADING_DATES,
        ingested_at=INGESTED_REPLAY,
    )
    assert replay.inserted == 0
    assert replay.skipped == 24
    assert replay.inserted_events == 0
    assert _count(duckdb_store, VERSION_TABLE) == 24
    assert _count(duckdb_store, EVENT_TABLE) == 1

    # 再单独重放原公告：不重复，且首次 ingested_at 不被改写。
    again = record_versions(
        duckdb_store,
        [_original_input()],
        trading_dates=TRADING_DATES,
        ingested_at=INGESTED_REPLAY,
    )
    assert again.inserted == 0
    assert again.skipped == 1
    original_history = get_field_history(
        duckdb_store, STOCK_CODE, "income_statement", REPORT_DATE, "interest_expense"
    )
    assert len(original_history) == 2
    assert original_history[0].ingested_at == INGESTED_ORIGINAL
    assert original_history[1].ingested_at == INGESTED_CORRECTION
    for field in OTHER_FIELDS:
        history = get_field_history(
            duckdb_store, STOCK_CODE, "income_statement", REPORT_DATE, field
        )
        assert len(history) == 1, f"{field} 重复导入了"


def test_history_and_revision_event_link_old_and_new_versions(
    duckdb_store: DuckDBStore,
) -> None:
    """版本链 previous_version_key 与更正事件都指向真实旧/新版本，且事件内容可审计。"""
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    history = get_field_history(
        duckdb_store, STOCK_CODE, "income_statement", REPORT_DATE, "interest_expense"
    )
    assert [record.value for record in history] == [ORIGINAL_VALUE, CORRECTION_VALUE]
    old, new = history
    assert old.previous_version_key is None
    assert new.previous_version_key == old.version_key
    assert old.version_key != new.version_key
    assert old.announcement_id == ORIGINAL_ANNOUNCEMENT
    assert new.announcement_id == CORRECTION_ANNOUNCEMENT

    events = list_revision_events(duckdb_store)
    assert len(events) == 1
    event = events[0]
    assert event.stock_code == STOCK_CODE
    assert event.statement == "income_statement"
    assert event.report_date == REPORT_DATE
    assert event.field_name == "interest_expense"
    assert event.announcement_id == CORRECTION_ANNOUNCEMENT
    assert event.announcement_date == CORRECTION_ANNOUNCED
    assert event.available_at == CORRECTION_VISIBLE
    assert event.previous_version_key == old.version_key
    assert event.new_version_key == new.version_key
    assert event.revision_kind == "correction"
    assert event.reason == _correction_input().revision_reason
    assert event.evidence_ref == EVIDENCE_REF
    assert event.recorded_at == INGESTED_CORRECTION

    assert list_revision_events(
        duckdb_store, field_name="interest_expense"
    ) == events
    assert list_revision_events(duckdb_store, field_name="revenue") == []


def test_same_announcement_different_value_is_not_silently_deduped(
    duckdb_store: DuckDBStore,
) -> None:
    """同公告同字段不同值 = 另一个内容指纹（保留为独立版本，不静默当重复丢弃）。

    同公告同值走上面的幂等路径；这里钉住幂等键包含 value，不会把上游冲突吞掉。
    """
    _import_original_set(duckdb_store)
    changed = record_versions(
        duckdb_store,
        [
            _original_input(
                value=1686745877.50,
                source_version_order=2,
                source="upstream_conflict_probe",
            )
        ],
        trading_dates=TRADING_DATES,
        ingested_at=INGESTED_CORRECTION,
    )
    assert changed.inserted == 1
    assert changed.skipped == 0
    assert changed.inserted_events == 0  # revision_kind=original → 不算公告更正事件

    history = get_field_history(
        duckdb_store, STOCK_CODE, "income_statement", REPORT_DATE, "interest_expense"
    )
    assert len(history) == 2
    assert history[0].value == ORIGINAL_VALUE
    assert history[1].value == 1686745877.50
    # 同一公告号、同一天：靠 source_version_order 2 > 1 取后者为最新。
    assert history[1].announcement_id == ORIGINAL_ANNOUNCEMENT
    latest = _by_field(latest_versions(duckdb_store))
    assert latest["interest_expense"].value == 1686745877.50
    assert _count(duckdb_store, EVENT_TABLE) == 0


def test_pit_certified_filter_is_opt_in(duckdb_store: DuckDBStore) -> None:
    """默认查询不要求认证；certified_only=True 只返回显式认证过的版本。"""
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    assert as_of_versions(
        duckdb_store, date(2026, 12, 7), certified_only=True
    ) == []
    assert len(latest_versions(duckdb_store, certified_only=True)) == 0

    record_versions(
        duckdb_store,
        [
            FinancialVersionInput(
                stock_code=STOCK_CODE,
                statement="income_statement",
                report_date=REPORT_DATE,
                field_name="revenue",
                value=999.0,
                announcement_id="CERT-1",
                announcement_date=date(2026, 11, 4),
                available_at=datetime(2026, 11, 5, 12, 0),
                source="fixture_certified",
                pit_certified=True,
                source_version_order=5,
            )
        ],
        ingested_at=INGESTED_REPLAY,
    )
    certified = as_of_versions(
        duckdb_store, date(2026, 12, 7), certified_only=True
    )
    assert [record.field_name for record in certified] == ["revenue"]
    assert certified[0].value == 999.0
    assert certified[0].pit_certified is True
    # 默认查询里，revenue 的当前最新是认证版本（available_at 11-05 晚于 11-02）。
    default = _by_field(as_of_versions(duckdb_store, date(2026, 12, 7)))
    assert default["revenue"].value == 999.0


# ---------------------------------------------------------------------------
# 既有三表作为最新值投影：默认不碰；显式投影只改目标字段
# ---------------------------------------------------------------------------


def test_record_versions_never_touches_existing_projection_tables(
    duckdb_store: DuckDBStore,
) -> None:
    """版本导入是 append-only：不修改既有三表任何值（投影由显式调用负责）。"""
    _seed_income_projection(duckdb_store)
    before = duckdb_store.read_query(
        "SELECT stock_code, report_date, interest_expense, revenue "
        "FROM income_statement ORDER BY stock_code"
    )

    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    after = duckdb_store.read_query(
        "SELECT stock_code, report_date, interest_expense, revenue "
        "FROM income_statement ORDER BY stock_code"
    )
    assert after == before
    assert after[0]["stock_code"] == STOCK_CODE
    assert after[0]["interest_expense"] == ORIGINAL_VALUE


def test_apply_current_projection_updates_only_corrected_field(
    duckdb_store: DuckDBStore,
) -> None:
    """显式投影：只把 interest_expense 更新为新值，其它 22 列/对照行/旧 PIT 版本不变。"""
    _seed_income_projection(duckdb_store)
    _import_original_set(duckdb_store)
    _import_correction(duckdb_store)

    result = apply_current_projection(
        duckdb_store,
        stock_code=STOCK_SYMBOL,
        statement="income_statement",
        report_date=REPORT_DATE,
    )
    assert result.stock_code == STOCK_CODE
    assert result.statement == "income_statement"
    assert result.report_date == REPORT_DATE
    assert result.updated_fields == ("interest_expense",)
    assert result.values["interest_expense"] == CORRECTION_VALUE
    assert result.values["revenue"] == OTHER_VALUES["revenue"]
    assert len(result.values) == 23

    rows = duckdb_store.read_query(
        f"SELECT * FROM income_statement WHERE stock_code = '{STOCK_CODE}'"
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["interest_expense"] == CORRECTION_VALUE
    for field in OTHER_FIELDS:
        assert row[field] == OTHER_VALUES[field], f"投影误改了 {field}"

    control = duckdb_store.read_query(
        "SELECT interest_expense, revenue FROM income_statement WHERE stock_code = '600519'"
    )
    assert control == [
        {"interest_expense": 777.0, "revenue": float(9000 + OTHER_FIELDS.index("revenue"))}
    ]

    # 再调用一次：没有字段需要改 → 幂等空操作。
    again = apply_current_projection(
        duckdb_store,
        stock_code=STOCK_CODE,
        statement="income_statement",
        report_date=REPORT_DATE,
    )
    assert again.updated_fields == ()
    assert again.values == result.values

    # 投影只改当前投影，不改 PIT 历史：12-04 仍应读到原公告旧值。
    before_publication = _by_field(as_of_versions(duckdb_store, date(2026, 12, 4)))
    assert before_publication["interest_expense"].value == ORIGINAL_VALUE
    after_publication = _by_field(as_of_versions(duckdb_store, date(2026, 12, 7)))
    assert after_publication["interest_expense"].value == CORRECTION_VALUE


def test_apply_current_projection_refuses_unknown_or_non_numeric_columns(
    duckdb_store: DuckDBStore,
) -> None:
    """投影只允许写三表真实数值列：未知列 / JSON 列 / 非 consolidated 一律拒绝。"""
    _seed_income_projection(duckdb_store)
    record_versions(
        duckdb_store,
        [
            FinancialVersionInput(
                stock_code=STOCK_CODE,
                statement="income_statement",
                report_date=REPORT_DATE,
                field_name="totally_fake_field",
                value=1.0,
                announcement_id="BAD-1",
                announcement_date=ORIGINAL_ANNOUNCED,
                available_at=ORIGINAL_VISIBLE,
                source="fixture_bad_column",
            ),
            FinancialVersionInput(
                stock_code=STOCK_CODE,
                statement="income_statement",
                report_date=REPORT_DATE,
                field_name="raw_data",
                value=1.0,
                announcement_id="BAD-2",
                announcement_date=ORIGINAL_ANNOUNCED,
                available_at=ORIGINAL_VISIBLE,
                source="fixture_bad_column",
            ),
        ],
    )

    with pytest.raises(ValueError, match="没有这些列"):
        apply_current_projection(
            duckdb_store,
            stock_code=STOCK_CODE,
            statement="income_statement",
            report_date=REPORT_DATE,
            field_names=["totally_fake_field"],
        )
    with pytest.raises(ValueError, match="不是数值列"):
        apply_current_projection(
            duckdb_store,
            stock_code=STOCK_CODE,
            statement="income_statement",
            report_date=REPORT_DATE,
            field_names=["raw_data"],
        )
    with pytest.raises(ValueError, match="consolidated"):
        apply_current_projection(
            duckdb_store,
            stock_code=STOCK_CODE,
            statement="income_statement",
            report_date=REPORT_DATE,
            statement_scope="parent",
        )
    # 拒绝之后三表一行未改。
    assert duckdb_store.read_query(
        "SELECT interest_expense FROM income_statement WHERE stock_code = '002714'"
    )[0]["interest_expense"] == ORIGINAL_VALUE
