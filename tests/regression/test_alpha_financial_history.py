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
    check_known_samples,
    compare_latest_to_main,
    compute_available_at,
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
    assert norm["revision_kind"].tolist() == ["original", "restatement", "restatement"]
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
    assert norm["revision_kind"].tolist() == ["original"]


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
    assert forecast["revision_kind"] == "original"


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
    assert sub["revision_kind"].tolist() == ["original", "restatement"]
    assert sub["announcement_id"].tolist() == ["1206168292", "1207936073"]
    # 002714：更正前（2026-12-04）只看到旧值，公开后（2026-12-07）才看到新值。
    sub = norm[(norm["stock_code"] == "002714") & (norm["item"] == "interest_expense")].sort_values("version_order")
    assert sub["available_at"].tolist() == [pd.Timestamp("2026-11-02"), pd.Timestamp("2026-12-07")]
    assert sub["value"].tolist() == [1686745877.51, 1547080825.99]
    # Alpha 不能证明中间更正公告：revision_kind 永不出现 correction。
    assert set(norm["revision_kind"]) <= {"original", "restatement"}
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
    assert summary["versioning"]["original_rows"] == 2
    assert summary["versioning"]["restatement_rows"] == 1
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
    """生成物回归（.planning 不入库；未生成时 skip）：5.28M 全量行、32 列、全量可回溯。"""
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
    } <= names
    summary = json.loads((staging / "summary.json").read_text(encoding="utf-8"))
    assert summary["totals"]["raw_rows"] == summary["totals"]["unique_rows"] == 5_279_510
    assert summary["totals"]["groups"] == 4_968_494
    assert summary["versioning"]["correction_rows"] == 0
    assert all(item["all_match"] for item in summary["known_sample_checks"].values())
    assert summary["timing"]["available_precision"] == "date_only_conservative"
