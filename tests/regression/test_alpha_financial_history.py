"""AlphaPilot financials/cn → 字段级 observation staging 的纯函数与抽样回归测试。

覆盖：
* 27 item 安全映射（exact/conditional/derived/unmapped/forecast；不把 net_income 映射到 net_profit）；
* 版本分组：按 announced / announcement 排序、original/restatement、version_order、重复 observation 幂等；
* 同日多公告 tie-break、announced 早于报告期的 period_end 下限、forecast 处理；
* available_at = 公告日后下一个交易日 00:00（保守 date-only）；
* 与 600518 2018 / 603398 2024 / 002714 2026 真实样本逐值回归；
* compare_latest_to_main 的差异率口径（含 revenue 条件映射、sga 推导）。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from app.core.alpha_financial_history import (
    _KNOWN_SAMPLES,
    ITEM_MAPPING,
    ITEM_MAPPING_ORDER,
    apply_review_rework,
    check_known_samples,
    compare_latest_to_main,
    compute_available_at,
    derive_total_equity,
    latest_versions,
    mapping_table,
    next_trading_day,
    normalize_observations,
    normalize_symbol,
    resolve_field_name,
    summarize_normalized,
)


def _calendar() -> list[date]:
    days = {d.date() for d in pd.bdate_range("2014-01-01", "2026-12-31")}
    days.update({
        date(2019, 4, 30), date(2019, 5, 6), date(2020, 6, 18), date(2020, 6, 19),
        date(2024, 8, 30), date(2024, 9, 2), date(2024, 10, 30), date(2024, 10, 31),
        date(2025, 8, 28), date(2025, 8, 29), date(2025, 10, 30), date(2025, 10, 31),
        date(2026, 10, 30), date(2026, 11, 2), date(2026, 12, 4), date(2026, 12, 7),
    })
    return sorted(days)


def _row(
    symbol: str,
    item: str,
    start: date | None,
    end: date,
    value: float,
    announcement: str,
    announced: date,
) -> dict[str, Any]:
    return {
        "symbol": symbol, "item": item, "start": start, "end": end,
        "value": value, "announcement": announcement, "announced": announced,
    }


def _frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _norm(rows: list[dict[str, Any]], *, financial_codes: set[str] | None = None) -> pd.DataFrame:
    frame, _ = normalize_observations(_frame(rows), trading_dates=_calendar(), financial_codes=financial_codes)
    return frame


# ---------------------------------------------------------------------------
# 映射
# ---------------------------------------------------------------------------


def test_mapping_table_covers_27_items_with_safe_kinds() -> None:
    rows = mapping_table()
    assert len(rows) == 27
    assert [row["item"] for row in rows] == list(ITEM_MAPPING_ORDER)
    assert set(row["mapping_kind"] for row in rows) == {
        "exact", "conditional", "derived", "unmapped", "forecast",
    }

    exact = {row["item"]: row["field_name"] for row in rows if row["mapping_kind"] == "exact"}
    assert exact["net_income"] == "parent_net_profit"  # 不是 net_profit
    assert exact["stockholders_equity"] == "total_equity_parent"  # 不是 total_equity
    assert exact["cash"] == "monetary_funds"  # 不是 cash_ending
    assert exact["operating_income"] == "operating_profit"
    assert exact["pretax_income"] == "total_profit"
    assert exact["recurring_net_income"] == "deducted_net_profit"
    assert exact["operating_cash_flow"] == "cf_from_operating"
    assert exact["interest_expense"] == "interest_expense"
    assert len(exact) == 16

    kinds = {row["item"]: row["mapping_kind"] for row in rows}
    assert kinds["revenue"] == "conditional"
    assert kinds["sga"] == kinds["net_interest_income"] == "derived"
    assert kinds["net_income_low"] == kinds["net_income_high"] == "forecast"
    assert {item for item, kind in kinds.items() if kind == "unmapped"} == {
        "capex", "dividends_interest_paid", "debt", "shareholders",
        "shares_outstanding", "net_fee_income",
    }
    # 非直接映射的 item 不应被硬塞 field_name。
    for row in rows:
        if row["mapping_kind"] not in {"exact", "conditional"}:
            assert row["field_name"] is None
        if row["mapping_kind"] == "conditional":
            assert row["field_name"] is None and row["candidates"] == "revenue|total_operating_revenue"
        if row["mapping_kind"] == "derived":
            assert row["derived_formula"]
    assert "unmapped" not in ITEM_MAPPING["capex"]


def test_symbol_normalization_supports_sz_ss_bj() -> None:
    assert normalize_symbol("002714.SZ") == "002714"
    assert normalize_symbol("600518.SS") == "600518"
    assert normalize_symbol("920001.BJ") == "920001"
    assert normalize_symbol("000001.SH") == "000001"
    with pytest.raises(ValueError):
        normalize_symbol("002714")
    with pytest.raises(ValueError):
        normalize_symbol("AAPL.US")


def test_revenue_conditional_field_name_by_market() -> None:
    assert resolve_field_name("revenue", "600519", {"600519"}) == "revenue"
    assert resolve_field_name("revenue", "000001", set()) == "total_operating_revenue"
    assert resolve_field_name("net_income", "000001", set()) == "parent_net_profit"
    assert resolve_field_name("sga", "000001", set()) is None


# ---------------------------------------------------------------------------
# 交易日历 / available_at
# ---------------------------------------------------------------------------


def test_next_trading_day_is_strictly_after_announcement_date() -> None:
    cal = [date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    assert next_trading_day(date(2026, 12, 4), cal) == date(2026, 12, 7)  # 公告日当天不可见
    assert next_trading_day(date(2026, 12, 5), cal) == date(2026, 12, 7)  # 周末
    assert next_trading_day(date(2026, 12, 3), cal) == date(2026, 12, 4)
    with pytest.raises(ValueError):
        next_trading_day(date(2026, 12, 8), cal)

    series = pd.Series([pd.Timestamp("2026-12-04"), pd.Timestamp("2026-12-05")])
    out = compute_available_at(series, cal)
    assert out.tolist() == [pd.Timestamp("2026-12-07"), pd.Timestamp("2026-12-07")]


def test_available_at_is_conservative_next_trading_day_not_announcement_day() -> None:
    rows = [
        _row("002714.SZ", "interest_expense", date(2026, 1, 1), date(2026, 9, 30),
             1686745877.51, "1225639870", date(2026, 10, 30)),
        _row("002714.SZ", "interest_expense", date(2026, 1, 1), date(2026, 9, 30),
             1547080825.99, "1225706704", date(2026, 12, 4)),
    ]
    norm = _norm(rows)
    assert norm["available_at"].tolist() == [pd.Timestamp("2026-11-02"), pd.Timestamp("2026-12-07")]
    assert set(norm["available_precision"]) == {"date_only_conservative"}
    assert norm["available_at"].iloc[0] > pd.Timestamp("2026-10-30")
    assert norm["available_at"].iloc[1] > pd.Timestamp("2026-12-04")
    assert norm["pit_certified"].tolist() == [False, False]


# ---------------------------------------------------------------------------
# 版本分组 / 幂等 / 同日 tie-break / 异常时间
# ---------------------------------------------------------------------------


def test_version_order_and_revision_kind() -> None:
    rows = [
        _row("000001.SZ", "revenue", date(2024, 1, 1), date(2024, 12, 31), 110.0, "20", date(2024, 3, 20)),
        _row("000001.SZ", "revenue", date(2024, 1, 1), date(2024, 12, 31), 100.0, "10", date(2024, 3, 10)),
        _row("000001.SZ", "revenue", date(2024, 1, 1), date(2024, 12, 31), 110.0, "30", date(2024, 4, 10)),
    ]
    norm = _norm(rows).sort_values("version_order")
    assert norm["version_order"].tolist() == [1, 2, 3]
    assert norm["version_count"].tolist() == [3, 3, 3]
    assert norm["revision_kind"].tolist() == ["first_observed", "later_observed", "later_observed"]
    assert norm["value_changed_from_previous"].tolist() == [False, True, False]
    assert norm["is_same_value_repeat"].tolist() == [False, False, True]
    assert norm["is_latest_version"].tolist() == [False, False, True]
    assert norm["previous_observation_key"].iloc[0] is None or pd.isna(norm["previous_observation_key"].iloc[0])
    assert norm["previous_observation_key"].iloc[1] == norm["observation_key"].iloc[0]
    assert norm["previous_observation_key"].iloc[2] == norm["observation_key"].iloc[1]
    assert norm["version_group_key"].nunique() == 1
    assert norm["observation_key"].nunique() == 3
    assert set(norm["field_name"]) == {"total_operating_revenue"}  # 非金融 revenue 条件映射
    assert set(norm["mapping_kind"]) == {"conditional"}


def test_duplicate_identical_observation_is_deduplicated() -> None:
    row = _row("600518.SS", "revenue", date(2018, 1, 1), date(2018, 12, 31),
               19356233375.88, "1206168292", date(2019, 4, 30))
    norm, stats = normalize_observations(_frame([row, dict(row)]), trading_dates=_calendar())
    assert stats["raw_rows"] == 2
    assert stats["duplicate_observation_rows"] == 1
    assert len(norm) == 1
    assert norm["version_count"].tolist() == [1]
    assert norm["version_order"].tolist() == [1]
    assert norm["revision_kind"].tolist() == ["first_observed"]


def test_same_announced_date_uses_announcement_id_numeric_tiebreak() -> None:
    rows = [
        _row("600518.SS", "revenue", date(2018, 1, 1), date(2018, 12, 31), 170.0, "120", date(2020, 6, 18)),
        _row("600518.SS", "revenue", date(2018, 1, 1), date(2018, 12, 31), 193.0, "99", date(2020, 6, 18)),
    ]
    norm = _norm(rows).sort_values("version_order")
    # 数值序 99 < 120：不能用字符串序（"120" < "99"）。
    assert norm["version_order"].tolist() == [1, 2]
    assert norm["announcement_id"].tolist() == ["99", "120"]
    assert norm["same_announced_multiple_announcements"].tolist() == [True, True]
    assert norm["value_changed_from_previous"].tolist() == [False, True]


def test_premature_periodic_announcement_is_floored_at_period_end() -> None:
    rows = [
        _row("600123.SS", "revenue", date(2016, 1, 1), date(2016, 9, 30), 1.0, "1001", date(2016, 4, 26)),
        _row("600123.SS", "net_income_low", date(2016, 1, 1), date(2016, 9, 30), 2.0, "1002", date(2016, 4, 26)),
    ]
    norm = _norm(rows).set_index("item")
    regular = norm.loc["revenue"]
    assert regular["period_end_floor_applied"] is np.True_ or bool(regular["period_end_floor_applied"]) is True
    assert regular["timing_flag"] == "period_end_floor_applied"
    assert regular["available_at"] == pd.Timestamp("2016-10-03")  # 2016-09-30(五) 后下一交易日
    assert regular["available_at"] > pd.Timestamp("2016-09-30")
    forecast = norm.loc["net_income_low"]
    assert forecast["timing_flag"] == "forecast"
    assert bool(forecast["period_end_floor_applied"]) is False
    assert forecast["available_at"] == pd.Timestamp("2016-04-27")  # 预告按公告日次日可见
    assert forecast["observation_kind"] == "forecast"
    assert forecast["mapping_kind"] == "forecast"
    assert forecast["field_name"] is None
    assert forecast["revision_kind"] == "first_observed"


def test_period_start_is_null_for_balance_sheet_instant_items() -> None:
    rows = [
        _row("000001.SZ", "total_assets", None, date(2024, 12, 31), 10.0, "101", date(2025, 3, 20)),
        _row("000001.SZ", "revenue", date(2024, 1, 1), date(2024, 12, 31), 5.0, "102", date(2025, 3, 20)),
    ]
    norm = _norm(rows).set_index("item")
    assert pd.isna(norm.loc["total_assets", "period_start"])
    assert norm.loc["total_assets", "period_end"] == pd.Timestamp("2024-12-31")
    assert norm.loc["revenue", "period_start"] == pd.Timestamp("2024-01-01")
    assert norm.loc["total_assets", "statement"] == "balance_sheet"
    assert norm.loc["revenue", "statement"] == "income_statement"


# ---------------------------------------------------------------------------
# 真实样本回归
# ---------------------------------------------------------------------------


def _known_sample_rows() -> list[dict[str, Any]]:
    announcement_dates = {
        "600518_2018": ("2019-04-30", "2020-06-18"),
        "603398_2024H1": ("2024-08-30", "2025-08-28"),
        "603398_2024Q3": ("2024-10-30", "2025-10-30"),
        "002714_2026Q3": ("2026-10-30", "2026-12-04"),
    }
    rows: list[dict[str, Any]] = []
    for name, spec in _KNOWN_SAMPLES.items():
        code = spec["stock_code"]
        symbol = f"{code}.SS" if code.startswith("6") else f"{code}.SZ"
        end = date.fromisoformat(spec["period_end"])
        start = date(end.year, 1, 1) if end.month != 12 else date(end.year, 1, 1)
        ann0, ann1 = announcement_dates[name]
        ids = {
            "600518_2018": ("1206168292", "1207936073"),
            "603398_2024H1": ("1221051367", "1224600931"),
            "603398_2024Q3": ("1221556945", "1224763969"),
            "002714_2026Q3": ("1225639870", "1225706704"),
        }[name]
        for (item, order), expected in spec["values"].items():
            is_bs = item == "total_assets"
            ann_id = ids[order]
            if name == "600518_2018" and item == "total_assets" and order == 0:
                ann_id = "1206168279"
            rows.append(_row(symbol, item, None if is_bs else start, end, float(expected),
                             ann_id, date.fromisoformat(ann0 if order == 0 else ann1)))
    return rows


def test_known_real_samples_regression() -> None:
    norm = _norm(_known_sample_rows())
    checks = check_known_samples(norm)
    assert set(checks) == set(_KNOWN_SAMPLES)
    for name, result in checks.items():
        assert result["all_match"] is True, (name, result["checks"])
    assert checks["002714_2026Q3"]["multi_version_items"] == ["interest_expense"]
    assert checks["600518_2018"]["rows_for_period"] == 8
    # 600518 原值 vs 重述值：顺序与 revision_kind 正确。
    sub = norm[(norm["stock_code"] == "600518") & (norm["item"] == "revenue")].sort_values("version_order")
    assert sub["version_order"].tolist() == [1, 2]
    assert sub["value"].tolist() == [19356233375.88, 17065079139.45]
    assert sub["revision_kind"].tolist() == ["first_observed", "later_observed"]
    assert sub["announcement_id"].tolist() == ["1206168292", "1207936073"]
    # 002714：更正前（2026-12-04）只看到旧值，公开后（2026-12-07）才看到新值。
    sub = norm[(norm["stock_code"] == "002714") & (norm["item"] == "interest_expense")].sort_values("version_order")
    assert sub["available_at"].tolist() == [pd.Timestamp("2026-11-02"), pd.Timestamp("2026-12-07")]
    assert sub["value"].tolist() == [1686745877.51, 1547080825.99]
    # 不再默认首行=original；Alpha 也不能证明中间更正公告（correction 永不出现）。
    assert set(norm["revision_kind"]) <= {"first_observed", "later_observed", "ambiguous_same_day"}
    assert "original" not in set(norm["revision_kind"])
    assert "correction" not in set(norm["revision_kind"])


# ---------------------------------------------------------------------------
# summary / 主表对比
# ---------------------------------------------------------------------------


def test_latest_versions_and_summary() -> None:
    rows = [
        _row("000001.SZ", "revenue", date(2024, 1, 1), date(2024, 12, 31), 100.0, "1", date(2025, 3, 10)),
        _row("000001.SZ", "revenue", date(2024, 1, 1), date(2024, 12, 31), 120.0, "2", date(2025, 4, 10)),
        _row("000001.SZ", "net_income", date(2024, 1, 1), date(2024, 12, 31), 10.0, "1", date(2025, 3, 10)),
    ]
    norm = _norm(rows)
    latest = latest_versions(norm)
    assert len(latest) == 2
    rev = latest[latest["item"] == "revenue"].iloc[0]
    assert rev["value"] == 120.0 and rev["version_order"] == 2
    summary = summarize_normalized(norm)
    assert summary["totals"]["unique_rows"] == 3
    assert summary["totals"]["groups"] == 2
    assert summary["versioning"]["first_observed_rows"] == 2
    assert summary["versioning"]["later_observed_rows"] == 1
    assert summary["versioning"]["ambiguous_same_day_rows"] == 0
    assert summary["versioning"]["multi_version_groups"] == 1
    assert summary["versioning"]["groups_all_same_value"] == 0
    assert summary["versioning"]["groups_with_value_change"] == 1
    assert summary["timing"]["available_precision"] == "date_only_conservative"
    assert summary["mapping_kind_counts"]["conditional"] == 2


def test_compare_latest_to_main_reports_mismatch_rates_and_derived() -> None:
    rows = [
        # net_income → parent_net_profit: one match, one mismatch.
        _row("000001.SZ", "net_income", date(2024, 1, 1), date(2024, 12, 31), 10.0, "1", date(2025, 3, 10)),
        _row("000001.SZ", "net_income", date(2023, 1, 1), date(2023, 12, 31), 99.0, "1", date(2024, 3, 10)),
        # revenue conditional: 000001 是金融股 → 用 main.revenue（不是 total_operating_revenue）。
        _row("000001.SZ", "revenue", date(2024, 1, 1), date(2024, 12, 31), 100.0, "1", date(2025, 3, 10)),
        # sga derived = selling + admin (missing→0)
        _row("000001.SZ", "sga", date(2024, 1, 1), date(2024, 12, 31), 7.0, "1", date(2025, 3, 10)),
    ]
    norm = _norm(rows, financial_codes={"000001"})
    main = {
        "income_statement": pd.DataFrame([
            {"stock_code": "000001", "report_date": pd.Timestamp("2024-12-31"),
             "net_profit": 11.0, "parent_net_profit": 10.0, "revenue": 100.0,
             "total_operating_revenue": 80.0, "selling_expenses": 3.0,
             "administrative_expenses": 4.0},
            {"stock_code": "000001", "report_date": pd.Timestamp("2023-12-31"),
             "net_profit": 99.0, "parent_net_profit": 50.0, "revenue": 1.0,
             "total_operating_revenue": 1.0, "selling_expenses": 0.0,
             "administrative_expenses": 0.0},
        ]),
        "balance_sheet": pd.DataFrame(columns=["stock_code", "report_date"]),
        "cash_flow": pd.DataFrame(columns=["stock_code", "report_date"]),
    }
    result = compare_latest_to_main(norm, main)
    ni = result["by_item"]["net_income"]
    assert ni["compared_rows"] == 2
    assert ni["mismatch_count"] == 1 and ni["mismatch_rate"] == 0.5
    rev = result["by_item"]["revenue"]
    assert rev["mapping_kind"] == "conditional"
    assert rev["candidate_stats"]["revenue"]["close_rate"] == 1.0
    assert rev["candidate_stats"]["total_operating_revenue"]["close_rate"] == 0.0
    assert result["derived"]["sga"]["all_rows"]["close_rate"] == 1.0


def test_generated_staging_artifact_when_present() -> None:
    """生成物回归（.planning 不入库；未生成时 skip）：5.28M 全量行、返工 flags 齐全。"""
    staging = Path(".planning/2026-12-17-backtest-completion/alpha-history-staging")
    parquet = staging / "normalized" / "financial_observations.parquet"
    if not parquet.is_file():
        pytest.skip("staging 尚未生成（.planning 不入库）；先跑 scripts/prepare_alpha_history.py")
    meta = pq.ParquetFile(parquet)
    assert meta.metadata.num_rows == 5_279_510
    names = set(meta.schema_arrow.names)
    assert {
        "observation_key", "stock_code", "source_symbol", "statement", "item",
        "field_name", "mapping_kind", "observation_kind", "period_start", "period_end",
        "value", "unit", "announcement_id", "announcement_date", "available_at",
        "available_precision", "version_group_key", "version_order", "version_count",
        "previous_observation_key", "revision_kind", "is_latest_version",
        "timing_flag", "pit_certified", "source", "source_file", "source_sha256",
        "mapped_candidate", "quarantine", "quarantine_reason", "usable_pit_candidate",
        "ambiguous_same_day", "first_disclosure_status", "available_at_basis",
        "frd_announce_date", "review_status", "period_report_flag",
        "period_report_basis", "cninfo_time_verified", "cninfo_title_kind",
        "cninfo_period_type", "cninfo_announcement_at", "cninfo_inferred_report_date",
        "cninfo_report_period_mismatch", "cninfo_revision_flag", "cninfo_report_kind",
        "cninfo_same_day_annual", "cninfo_earlier_annual", "cninfo_revision_only",
        "report_context",
    } <= names
    assert "certified" not in names  # 撤回认证：不得再出现 certified 列
    summary = json.loads((staging / "summary.json").read_text(encoding="utf-8"))
    assert summary["totals"]["raw_rows"] == summary["totals"]["unique_rows"] == 5_279_510
    assert summary["totals"]["groups"] == 4_968_494
    assert summary["versioning"]["correction_rows"] == 0
    assert "original_rows" not in summary["versioning"]
    assert summary["versioning"]["revision_kinds"] == {
        "first_observed": 4_750_897, "later_observed": 362_177,
        "restatement": 162_228, "ambiguous_same_day": 4_208,
    }
    assert all(item["all_match"] for item in summary["known_sample_checks"].values())
    assert summary["timing"]["available_precision"] == "date_only_conservative"
    review = summary["review_rework_task28"]
    audit = review["audit"]
    assert audit["floor_rows"] == 95 and audit["floor_withheld_rows"] == 0
    assert audit["ambiguous_same_day_rows"] == 5_797
    assert audit["quarantine_rows"] > 0 and audit["usable_pit_candidate_rows"] > 3_000_000
    assert audit["usable_pit_candidate_rows"] < audit["mapped_candidate_rows"] < 4_000_000
    assert audit["usable_pit_candidate_rows"] == 3_792_583
    assert audit["quarantine_rows"] == 53_463
    assert audit["announced_before_frd_rows"] == 252_094
    assert audit["announced_before_frd_quarantined_rows"] < 5_000  # 早公告/快报不再直接 quarantine
    assert audit["period_report_flag_counts"] == {
        "quarterly_report": 3_718_987, "annual_report": 1_319_899,
        "forecast": 121_005, "express_report": 119_619,
    }
    assert audit["observation_kind_counts"] == audit["period_report_flag_counts"]
    reclass = audit["report_flag_reclassification"]
    assert reclass["old_scheme_annual_field_groups_lost"] == 781
    assert reclass["old_scheme_annual_lost_stocks"] == 370
    assert reclass["restored_to_annual_field_groups"] == 339
    assert reclass["restored_to_annual_stocks"] == 110
    assert reclass["residual_express_only_field_groups"] == 442
    assert reclass["residual_express_only_stocks"] == 263
    assert reclass["old_official_but_now_nonannual_field_groups"] == 0
    assert reclass["new_annual_field_groups"] == 911_303
    assert audit["express_rows_usable"] > 100_000
    assert audit["annual_rows_frd_missing"] == 47
    for case in ("600751_2019", "000333_2016_2021", "000539_2023_2024", "600871_2017", "601988_2024"):
        assert review["quarantine"]["known_review_cases"][case] > 0, case
    assert review["equity"]["derived_total_equity_vs_main_total_equity"]["close_rate"] > 0.98
    assert review["equity"]["old_parent_alias_as_total_equity"]["close_rate"] < 0.3
    assert review["u_remediation"]["missing_equity_fillable_by_derived_total_equity"] > 0
    assert (staging / "normalized" / "derived_total_equity.parquet").is_file()
    assert (staging / "quarantine_rows.parquet").is_file()
    assert (staging / "quarantine_stock_fields.csv").is_file()
    assert (staging / "u_fixable_items.json").is_file()
    # 反过杀回归：600518 2018 原值/重述两版都保留 usable，不被旧版本相对主表差异误杀。
    import duckdb
    con = duckdb.connect()
    protected = con.execute(
        "SELECT item, version_order, usable_pit_candidate, quarantine, quarantine_group "
        "FROM read_parquet(?) WHERE stock_code='600518' AND period_end=DATE '2018-12-31' "
        "AND item IN ('revenue','operating_income') ORDER BY item, version_order",
        [str(parquet)],
    ).fetchall()
    assert len(protected) == 4
    assert all(bool(row[2]) and not bool(row[3]) and not bool(row[4]) for row in protected), protected
    # 000001 2019 权益快报 vs 年报可按 period_report_flag 区分。
    eq = con.execute(
        "SELECT period_report_flag, usable_pit_candidate FROM read_parquet(?) "
        "WHERE stock_code='000001' AND period_end=DATE '2019-12-31' AND item='stockholders_equity' "
        "ORDER BY version_order",
        [str(parquet)],
    ).fetchall()
    assert eq == [("express_report", True), ("annual_report", True)], eq
    # task-51：CNINFO 证实 301660/301686/301718 的 2026-10 公告实际是 2026Q3 报告
    # （inferred 2026-09-30），Alpha 挂到 2025-12-31 的是季报中的上年期末比较数
    # → 降级 quarterly_report/comparison，不再 annual_report；行仍保留、非 quarantine。
    for code in ("301660", "301686", "301718"):
        rows = con.execute(
            "SELECT period_report_flag, usable_pit_candidate, quarantine, report_context, "
            "first_disclosure_status "
            "FROM read_parquet(?) WHERE stock_code=? AND period_end=DATE '2025-12-31'",
            [str(parquet), code],
        ).fetchall()
        assert len(rows) == 8, (code, rows)
        assert all(
            r[0] == "quarterly_report" and r[3] == "comparison_in_quarterly"
            and r[4] == "quarterly_prior_year_comparison" and not bool(r[2])
            for r in rows
        ), (code, rows)
        assert sum(bool(r[1]) for r in rows) == 7, (code, rows)  # debt 是未映射项，不走 usable
    # 600281 早公告（7 项摘要）是 express_report，随后 22 项年报是 annual_report；均保留可见。
    flags_600281 = con.execute(
        "SELECT DISTINCT period_report_flag, usable_pit_candidate FROM read_parquet(?) "
        "WHERE stock_code='600281' AND period_end=DATE '2025-12-31' AND field_name='deducted_net_profit'",
        [str(parquet)],
    ).fetchall()
    assert ("express_report", True) in flags_600281, flags_600281
    annual_600281 = con.execute(
        "SELECT DISTINCT period_report_flag, usable_pit_candidate FROM read_parquet(?) "
        "WHERE stock_code='600281' AND period_end=DATE '2025-12-31' AND field_name='total_operating_revenue'",
        [str(parquet)],
    ).fetchall()
    assert ("annual_report", True) in annual_600281, annual_600281

    # ---- task-51：CNINFO 语义重算（review-cninfo-pit）---------------------
    cninfo = summary["review_cninfo_task51"]
    ca = cninfo["audit"]
    assert ca["matched_rows"] == 5_038_543
    assert ca["matched_announcement_ids"] == 231_687
    assert ca["unmatched_rows"] == 240_967
    assert ca["announcement_date_mismatch_rows"] == 0
    assert ca["announcement_after_available_rows"] == 0
    assert ca["annual_report_period_mismatch_rows"] == 280_364
    assert ca["observation_kind_counts_after"] == {
        "quarterly_report": 3_838_634, "annual_report": 1_200_252,
        "forecast": 121_005, "express_report": 119_619,
    }
    assert ca["annual_report_total_before"] == 1_319_899
    assert ca["annual_report_total_after"] == 1_200_252
    assert ca["annual_moved_to_quarterly_rows"] == 119_647
    assert ca["original_confirmed_before"] == 4_377_306
    assert ca["original_confirmed_after"] == 4_348_036
    assert ca["original_confirmed_removed"] == 29_270
    pe = ca["period_excluded"]
    assert (pe["annual_rows"], pe["annual_ids"], pe["annual_stocks"]) == (47_158, 3_103, 1_606)
    assert pe["annual_original_confirmed_before"] == 1_401
    assert pe["annual_status_after"] == {"later_revision": 47_158}
    assert pe["annual_revision_kind_after"] == {"restatement": 47_158}
    assert pe["annual_revision_only_rows"] == 36_765
    assert pe["quarterly_rows"] == 54_985
    assert pe["quarterly_original_confirmed_before"] == 6_274
    qpy = ca["quarterly_prior_year"]
    assert qpy["alpha_annual_rows_period_report_only"] == 117_276
    assert qpy["alpha_annual_rows_all_titlekinds"] == 119_647
    assert qpy["original_confirmed_before"] == 66_046
    assert qpy["original_confirmed_before_period_report_only"] == 65_917
    assert qpy["status_after"].get("original_confirmed", 0) == 0
    assert qpy["status_after"]["same_day_quarterly_prior_year"] == 62_072
    assert qpy["status_after"]["later_quarterly_prior_year"] == 5_400
    assert qpy["status_after"]["quarterly_prior_year_comparison"] == 23_485
    assert qpy["status_after"]["later_revision"] == 2_291
    mm = ca["annual_period_mismatch"]
    assert mm["rows"] == 151_272
    assert mm["original_confirmed_before"] == 283
    assert mm["status_after"] == {
        "first_observed_later_comparative": 90_905,
        "not_applicable_later_version": 60_085, "ambiguous_same_day": 282,
    }
    assert mm["revision_kind_after"] == {
        "later_observed": 90_905, "restatement": 60_085, "ambiguous_same_day": 282,
    }
    other = ca["other_annual_fulltext"]
    assert other["rows"] == 1_545
    assert other["status_after"] == {"original_confirmed": 1_526, "ambiguous_same_day": 19}
    assert other["no_year_rows"] == 230
    assert other["no_year_status_after"]["original_confirmed"] == 149
    assert ca["floor"]["rows"] == 95
    assert ca["floor"]["matched_rows"] == 88 and ca["floor"]["unmatched_rows"] == 7
    assert ca["floor"]["quarantined_rows"] == 95
    un = ca["unmatched_periodic"]
    assert (un["annual_rows"], un["annual_ids"], un["quarterly_rows"], un["quarterly_ids"]) == (26, 6, 403, 51)
    assert "original_confirmed" not in un["annual_status_after"]
    assert "original_confirmed" not in un["quarterly_status_after"]
    assert ca["status_violations"] == 0 and ca["revision_violations"] == 0
    assert set(cninfo["allowed_first_disclosure_status"]) >= {
        "original_confirmed", "later_revision", "same_day_quarterly_prior_year",
        "later_quarterly_prior_year", "quarterly_prior_year_comparison",
        "cninfo_unverified", "ambiguous_same_day",
    }
    assert set(cninfo["allowed_revision_kind"]) == {
        "first_observed", "later_observed", "restatement", "ambiguous_same_day",
    }

    # 600518 2018：1206168292 首报仍 original；1207936073（CNINFO=2019年报）为 2018 重述，
    # 不得 original_confirmed；值不变。
    c600518 = con.execute(
        "SELECT announcement_id, value, version_order, observation_kind, first_disclosure_status, "
        "revision_kind, cninfo_time_verified, cninfo_period_type, cninfo_inferred_report_date, "
        "report_context FROM read_parquet(?) WHERE stock_code='600518' AND period_end=DATE '2018-12-31' "
        "AND field_name='operating_profit' ORDER BY version_order",
        [str(parquet)],
    ).fetchall()
    assert c600518[0][0] == "1206168292" and c600518[0][2] == 1
    assert c600518[0][3:7] == ("annual_report", "original_confirmed", "first_observed", True)
    assert c600518[1][0] == "1207936073" and c600518[1][2] == 2
    assert c600518[1][3] == "annual_report" and c600518[1][5] == "restatement"
    assert c600518[1][4] != "original_confirmed" and c600518[1][9] == "annual_period_mismatch"
    assert [r[1] for r in c600518] == [1358770601.52, 686920707.07]
    # 000333：1213264815（CNINFO=2021年报）挂到 2020-12-31 的行被标 annual_period_mismatch；
    # 2021-12-31 的同一 id 是正常年报 original。
    e0 = con.execute(
        "SELECT first_disclosure_status, revision_kind, report_context FROM read_parquet(?) "
        "WHERE stock_code='000333' AND period_end=DATE '2020-12-31' AND announcement_id='1213264815' LIMIT 1",
        [str(parquet)],
    ).fetchone()
    assert e0 == ("not_applicable_later_version", "restatement", "annual_period_mismatch"), e0
    e1 = con.execute(
        "SELECT first_disclosure_status, revision_kind, report_context FROM read_parquet(?) "
        "WHERE stock_code='000333' AND period_end=DATE '2021-12-31' AND announcement_id='1213264815' LIMIT 1",
        [str(parquet)],
    ).fetchone()
    assert e1 == ("original_confirmed", "first_observed", "annual_report"), e1
    # 000001 2019：快报仍 express/未核验；年报（order2）CNINFO 验证为 original_confirmed。
    e000001 = con.execute(
        "SELECT announcement_id, period_report_flag, first_disclosure_status, cninfo_time_verified "
        "FROM read_parquet(?) WHERE stock_code='000001' AND period_end=DATE '2019-12-31' "
        "AND item='stockholders_equity' ORDER BY version_order",
        [str(parquet)],
    ).fetchall()
    assert e000001 == [
        ("1207246377", "express_report", "first_observed_earlier_than_frd", False),
        ("1207305488", "annual_report", "original_confirmed", True),
    ], e000001
    # 603810 2017：1206095486（CNINFO=2018年报）降级；601113 2023 错配不得 original。
    b603810 = con.execute(
        "SELECT first_disclosure_status, revision_kind, report_context FROM read_parquet(?) "
        "WHERE stock_code='603810' AND period_end=DATE '2017-12-31' AND announcement_id='1206095486' LIMIT 1",
        [str(parquet)],
    ).fetchone()
    assert b603810 == ("first_observed_later_comparative", "later_observed", "annual_period_mismatch"), b603810
    b601113 = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE first_disclosure_status='original_confirmed'), "
        "count(*) FILTER (WHERE report_context='annual_period_mismatch') FROM read_parquet(?) "
        "WHERE stock_code='601113' AND period_end=DATE '2023-12-31' AND announcement_id='1219833901'",
        [str(parquet)],
    ).fetchone()
    assert b601113[0] > 0 and b601113[1] == 0 and b601113[2] > 0, b601113
    # unmatched 定期报告不得 original；other 年报全文保留 original；floor 95 仍全 quarantine。
    assert con.execute(
        "SELECT count(*) FROM read_parquet(?) WHERE observation_kind IN ('annual_report','quarterly_report') "
        "AND NOT cninfo_time_verified AND first_disclosure_status='original_confirmed'",
        [str(parquet)],
    ).fetchone()[0] == 0
    assert con.execute(
        "SELECT count(*) FROM read_parquet(?) WHERE observation_kind='annual_report' "
        "AND cninfo_title_kind='other'",
        [str(parquet)],
    ).fetchone()[0] == 1_545
    assert con.execute(
        "SELECT count(*) FILTER (WHERE quarantine), count(*) FILTER (WHERE cninfo_time_verified) "
        "FROM read_parquet(?) WHERE period_end_floor_applied",
        [str(parquet)],
    ).fetchone() == (95, 88)


# ---------------------------------------------------------------------------
# task-28 返工层：撤回认证 / 异常隔离 / floor 时点 / 同日 ambiguous / 权益推导
# ---------------------------------------------------------------------------


def _frd(*rows: tuple[str, str, str]) -> pd.DataFrame:
    return pd.DataFrame(
        [{"stock_code": code, "report_date": pd.Timestamp(end), "announce_date": pd.Timestamp(ann)}
         for code, end, ann in rows]
    )


def _main_long(*rows: tuple[str, str, str, float]) -> pd.DataFrame:
    return pd.DataFrame(
        [{"stock_code": c, "report_date": pd.Timestamp(e), "field_name": f, "main_value": v}
         for c, e, f, v in rows]
    )


def test_review_rework_floor_fix_quarantine_and_flash() -> None:
    rows = [
        # floor 泄漏行（2016Q3 公告日 2016-04-26 早于 period_end）
        _row("600123.SS", "revenue", date(2016, 1, 1), date(2016, 9, 30), 1.0, "1001", date(2016, 4, 26)),
        # 正常两版本：FRD 2019-04-30 == 首版公告日 → original_confirmed
        _row("600518.SS", "revenue", date(2018, 1, 1), date(2018, 12, 31), 19356233375.88, "1206168292", date(2019, 4, 30)),
        _row("600518.SS", "revenue", date(2018, 1, 1), date(2018, 12, 31), 17065079139.45, "1207936073", date(2020, 6, 18)),
        # 600518 2018 原值 operating_income 1.358b vs 最新重述 0.687b（旧版本差异 >15%，但不是异常）
        _row("600518.SS", "operating_income", date(2018, 1, 1), date(2018, 12, 31), 1358770601.52, "1206168292", date(2019, 4, 30)),
        _row("600518.SS", "operating_income", date(2018, 1, 1), date(2018, 12, 31), 686920707.07, "1207936073", date(2020, 6, 18)),
        # 600751 极端值 + 同股同期另一字段（group broadcast）
        _row("600751.SS", "revenue", date(2019, 1, 1), date(2019, 12, 31), 3.27153202336472e20, "1207481836", date(2020, 4, 11)),
        _row("600751.SS", "net_income", date(2019, 1, 1), date(2019, 12, 31), -1000.0, "1207481837", date(2020, 4, 11)),
        # 业绩快报：announced < FRD
        _row("000001.SZ", "stockholders_equity", None, date(2019, 12, 31), 273035000000.0, "1200001", date(2020, 1, 14)),
        _row("000001.SZ", "net_income", None, date(2019, 12, 31), 28195000000.0, "1200001", date(2020, 1, 14)),
        _row("000001.SZ", "revenue", None, date(2019, 12, 31), 137958000000.0, "1200001", date(2020, 1, 14)),
        # 正式年报：announced == FRD
        _row("000001.SZ", "stockholders_equity", None, date(2019, 12, 31), 312983000000.0, "1200002", date(2020, 2, 14)),
    ]
    norm = _norm(rows, financial_codes={"000001"})
    frd = _frd(
        ("600123", "2016-09-30", "2016-10-26"),
        ("600518", "2018-12-31", "2019-04-30"),
        ("600751", "2019-12-31", "2020-04-11"),
        ("000001", "2019-12-31", "2020-02-14"),
    )
    main_long = _main_long(
        ("600518", "2018-12-31", "revenue", 17065079139.45),
        ("600518", "2018-12-31", "operating_profit", 686920707.07),
        ("600751", "2019-12-31", "revenue", 327153202000.0),
        ("000001", "2019-12-31", "total_equity_parent", 312983000000.0),
    )
    revised, audit = apply_review_rework(norm, frd=frd, main_long=main_long, trading_dates=_calendar())
    assert "certified" not in revised.columns

    floor = revised[(revised["stock_code"] == "600123") & (revised["item"] == "revenue")].iloc[0]
    assert bool(floor["quarantine"]) is True
    assert "period_end_floor_future_leak" in floor["quarantine_reason"]
    assert "announced_before_frd_announce_date" not in floor["quarantine_reason"]
    assert bool(floor["announced_before_frd"]) is True
    assert floor["period_report_flag"] == "quarterly_report"
    assert floor["observation_kind"] == "quarterly_report"
    assert floor["available_at_basis"] == "frd_announce_date_override"
    assert floor["available_at"] == pd.Timestamp("2016-10-27")  # FRD 2016-10-26 的下一交易日
    assert floor["available_at"] > pd.Timestamp("2016-10-26")
    assert bool(floor["usable_pit_candidate"]) is False
    assert floor["first_disclosure_status"] == "first_observed_earlier_than_frd"

    normal_rev = revised[(revised["stock_code"] == "600518") & (revised["item"] == "revenue")].sort_values("version_order")
    assert normal_rev["first_disclosure_status"].tolist() == [
        "original_confirmed", "not_applicable_later_version",
    ]
    assert normal_rev["usable_pit_candidate"].tolist() == [True, True]
    assert normal_rev["quarantine"].tolist() == [False, False]
    assert normal_rev["available_at"].iloc[0] > pd.Timestamp("2019-04-30")
    assert normal_rev["available_at"].iloc[1] == pd.Timestamp("2020-06-19")
    # 600518 2018 operating_income 原值 vs 当前主表差 97.8%，但它是旧版本 → 不 quarantine、不传播整期。
    normal_op = revised[(revised["stock_code"] == "600518") & (revised["item"] == "operating_income")].sort_values("version_order")
    assert normal_op["value"].tolist() == [1358770601.52, 686920707.07]
    assert normal_op["usable_pit_candidate"].tolist() == [True, True]
    assert normal_op["quarantine"].tolist() == [False, False]
    assert normal_op["quarantine_group"].tolist() == [False, False]

    extreme = revised[(revised["stock_code"] == "600751")].sort_values("item")
    assert bool(extreme["quarantine"].all()) is True
    assert bool(extreme["usable_pit_candidate"].any()) is False
    assert "abs_value_gt_1e15" in extreme.loc[extreme["item"] == "revenue", "quarantine_reason"].iloc[0]
    assert "group_contains_quarantined_row" in extreme.loc[extreme["item"] == "net_income", "quarantine_reason"].iloc[0]
    assert extreme.loc[extreme["item"] == "revenue", "value"].iloc[0] == 3.27153202336472e20  # 不静默改值
    assert extreme.loc[extreme["item"] == "revenue", "quarantine_group"].iloc[0] is np.False_ or bool(
        extreme.loc[extreme["item"] == "revenue", "quarantine_group"].iloc[0]
    ) is False

    one = revised[revised["stock_code"] == "000001"].sort_values("version_order")
    one_eq = one[one["item"] == "stockholders_equity"].sort_values("version_order")
    flash = one_eq.iloc[0]
    annual = one_eq.iloc[1]
    assert flash["first_disclosure_status"] == "first_observed_earlier_than_frd"
    assert bool(flash["announced_before_frd"]) is True
    assert flash["period_report_flag"] == "express_report"
    assert flash["observation_kind"] == "express_report"
    assert bool(flash["quarantine"]) is False
    assert bool(flash["usable_pit_candidate"]) is True
    assert flash["available_at"] == pd.Timestamp("2020-01-15")
    # 000001 2019 快报 273.035b 与年报 312.983b 可按 period_report_flag 区分；年报指标只取 annual_report。
    assert annual["period_report_flag"] == "annual_report"
    assert annual["observation_kind"] == "annual_report"
    assert annual["first_disclosure_status"] == "not_applicable_later_version"
    assert bool(annual["quarantine"]) is False
    assert bool(annual["usable_pit_candidate"]) is True
    assert audit["floor_rows"] == 1 and audit["floor_frd_override_rows"] == 1
    assert audit["quarantine_rows"] >= 3


def test_review_rework_ambiguous_same_day_is_not_ordered() -> None:
    rows = [
        _row("000005.SZ", "current_assets", None, date(2020, 12, 31), 1368568000.0, "1209866901", date(2021, 4, 30)),
        _row("000005.SZ", "current_assets", None, date(2020, 12, 31), 1366568000.0, "1209866903", date(2021, 4, 30)),
        _row("000005.SZ", "current_assets", None, date(2020, 12, 31), 1366568000.0, "1209866904", date(2022, 4, 30)),
    ]
    norm = _norm(rows)
    assert norm["ambiguous_same_day"].tolist().count(True) == 2
    revised, audit = apply_review_rework(
        norm,
        frd=_frd(("000005", "2020-12-31", "2021-04-30")),
        main_long=_main_long(("000005", "2020-12-31", "total_current_assets", 1366568000.0)),
        trading_dates=_calendar(),
    )
    amb = revised[revised["ambiguous_same_day"]]
    assert len(amb) == 2
    assert set(amb["revision_kind"]) == {"ambiguous_same_day"}
    assert amb["usable_pit_candidate"].tolist() == [False, False]
    assert amb["version_order_authoritative"].tolist() == [False, False]
    assert all(pd.isna(v) for v in amb["previous_observation_key"])
    assert set(amb["first_disclosure_status"]) == {"ambiguous_same_day"}
    # 第三版（不同日）仍可用于 PIT；前一版 ambiguous 不应使其被误标。
    later = revised[~revised["ambiguous_same_day"]].iloc[0]
    assert later["revision_kind"] == "later_observed"
    assert audit["ambiguous_same_day_rows"] == 2


def test_derive_total_equity_uses_assets_minus_liabilities_not_parent() -> None:
    rows = [
        _row("000068.SZ", "total_assets", None, date(2023, 12, 31), 2000.0, "9001", date(2024, 4, 30)),
        _row("000068.SZ", "total_liabilities", None, date(2023, 12, 31), 900.0, "9001", date(2024, 4, 30)),
        _row("000068.SZ", "stockholders_equity", None, date(2023, 12, 31), 700.0, "9001", date(2024, 4, 30)),
    ]
    norm = _norm(rows)
    revised, _ = apply_review_rework(
        norm,
        frd=_frd(("000068", "2023-12-31", "2024-04-30")),
        main_long=_main_long(
            ("000068", "2023-12-31", "total_assets", 2000.0),
            ("000068", "2023-12-31", "total_liabilities", 900.0),
            ("000068", "2023-12-31", "total_equity_parent", 700.0),
        ),
        trading_dates=_calendar(),
    )
    derived = derive_total_equity(revised)
    assert len(derived) == 1
    row = derived.iloc[0]
    assert row["field_name"] == "total_equity"
    assert row["item"] == "total_equity_derived"
    assert row["value"] == 1100.0  # 2000 - 900；不是归母 700
    assert row["derivation"] == "total_assets - total_liabilities"
    assert bool(row["usable_pit_candidate"]) is True
    assert row["mapping_kind"] == "derived_equity_identity"
    assert "certified" not in derived.columns
    # 父公司权益仍单独映射 total_equity_parent，且没有被改名成 total_equity。
    parent = revised[revised["item"] == "stockholders_equity"].iloc[0]
    assert parent["field_name"] == "total_equity_parent"

    # 源资产行被 quarantine（极端值）→ 派生权益也 quarantine，不 usable。
    bad_rows = [
        _row("600751.SS", "total_assets", None, date(2019, 12, 31), 1.2e20, "9101", date(2020, 4, 11)),
        _row("600751.SS", "total_liabilities", None, date(2019, 12, 31), 1.0e11, "9101", date(2020, 4, 11)),
    ]
    bad_revised, _ = apply_review_rework(
        _norm(bad_rows),
        frd=_frd(("600751", "2019-12-31", "2020-04-11")),
        main_long=_main_long(("600751", "2019-12-31", "total_assets", 1.0e11)),
        trading_dates=_calendar(),
    )
    bad_derived = derive_total_equity(bad_revised)
    assert len(bad_derived) == 1
    assert bool(bad_derived.iloc[0]["quarantine"]) is True
    assert bool(bad_derived.iloc[0]["usable_pit_candidate"]) is False
