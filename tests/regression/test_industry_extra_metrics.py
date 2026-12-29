"""行业面板扩展 9 指标回归（2026-12-29 panel-extra：16→25 指标，仅 A/L；P 保持 16）。

覆盖（合成内存数据，不写文件/不写正式库；真实库小样本为可选只读）：
- A/L 各 25 指标、旧 16 指标键/值不变（build_stock_metrics lookback 5 vs 10 同年指标一致）；
- 5/10 年个股收益中位数/正收益占比：interval_total_return 同源（decline/bridge），起点未上市/
  尾部缺价不入样，幸存者偏差 details；10y 窗口不足→null+history_before_loaded_window；
- PE/PB 10 年日频分位：日频中位序列（单调涨价→当前为最大值→分位 100），当前值用 as_of 当日
  日频中位（非旧 pe_median），details 起止日/日数/每日成员覆盖；空样本→insufficient_daily_history；
- 10 年龙头稳定性 vs 5 年（同一 helper 参数化）：预期 1.0 vs 2/3；10 年利润波动 9 个增长率（同 helper）；
- TTM：Q1(as_of年)+FY(目标年)−Q1(目标年) 与 Q1(目标年)+FY(目标年−1)−Q1(目标年−1)；缺季报/
  年报→n_missing_quarter 不入样、TTM_prev<=0 不入样；版本守卫复用 annual_l_latest_allowed；
- 无有效样本的零样本负例：各指标 null+reason 不填 0；
- CLI 25 指标 artifact：validate/--list-metrics/--year/--metric/--top/--industry/CSV；旧 16 指标
  artifact（自带 catalog/旧 not_covered）仍可校验/查询/写 CSV；metric_count 与 catalog 不一致拒绝；
- 真实库 32 只样本（可选只读）：至少若干行业新指标非空 + date_from 太晚→history_before_loaded_window。
"""
from __future__ import annotations

import copy
import csv
import datetime as dt
import json
import statistics
from pathlib import Path
from typing import Any

import pytest

from app.core.backtest import (
    BenchmarkPoint,
    FinancialObservation,
    IndustryObservation,
    SecurityInfo,
    ShareObservation,
    SyntheticBacktestData,
    business_days,
    compute_industry_panel,
)
from app.core.backtest.fundamentals import build_stock_metrics
from app.core.backtest.synthetic import make_bar
from scripts import industry_screen as isc

ROOT = Path(__file__).resolve().parents[2]
TAXONOMY = "capco_association"
CODES = ("S1", "S2", "S3", "S4", "S5", "S6")
CAL = business_days(dt.date(2015, 5, 6), dt.date(2025, 5, 6))
AS_OF = "2025-05-06"
PRICE_START = dt.date(2015, 5, 6)
S4_LISTING = dt.date(2021, 1, 4)
S6_LAST_BAR = dt.date(2025, 4, 30)
BASE_REVENUE = {
    "S1": 100.0, "S2": 150.0, "S3": 250.0, "S4": 20.0, "S5": 30.0, "S6": 10.0,
}
MID_REVENUE = {
    "S1": 300.0, "S2": 50.0, "S3": 200.0, "S4": 100.0, "S5": 40.0, "S6": 30.0,
}
TOP_REVENUE = {
    "S1": 300.0, "S2": 200.0, "S3": 100.0, "S4": 50.0, "S5": 40.0, "S6": 30.0,
}


def _stock_net_profit(year: int) -> float:
    """年度 net_profit（用于 10 年利润波动；2015 起交替 +20%/−10%）。"""
    value = 100.0
    if year <= 2014:
        return 1000.0 + year
    for y in range(2015, year + 1):
        value *= 1.2 if (y - 2015) % 2 == 0 else 0.9
    return value


def _revenue(code: str, year: int) -> float:
    if year <= 2014:
        return BASE_REVENUE[code]
    if year <= 2019:
        return MID_REVENUE[code]
    return TOP_REVENUE[code]


def _annual_values(code: str, year: int) -> dict[str, float]:
    parent_np = -500.0 if (code == "S5" and year == 2023) else 100.0
    return {
        "revenue": _revenue(code, year),
        "operating_profit": 50.0,
        "total_profit": 60.0,
        "income_tax": 15.0,
        "net_profit": _stock_net_profit(year),
        "parent_net_profit": parent_np,
        "total_equity": 80.0,
        "total_equity_parent": 80.0,
        "total_assets": 200.0,
        "total_liabilities": 120.0,
    }


_ANNUAL_STMT = {
    "revenue": "income_statement", "operating_profit": "income_statement",
    "total_profit": "income_statement", "income_tax": "income_statement",
    "net_profit": "income_statement", "parent_net_profit": "income_statement",
    "total_equity": "balance_sheet", "total_equity_parent": "balance_sheet",
    "total_assets": "balance_sheet", "total_liabilities": "balance_sheet",
}


def _annual_obs(code: str, year: int) -> list[FinancialObservation]:
    out: list[FinancialObservation] = []
    for field, value in _annual_values(code, year).items():
        out.append(FinancialObservation(
            stock_code=code, statement=_ANNUAL_STMT[field],
            report_date=dt.date(year, 12, 31), field_name=field, value=float(value),
            available_at=dt.datetime(year + 1, 4, 20, 8, 0),
            version_key=f"{code}-{year}-{field}-orig", certified=False,
            announcement_id=f"{code}-{year}", source="synthetic",
            observation_kind="annual_report",
            period_start=dt.date(year, 1, 1), period_end=dt.date(year, 12, 31),
            first_disclosure_status="original_confirmed", revision_kind="original",
        ))
    return out


def _q1_value(code: str, year: int) -> float | None:
    if code == "S4" and year == 2025:
        return None
    return {2023: 10.0, 2024: 12.0, 2025: 15.0}[year]


def _quarter_obs(code: str, year: int) -> list[FinancialObservation]:
    value = _q1_value(code, year)
    if value is None:
        return []
    return [FinancialObservation(
        stock_code=code, statement="income_statement",
        report_date=dt.date(year, 3, 31), field_name="parent_net_profit", value=value,
        available_at=dt.datetime(year, 4, 25, 8, 0),
        version_key=f"{code}-{year}Q1-parent_net_profit-orig", certified=False,
        announcement_id=f"{code}-{year}Q1", source="synthetic",
        observation_kind="quarterly_report",
        period_start=dt.date(year, 1, 1), period_end=dt.date(year, 3, 31),
        first_disclosure_status="original_confirmed", revision_kind="original",
    )]


def _industry_obs(code: str, *, certified: bool) -> IndustryObservation:
    if certified:
        return IndustryObservation(
            stock_code=code, taxonomy=TAXONOMY, taxonomy_version="v1",
            level1_code="C1", level1_name="C1", level2_code="C1", level2_name="C1",
            report_date=dt.date(2024, 12, 31), available_at=dt.datetime(2025, 4, 30, 8, 0),
            certified=True, source="synthetic", availability_basis="actual_announcement_verified",
            statutory_deadline=dt.date(2025, 4, 30),
            actual_announcement_at=dt.datetime(2025, 4, 25, 8, 0),
            announcement_evidence_ref="synthetic:ev", evidence_id=f"synthetic:ind:{code}",
        )
    return IndustryObservation(
        stock_code=code, taxonomy=TAXONOMY, taxonomy_version="v1",
        level1_code="C1", level1_name="C1", level2_code="C1", level2_name="C1",
        report_date=dt.date(2024, 12, 31), available_at=dt.datetime(2025, 4, 30, 8, 0),
        certified=False, source="synthetic", availability_basis="statutory_deadline_only",
        statutory_deadline=dt.date(2025, 4, 30), evidence_id=f"synthetic:ind:{code}",
    )


def _close_at(idx: int) -> float:
    return 10.0 * (1.0 + 0.0005 * idx)


def _open_at(idx: int) -> float:
    return _close_at(idx - 1) if idx > 0 else 10.0


def _bars_for(code: str, start: dt.date, end: dt.date, cal: list[dt.date]) -> list[Any]:
    rows: list[Any] = []
    prev = 10.0
    for idx, day in enumerate(cal):
        if day < start or day > end:
            continue
        close = _close_at(idx)
        op = _open_at(idx)
        rows.append(make_bar(
            code, day, open=op, high=max(op, close) * 1.001, low=min(op, close) * 0.999,
            close=close, pre_close=prev, volume=10_000_000.0,
        ))
        prev = close
    return rows


def make_extra_fixture(
    *,
    price_start: dt.date = PRICE_START,
    with_financial: bool = True,
    certified_labels: bool = False,
) -> SyntheticBacktestData:
    """6 只股票同属 C1；10y 窗口 2015-05-06..2025-05-06 完整（可改 price_start 做窗口不足负例）。"""
    securities = [
        SecurityInfo(
            stock_code=code, exchange="SSE", board="main",
            listing_date=S4_LISTING if code == "S4" else dt.date(2015, 1, 5),
        )
        for code in CODES
    ]
    industry = [_industry_obs(code, certified=certified_labels) for code in CODES]
    shares = [
        ShareObservation(
            stock_code=code, effective_date=dt.date(2015, 1, 2), total_shares=100.0,
            available_at=dt.datetime(2015, 1, 2, 8, 0),
        )
        for code in CODES
    ]
    prices: dict[str, list[Any]] = {}
    for code in CODES:
        start = max(price_start, S4_LISTING) if code == "S4" else price_start
        end = S6_LAST_BAR if code == "S6" else CAL[-1]
        prices[code] = _bars_for(code, start, end, CAL)
    financial: list[FinancialObservation] = []
    if with_financial:
        for code in CODES:
            for year in range(2008, 2025):
                financial.extend(_annual_obs(code, year))
            for year in (2023, 2024, 2025):
                financial.extend(_quarter_obs(code, year))
    bench = [
        BenchmarkPoint(
            "BM", day, close=1000.0 * (1.0 + 0.0002 * idx),
            open=1000.0 * (1.0 + 0.0002 * max(idx - 1, 0)), is_total_return=True,
        )
        for idx, day in enumerate(CAL)
    ]
    return SyntheticBacktestData(
        calendar=CAL, securities=securities, prices=prices, financial=financial,
        industry=industry, shares=shares, benchmarks={"BM": bench}, terminals={},
    )


def _panel(data: SyntheticBacktestData, mode: str = "A") -> dict[str, Any]:
    return compute_industry_panel(
        data, AS_OF, mode=mode, taxonomy=TAXONOMY, level="L1",
    )


# ── 主 fixture：9 个新指标非空 + 预期值 ─────────────────────────────────────


def test_extra_metrics_non_null_values_a_and_l() -> None:
    data = make_extra_fixture()
    last_idx = len(CAL) - 1
    idx5 = CAL.index(dt.date(2020, 5, 6))
    expected_ret5 = _close_at(last_idx) / _open_at(idx5) - 1.0
    expected_ret10 = _close_at(last_idx) / _open_at(0) - 1.0
    expected_ttm = 103.0 / 102.0 - 1.0
    rates10 = [
        _stock_net_profit(y) / _stock_net_profit(y - 1) - 1.0 for y in range(2016, 2025)
    ]
    rates5 = [
        _stock_net_profit(y) / _stock_net_profit(y - 1) - 1.0 for y in range(2021, 2025)
    ]
    for mode in ("A", "L"):
        payload = _panel(data, mode)
        assert payload["mode"] == mode and payload["backtest_eligible"] is False
        assert payload["cutoff"] == ("2025-05-06T15:00:00" if mode == "A" else None)
        assert len(payload["rows"]) == 1
        row = payload["rows"][0]
        assert row["industry_code"] == "C1" and row["n_stocks"] == 6
        assert tuple(row["metrics"]) == isc.METRIC_NAMES
        assert len(row["metrics"]) == 25
        details = row["details"]

        # 5/10 年个股收益：S4 起点未上市、S6 尾部缺价 → 4 个 PROVABLE（同价同回报）
        for years, expected in ((5, expected_ret5), (10, expected_ret10)):
            median_cell = row["metrics"][f"industry_stock_long_run_return_median_{years}y"]
            share_cell = row["metrics"][f"industry_stock_positive_return_share_{years}y"]
            assert median_cell["value"] == pytest.approx(expected)
            assert median_cell["n_effective"] == 4 and median_cell["n_total"] == 6
            assert share_cell["value"] == pytest.approx(1.0)
            assert share_cell["n_effective"] == 4 and share_cell["n_total"] == 6
            info = details[f"long_run_return_{years}y"]
            assert info["n_effective"] == 4 and info["n_total"] == 6
            assert info["n_not_listed_at_start"] == 1 and info["n_missing"] == 1
            assert info["n_unprovable"] == 0
            assert info["n_unprovable_by_reason"] == {"price_tail_missing": 1}
            assert info["end_date"] == AS_OF
            assert info["start_date"] == (
                "2020-05-06" if years == 5 else "2015-05-06"
            )
            assert info["n_positive"] == 4
            assert info["loaded_history_sufficient"] is True
        assert "as-of cohort" in details["returns_survivorship_bias"]
        assert details["returns_policy"] == {
            "rights_policy": "decline",
            "suspension_action_policy": "bridge_to_next_tradable_bar",
            "bridge_suspended_day_events": True,
        }

        # PE/PB 日频：close 单调递增、pnp/权益/股本恒定 → 日频中位单调递增 → 当前为最大值 → 100
        n_days = len(CAL)
        pe_cell = row["metrics"]["pe_10y_daily_percentile"]
        pb_cell = row["metrics"]["pb_10y_daily_percentile"]
        assert pe_cell["value"] == pytest.approx(100.0)
        assert pb_cell["value"] == pytest.approx(100.0)
        assert pe_cell["n_effective"] == n_days and pe_cell["n_total"] == n_days
        assert pb_cell["n_effective"] == n_days and pb_cell["n_total"] == n_days
        pe_hist = details["pe_10y_daily_history"]
        pb_hist = details["pb_10y_daily_history"]
        assert pe_hist["window_start"] == "2015-05-06"
        assert pe_hist["window_end"] == AS_OF
        assert pe_hist["days_in_window"] == n_days
        assert pe_hist["history_days_used"] == n_days
        assert pe_hist["loaded_window_sufficient"] is True
        assert pe_hist["current_source"] == "as_of_day_daily_median"
        # 当前值 = as_of 当日日频中位（PE=close；PB=close×100/80），不是旧 pe_median 口径的替代
        assert pe_hist["current_pe_median"] == pytest.approx(_close_at(last_idx))
        assert pb_hist["current_pb_median"] == pytest.approx(_close_at(last_idx) * 100.0 / 80.0)
        # 每日成员覆盖：as_of 当日 5 只（S1,S2,S3,S4,S5；S6 已无 bar）；最大 6（S4 上市后、S5 未剔除时）
        assert pe_hist["daily_member_coverage"]["as_of_day_members"] == 5
        assert pb_hist["daily_member_coverage"]["as_of_day_members"] == 5
        assert pe_hist["daily_member_coverage"]["max"] == 6
        assert pb_hist["daily_member_coverage"]["max"] == 6
        assert "same-basis daily series" in pe_hist["percentile_definition"]

        # 龙头：10 年前后同一集合=1.0；5 年前与目标年交集 2/3（同一 helper 参数化）
        lead10 = row["metrics"]["leader_10y_stability"]
        lead5 = row["metrics"]["leader_top3_stability"]
        assert lead10["value"] == pytest.approx(1.0)
        assert lead10["n_effective"] == 3 and lead10["n_total"] == 3
        assert lead10["unit"] == "ratio"
        assert lead5["value"] == pytest.approx(2.0 / 3.0)
        assert details["leader_top3_current"] == ["S1", "S2", "S3"]
        assert details["leader_top3_old_year"] == ["S1", "S3", "S4"]
        assert details["leader_old_year"] == 2019
        assert details["leader_old_year_10y"] == 2014
        assert details["leader_top3_old_year_10y"] == ["S3", "S2", "S1"]

        # 10 年利润波动（9 个增长率）与 5 年（4 个）共用同一 helper
        pv10 = row["metrics"]["profit_volatility_10y"]
        pv5 = row["metrics"]["profit_growth_volatility"]
        assert pv10["value"] == pytest.approx(statistics.stdev(rates10))
        assert pv10["n_effective"] == 9 and pv10["n_total"] == 9
        assert pv5["value"] == pytest.approx(statistics.stdev(rates5))
        assert pv5["n_effective"] == 4 and pv5["n_total"] == 4
        assert list(details["window_years_10y"]) == list(range(2015, 2025))
        assert sorted(details["profit_by_year_10y"]) == list(range(2015, 2025))
        for y in range(2015, 2025):
            assert details["profit_by_year_10y"][y] == pytest.approx(6.0 * _stock_net_profit(y))
            assert details["profit_coverage_10y"][y] == 6
        assert details["profit_10y_missing_growth_years"] == []

        # TTM：S4 缺 2025Q1、S5 TTM_prev<=0 → 不入样；S1,S2,S3,S6 有效
        ttm = row["metrics"]["ttm_parent_np_yoy_median"]
        assert ttm["value"] == pytest.approx(expected_ttm)
        assert ttm["n_effective"] == 4 and ttm["n_total"] == 6
        ttm_info = details["ttm_parent_np_yoy_median"]
        assert ttm_info["n_missing_quarter"] == 1
        assert ttm_info["missing_input_counts"] == {"q1_as_of_year": 1}
        assert ttm_info["n_nonpositive_ttm_prev"] == 1
        assert ttm_info["quarters_used"] == {
            "q1_as_of_year": "2025-03-31",
            "q1_target_year": "2024-03-31",
            "q1_two_years_before": "2023-03-31",
        }
        assert ttm_info["annual_years_used"] == {
            "fy_target_year": "2024-12-31",
            "fy_two_years_before": "2023-12-31",
        }
        assert "annual_l_latest_allowed" in ttm_info["version_guard"]
        assert "first_disclosure_status" in ttm_info["version_guard"]
        assert "pit_candidate_usable" in ttm_info["version_guard"]


def test_p_mode_keeps_legacy_16_metrics_unchanged() -> None:
    data = make_extra_fixture(certified_labels=True)
    payload = compute_industry_panel(
        data, AS_OF, mode="P", taxonomy=TAXONOMY, level="L1",
    )
    assert len(payload["rows"]) == 1
    row = payload["rows"][0]
    assert payload["backtest_eligible"] is True and row["backtest_eligible"] is True
    assert tuple(row["metrics"]) == isc.LEGACY_METRIC_NAMES
    assert len(row["metrics"]) == 16
    for key in (
        "window_years_10y", "long_run_return_5y", "pe_10y_daily_history",
        "ttm_parent_np_yoy_median", "leader_old_year_10y",
    ):
        assert key not in row["details"]


def test_build_stock_metrics_lookback_5_and_10_same_legacy_years() -> None:
    """10 年扩展只多载入早年数据；旧 16 指标使用的 target-5..target 各年指标完全一致。"""
    data = make_extra_fixture()
    cutoff = dt.datetime(2025, 5, 6, 15, 0)
    for code in CODES:
        sm5 = build_stock_metrics(
            data, code, cutoff, target_year=2024, lookback_years=5,
            certified_only=False, allow_latest=True,
        )
        sm10 = build_stock_metrics(
            data, code, cutoff, target_year=2024, lookback_years=10,
            certified_only=False, allow_latest=True,
        )
        # 旧 16 指标窗口 = target-4..target（2020..2024）；这些年的年度指标与 null_reasons 完全一致。
        for year in range(2020, 2025):
            assert sm5["years"][str(year)] == sm10["years"][str(year)], (code, year)
        # 2019（5y base year）在 lookback=10 下会多出 prev 2018 的资本/权益指标，但旧 16 指标只用
        # 其原始字段（revenue/net_profit 等）作 base year；这些字段值一致。
        for year in range(2019, 2025):
            for field in ("revenue", "net_profit", "parent_net_profit", "total_equity_parent"):
                assert (
                    sm5["annual_obs"][year][field].value
                    == sm10["annual_obs"][year][field].value
                ), (code, year, field)
        assert sm5["metrics"] == sm10["metrics"]
        assert (
            sm5["annual_metric_value_source_classes"]["2024"]
            == sm10["annual_metric_value_source_classes"]["2024"]
        )


# ── 窗口不足 / 零样本负例 ─────────────────────────────────────────────────


def test_insufficient_loaded_window_nulls_10y_price_metrics_only() -> None:
    data = make_extra_fixture(price_start=dt.date(2018, 1, 1))
    row = _panel(data, "A")["rows"][0]
    details = row["details"]
    for metric in (
        "industry_stock_long_run_return_median_10y",
        "industry_stock_positive_return_share_10y",
        "pe_10y_daily_percentile",
        "pb_10y_daily_percentile",
    ):
        cell = row["metrics"][metric]
        assert cell["value"] is None and cell["status"] != "ok"
        assert cell["null_reason"] == "history_before_loaded_window", metric
        assert cell["n_effective"] == 0
    for metric in (
        "industry_stock_long_run_return_median_5y",
        "industry_stock_positive_return_share_5y",
        "leader_10y_stability",
        "profit_volatility_10y",
        "ttm_parent_np_yoy_median",
    ):
        assert row["metrics"][metric]["value"] is not None, metric
    assert details["long_run_return_10y"]["start_date"] is None
    assert details["long_run_return_10y"]["loaded_history_sufficient"] is False
    assert details["long_run_return_5y"]["start_date"] == "2020-05-06"
    assert details["long_run_return_5y"]["loaded_history_sufficient"] is True
    assert details["pe_10y_daily_history"]["loaded_window_sufficient"] is False
    assert details["pe_10y_daily_history"]["history_days_used"] == 0
    assert details["pe_10y_daily_history"]["window_start"] is None


def make_zero_group_fixture() -> SyntheticBacktestData:
    """C1 只有 S1（无价/无财务/无季报）；S2 有价但无行业标签（只用于定义价格窗起点）。"""
    securities = [
        SecurityInfo(stock_code="S1", listing_date=dt.date(2015, 1, 5)),
        SecurityInfo(stock_code="S2", listing_date=dt.date(2015, 1, 5)),
    ]
    ind = [IndustryObservation(
        stock_code="S1", taxonomy=TAXONOMY, taxonomy_version="v1",
        level1_code="C1", level1_name="C1", level2_code="C1", level2_name="C1",
        report_date=dt.date(2024, 12, 31), available_at=dt.datetime(2025, 4, 30, 8, 0),
        certified=False, source="synthetic", availability_basis="statutory_deadline_only",
        statutory_deadline=dt.date(2025, 4, 30), evidence_id="synthetic:ind:S1",
    )]
    prices = {"S2": _bars_for("S2", PRICE_START, CAL[-1], CAL)}
    shares = [ShareObservation(
        stock_code="S1", effective_date=dt.date(2015, 1, 2), total_shares=100.0,
        available_at=dt.datetime(2015, 1, 2, 8, 0),
    )]
    bench = [
        BenchmarkPoint("BM", day, close=1000.0, open=1000.0, is_total_return=True)
        for day in CAL
    ]
    return SyntheticBacktestData(
        calendar=CAL, securities=securities, prices=prices, financial=[],
        industry=ind, shares=shares, benchmarks={"BM": bench}, terminals={},
    )


def test_zero_effective_samples_are_null_with_reason_not_zero() -> None:
    data = make_zero_group_fixture()
    payload = _panel(data, "A")
    assert len(payload["rows"]) == 1
    row = payload["rows"][0]
    assert row["n_stocks"] == 1
    for metric in (
        "industry_stock_long_run_return_median_5y",
        "industry_stock_long_run_return_median_10y",
        "industry_stock_positive_return_share_5y",
        "industry_stock_positive_return_share_10y",
    ):
        cell = row["metrics"][metric]
        assert cell["value"] is None and cell["n_effective"] == 0
        assert cell["null_reason"] == "no_provable_returns", metric
    for metric in ("pe_10y_daily_percentile", "pb_10y_daily_percentile"):
        cell = row["metrics"][metric]
        assert cell["value"] is None and cell["n_effective"] == 0
        assert cell["n_total"] == len(CAL)
        assert cell["null_reason"] == "insufficient_daily_history", metric
    lead = row["metrics"]["leader_10y_stability"]
    assert lead["value"] is None and lead["null_reason"] == "fewer_than_3_current_leader_revenue"
    pv = row["metrics"]["profit_volatility_10y"]
    assert pv["value"] is None and pv["null_reason"] == "missing_profit_years"
    assert pv["n_total"] == 9
    ttm = row["metrics"]["ttm_parent_np_yoy_median"]
    assert ttm["value"] is None and ttm["null_reason"] == "missing_quarter_or_annual"
    assert row["details"]["ttm_parent_np_yoy_median"]["n_missing_quarter"] == 1
    assert row["details"]["long_run_return_5y"]["n_missing"] == 1
    assert row["details"]["pe_10y_daily_history"]["loaded_window_sufficient"] is True
    assert row["details"]["pe_10y_daily_history"]["history_days_used"] == 0


def test_default_date_from_expands_to_ten_year_history() -> None:
    value = isc._default_date_from(dt.date(2019, 5, 6), 5)
    expected = (dt.date(2019, 5, 6) - dt.timedelta(days=10 * 366 + 30)).isoformat()
    assert value == expected == "2009-03-29"
    assert dt.date.fromisoformat(value) <= dt.date(2009, 5, 6)
    assert isc._default_date_from(dt.date(2019, 5, 6), 12) == (
        dt.date(2019, 5, 6) - dt.timedelta(days=12 * 366 + 30)
    ).isoformat()


# ── 25 指标 artifact / 旧 16 artifact 兼容（CLI）────────────────────────────


def _artifact_from_panel(payload: dict[str, Any]) -> dict[str, Any]:
    industries = [isc._industry_row(row) for row in payload["rows"]]
    catalog = {m: copy.deepcopy(isc.METRIC_CATALOG[m]) for m in isc.METRIC_NAMES}
    artifact: dict[str, Any] = {
        "schema_version": isc.SCHEMA_VERSION,
        "kind": "industry_history",
        "artifact_id": "industry_history_fixture_25_A",
        "generated_at": "2026-12-29T14:00:00+08:00",
        "trust": isc._default_trust(),
        "scope": {
            "target_years": [2024],
            "as_of_by_target_year": {"2024": AS_OF},
            "taxonomy_by_target_year": {"2024": TAXONOMY},
            "level": "L1", "lookback_years": 5, "hurdle": 0.10, "hurdle_basis": "after_tax",
            "mode": "A", "membership": "asof", "panel_formula_version": "industry_panel_v1",
            "metric_count": 25, "extended_history_years": 10,
            "taxonomy_switch_note": "capco_association fixture",
        },
        "metrics_catalog": catalog,
        "years": {},
        "not_covered": isc._not_covered_for_membership("asof"),
        "limitations": isc._limitations_for_membership("asof"),
        "provenance": {
            "source": "staging", "builder": "test_fixture",
            "built_at": "2026-12-29T14:00:00+08:00", "data_snapshot_hash": "snap-fixture",
            "engine_version": "test_engine", "formula_version": "industry_panel_v1",
            "taxonomy_basis": {"certified": False}, "warnings": [],
        },
    }
    year_obj = {
        "target_year": 2024, "as_of": AS_OF, "taxonomy": TAXONOMY,
        "taxonomy_versions": ["capco_association_v1"],
        "mode": "A", "backtest_eligible": False, "verdict": "PARTIAL",
        "reason_codes": ["asof_uncertified_approximation", "backtest_eligible=false"],
        "run_id": "bt-test-2024", "engine_version": "test_engine",
        "formula_version": "industry_panel_v1", "config_hash": "cfg-2024",
        "snapshot_hash": "snap-fixture", "result_hash": "result-2024",
        "n_universe_listed_asof": payload["n_universe_listed_asof"],
        "n_industry_unknown": payload["n_industry_unknown"],
        "n_industries": len(industries),
        "n_stocks_mapped": sum(int(r["n_stocks"] or 0) for r in industries),
        "industries": industries,
        "metric_summary": isc._compute_metric_summary(industries, catalog),
        "coverage": isc._coverage_summary({
            "industries": industries,
            "n_universe_listed_asof": payload["n_universe_listed_asof"],
            "n_industry_unknown": payload["n_industry_unknown"],
        }),
        "label_profile": {"n_listed_asof": 6, "n_with_label": 6, "n_unknown": 0},
        "panel_warnings": payload["warnings"],
        "panel_notes": payload["panel_notes"],
        "non_pit_latest_only_derived_inputs": payload.get(
            "non_pit_latest_only_derived_inputs"
        ),
        "taxonomy_note": "A mode as-of; NOT PIT certified",
        "run_artifact": "runs/panel_A_2025-05-06_capco_association_A.json",
    }
    artifact["years"]["2024"] = year_obj
    artifact["coverage"] = isc._compute_coverage(artifact, catalog)
    return artifact


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = isc.main([*args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _legacy16_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    """把 25 指标 fixture 收窄为旧 16 指标 artifact（模拟旧 A/L 文件：自带 16 catalog/旧清单）。"""
    legacy = copy.deepcopy(artifact)
    legacy["artifact_id"] = "industry_history_fixture_16_A_legacy"
    legacy["scope"]["metric_count"] = 16
    legacy["scope"].pop("extended_history_years", None)
    legacy["metrics_catalog"] = {
        m: copy.deepcopy(isc.METRIC_CATALOG[m]) for m in isc.LEGACY_METRIC_NAMES
    }
    for yobj in legacy["years"].values():
        for row in yobj["industries"]:
            row["metrics"] = {
                m: row["metrics"][m] for m in isc.LEGACY_METRIC_NAMES
            }
        yobj["metric_summary"] = isc._compute_metric_summary(
            yobj["industries"], legacy["metrics_catalog"]
        )
        yobj["coverage"] = isc._coverage_summary(yobj)
    legacy["not_covered"] = [
        {"metric": "industry_stock_long_run_return_median_5y", "label": "旧清单",
         "reason": "旧 16 指标 artifact 保留旧 not_covered。"},
        {"metric": "whole_industry_market_share", "label": "全行业市场份额",
         "reason": "旧清单。"},
    ]
    legacy["limitations"] = ["旧 16 指标 artifact limitations（保留原样）"]
    legacy["coverage"] = isc._compute_coverage(legacy, legacy["metrics_catalog"])
    return legacy


def test_new_25_metric_artifact_cli_and_csv(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = _artifact_from_panel(_panel(make_extra_fixture(), "A"))
    assert isc.validate_artifact(artifact) is artifact
    assert artifact["scope"]["metric_count"] == 25
    assert len(artifact["metrics_catalog"]) == 25
    assert all(len(r["metrics"]) == 25 for r in artifact["years"]["2024"]["industries"])
    assert {item["metric"] for item in artifact["not_covered"]} == {"whole_industry_market_share"}
    assert any("规模以上工业企业" in text for text in artifact["limitations"])
    path = tmp_path / "industry_history_25.json"
    path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")

    code, out, err = _run(capsys, "--artifact", str(path), "--list-metrics")
    assert code == 0, err
    assert "25 个" in out
    for metric in isc.METRIC_NAMES:
        assert metric in out, metric
    for needle in ("行业 PE 10 年日频历史分位", "TTM 归母净利润同比中位数"):
        assert needle in out, needle
    code, out, err = _run(capsys, "--artifact", str(path))
    assert code == 0 and "25 指标可用性" in out
    assert "PE 10 年日频历史分位" in out
    code, out, err = _run(capsys, "--artifact", str(path), "--year", "2024")
    assert code == 0 and "维度5" in out and "PE10y日频分位" in out
    code, payload, err = _run_json(capsys, "--artifact", str(path))
    assert code == 0, err
    assert payload["coverage"]["n_cells"] == 25
    assert set(payload["coverage"]["by_metric"]) == set(isc.METRIC_NAMES)
    assert payload["not_covered"][0]["metric"] == "whole_industry_market_share"
    code, payload, err = _run_json(
        capsys, "--artifact", str(path), "--year", "2024", "--metric",
        "pe_10y_daily_percentile",
    )
    assert code == 0, err
    assert payload["mode"] == "metric"
    assert payload["rows"][0]["value"] == pytest.approx(100.0)
    assert payload["unit"] == "percentile_0_100"
    code, payload, err = _run_json(
        capsys, "--artifact", str(path), "--year", "2024",
        "--metric", "ttm_parent_np_yoy_median", "--top", "1",
    )
    assert code == 0, err
    assert payload["mode"] == "top" and payload["n_returned"] == 1
    assert payload["rows"][0]["value"] is not None
    code, payload, err = _run_json(
        capsys, "--artifact", str(path), "--industry", "C1",
        "--metric", "industry_stock_long_run_return_median_10y",
    )
    assert code == 0, err
    assert payload["mode"] == "industry" and payload["n_with_value"] == 1
    code, payload, err = _run_json(capsys, "--artifact", str(path), "--year", "2024")
    assert code == 0, err
    assert len(payload["industries"][0]["metrics"]) == 25
    assert len(payload["metric_summary"]) == 25

    csv_file = tmp_path / "industry_history_25.csv"
    written = isc._write_csv(artifact, csv_file)
    assert written == 1
    with csv_file.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    header = rows[0]
    assert len(rows) == 2
    assert all(metric in header for metric in isc.METRIC_NAMES)
    assert header[-1] == "null_reasons"
    assert len(header) == 11 + 25 + 1
    assert header[-1] == "null_reasons"


def _run_json(
    capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[int, dict[str, Any], str]:
    code, out, err = _run(capsys, *args, "--json")
    return code, json.loads(out), err


def test_legacy16_artifact_still_validates_queries_and_csv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new_art = _artifact_from_panel(_panel(make_extra_fixture(), "A"))
    legacy = _legacy16_artifact(new_art)
    assert isc.validate_artifact(legacy) is legacy
    assert legacy["scope"]["metric_count"] == 16
    assert len(legacy["metrics_catalog"]) == 16
    assert legacy["not_covered"][0]["metric"] == "industry_stock_long_run_return_median_5y"
    path = tmp_path / "industry_history_16.json"
    path.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
    code, out, err = _run(capsys, "--artifact", str(path), "--list-metrics")
    assert code == 0, err
    assert "16 个" in out
    assert "PE10y日频分位" not in out
    code, payload, err = _run_json(capsys, "--artifact", str(path), "--year", "2024")
    assert code == 0, err
    assert len(payload["industries"][0]["metrics"]) == 16
    assert "PE10y日频分位" not in payload["industries"][0]["metrics"]
    code, out, err = _run(capsys, "--artifact", str(path), "--year", "2024")
    assert code == 0 and "维度5" not in out
    assert "16 指标可用性" in _run(capsys, "--artifact", str(path))[1]
    code, out, err = _run(
        capsys, "--artifact", str(path), "--year", "2024",
        "--metric", "pe_10y_daily_percentile",
    )
    assert code == 2 and "未知指标" in err
    csv_file = tmp_path / "legacy16.csv"
    written = isc._write_csv(legacy, csv_file)
    assert written == 1
    with csv_file.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert all(metric in rows[0] for metric in isc.LEGACY_METRIC_NAMES)
    assert all(metric not in rows[0] for metric in isc.METRIC_NAMES[len(isc.LEGACY_METRIC_NAMES):])


def test_artifact_validation_requires_all_catalog_metrics_and_consistent_count() -> None:
    artifact = _artifact_from_panel(_panel(make_extra_fixture(), "A"))
    missing = copy.deepcopy(artifact)
    del missing["years"]["2024"]["industries"][0]["metrics"]["ttm_parent_np_yoy_median"]
    with pytest.raises(isc.ArtifactError):
        isc.validate_artifact(missing)
    count_mismatch = copy.deepcopy(artifact)
    count_mismatch["scope"]["metric_count"] = 16
    with pytest.raises(isc.ArtifactError, match="metric_count"):
        isc.validate_artifact(count_mismatch)
    catalog_missing = copy.deepcopy(artifact)
    del catalog_missing["metrics_catalog"]["pe_10y_daily_percentile"]
    with pytest.raises(isc.ArtifactError):
        isc.validate_artifact(catalog_missing)
    legacy_core_missing = copy.deepcopy(artifact)
    legacy_core_missing["metrics_catalog"]["cr3"] = {
        **legacy_core_missing["metrics_catalog"]["cr3"], "unit": "ratio"
    }
    del legacy_core_missing["metrics_catalog"]["cr5"]
    legacy_core_missing["scope"]["metric_count"] = len(legacy_core_missing["metrics_catalog"])
    with pytest.raises(isc.ArtifactError, match="核心 16"):
        isc.validate_artifact(legacy_core_missing)


# ── 真实库只读小样本（可选）────────────────────────────────────────────────


def _real_db_path() -> Path | None:
    for base in (ROOT, *ROOT.parents):
        candidate = base / "data" / "valuedashboard.duckdb"
        if candidate.is_file():
            return candidate
    return None


REAL_SAMPLE_CODES = [
    "000012", "000016", "000400", "000423", "000550", "000570", "000596", "000680",
    "002095", "002232", "002315", "002195", "002148", "600536", "002253", "300002",
    "000011", "000014", "000402", "000573", "000631", "000886", "000965", "600007",
    "000026", "000096", "000419", "000501", "000554", "000705", "000759", "600056",
]


def test_real_db_small_sample_extra_metrics_and_short_window_if_db_present(
    capsys: pytest.CaptureFixture[str] | None = None,
) -> None:
    """可选：正式库只读 32 只（C/I/K/F 各 8 只），A/L 新 9 指标在若干行业非空；窗口不足负例。"""
    db = _real_db_path()
    if db is None:
        pytest.skip("正式库 data/valuedashboard.duckdb 不在当前环境")
    pytest.importorskip("duckdb")
    from app.core.backtest.db_source import from_backtest_db

    try:
        data = from_backtest_db(
            db, stock_codes=REAL_SAMPLE_CODES, date_from="2015-05-06", date_to=AS_OF,
            benchmark_id="000300",
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"正式库 backtest schema 不可读: {type(exc).__name__}: {exc}")
    for mode in ("A", "L"):
        payload = compute_industry_panel(
            data, AS_OF, mode=mode, taxonomy=TAXONOMY, level="L1",
        )
        assert len(payload["rows"]) >= 3
        row = payload["rows"][0]
        assert tuple(row["metrics"]) == isc.METRIC_NAMES
        for metric in isc.METRIC_NAMES[16:]:
            assert any(r["metrics"][metric]["value"] is not None for r in payload["rows"]), (
                mode, metric,
            )
        assert any(
            r["metrics"]["industry_stock_long_run_return_median_10y"]["n_effective"] >= 1
            for r in payload["rows"]
        )
    try:
        short_data = from_backtest_db(
            db, stock_codes=REAL_SAMPLE_CODES, date_from="2018-01-01", date_to=AS_OF,
            benchmark_id="000300",
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"正式库 backtest schema 不可读(短窗): {type(exc).__name__}: {exc}")
    short = compute_industry_panel(
        short_data, AS_OF, mode="A", taxonomy=TAXONOMY, level="L1",
    )
    any_row = short["rows"][0]
    for metric in (
        "industry_stock_long_run_return_median_10y",
        "industry_stock_positive_return_share_10y",
        "pe_10y_daily_percentile",
        "pb_10y_daily_percentile",
    ):
        cell = any_row["metrics"][metric]
        assert cell["value"] is None
        assert cell["null_reason"] == "history_before_loaded_window"
    assert any_row["metrics"]["industry_stock_long_run_return_median_5y"]["value"] is not None
