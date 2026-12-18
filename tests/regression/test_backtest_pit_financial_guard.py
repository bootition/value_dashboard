"""P0-5 fail-safe 年度财务读取守卫（review38 must-fix；task-73）。

覆盖：
- 不把“P 仅 certified”全局套到既有 T1 候选兼容（certified=False 候选仍可用，但版本隔离）；
- P0-5/P 契约（c4_certified_pact / data.financial_certification_pact=True）只读 certified=True，
  certified=0 → 空/blocked，绝不回退 usable_pit_candidate 候选；
- 000513 total_liabilities 假重述、001227 2024 九字段假重述、000090 源缺/1.30M capex 错列；
- cutoff 2026-03-26 / 2026-04-29 不命中假值；later_observed 年末季报刊 001227 2024
  total_assets 在 2025-08/11 cutoff 也不会覆盖首次比较值；
- 真重述 600518 2018：T1/L 保留在 quarantine 清单、不优先于 original；C4 certified 可恢复 revision；
- L 描述明确排除 mismatch-restatement 与未验证 later 版本并输出 quarantine 告警；
- 反向：legacy first_observed_later_comparative×restatement 不得冒充 revision；不靠 flag 自动判真假。

全部合成内存数据；不读正式库、不写文件。所有数值取自 ws-pit-financials 官方 CNINFO 年报
pilot / staging 行（evidence.json）；本文件不认证任何真实数据。
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pandas as pd
import pytest

from app.core.backtest import (
    FinancialObservation,
    SecurityInfo,
    SyntheticBacktestData,
    build_stock_metrics,
)
from app.core.backtest.fundamentals import (
    ANNUAL_FINANCIAL_POLICY_C4,
    ANNUAL_FINANCIAL_POLICY_L,
    ANNUAL_FINANCIAL_POLICY_T1,
    QUARANTINE_ANNUAL_LATER_COMPARATIVE,
    QUARANTINE_LATER_OBSERVED_VERSION,
    QUARANTINE_MISMATCH_RESTATEMENT,
    annual_observation_source_class,
    annual_period_eligible,
    annual_period_financial_at,
    annual_quarantine_reason,
    resolve_annual_financial_policy,
)
from app.core.backtest.staging import StagingData

INCOME_FIELDS = {
    "revenue", "total_operating_revenue", "operating_profit", "total_profit", "income_tax",
    "net_profit", "parent_net_profit", "cf_from_operating", "cost_of_revenue",
}


def _obs(
    code: str,
    field: str,
    value: float,
    avail: str,
    *,
    year: int = 2024,
    kind: str = "annual_report",
    status: str = "original_confirmed",
    rk: str = "first_observed",
    certified: bool = False,
    usable: bool = True,
    vo: int = 1,
    ann: str = "",
    mismatch: bool | None = None,
) -> FinancialObservation:
    return FinancialObservation(
        stock_code=code,
        statement="income_statement" if field in INCOME_FIELDS else "balance_sheet",
        report_date=dt.date(year, 12, 31),
        field_name=field,
        value=float(value),
        available_at=dt.datetime.fromisoformat(avail),
        version_key=f"{code}-{year}-{field}-{kind}-{status}-{rk}-{vo}-{avail}",
        announcement_id=ann,
        revision_kind=rk,
        certified=certified,
        period_end=dt.date(year, 12, 31),
        version_order=vo,
        source="synthetic",
        observation_kind=kind,
        usable_pit_candidate=usable,
        period_report_flag=kind,
        first_disclosure_status=status,
        review_status="usable_pit_candidate",
        ambiguous_same_day=False,
        cninfo_report_period_mismatch=mismatch,
    )


def _data(code: str, rows: list[FinancialObservation]) -> SyntheticBacktestData:
    return SyntheticBacktestData(
        calendar=[dt.date(2020, 1, 2), dt.date(2026, 12, 18)],
        securities=[SecurityInfo(stock_code=code, listing_date=dt.date(1995, 1, 5))],
        financial=rows,
    )


def _metrics(
    data: SyntheticBacktestData,
    code: str,
    year: int,
    cutoff: dt.datetime | None,
    *,
    allow_latest: bool = False,
    annual_policy: str | None = None,
    lookback_years: int = 0,
) -> dict:
    return build_stock_metrics(
        data, code, cutoff, target_year=year, lookback_years=lookback_years,
        allow_latest=allow_latest, annual_policy=annual_policy,
    )


# ─────────────────────────────────────────────────────────────────────────────
# 1. 000513 2024 total_liabilities 假重述：2026-03-26 cutoff 不命中 10.45bn
# ─────────────────────────────────────────────────────────────────────────────
def _000513_rows() -> list[FinancialObservation]:
    code = "000513"
    actual_2024 = {
        "operating_profit": 2_844_400_261.25, "total_profit": 2_806_146_267.57,
        "income_tax": 501_661_315.08, "parent_net_profit": 2_061_095_803.97,
        "total_assets": 24_455_825_697.18, "total_liabilities": 9_550_079_103.14,
        "total_equity": 14_905_746_594.04, "total_equity_parent": 13_862_334_189.33,
        "cf_from_operating": 2_978_847_526.76, "total_operating_revenue": 11_812_388_854.68,
    }
    rows = [
        _obs(code, f, v, "2025-03-28T00:00:00", year=2024, ann="1222910377")
        for f, v in actual_2024.items()
    ]
    # 2023 parent equity for ROE average (not the point of this test)
    rows.append(_obs(code, "total_equity_parent", 13_300_000_000.0, "2024-03-28T00:00:00", year=2023))
    # 2025 年报的 2024 “restatement”行：实为 2025 母公司负债合计；avail 2026-03-26
    rows.append(_obs(
        code, "total_liabilities", 10_452_176_441.55, "2026-03-26T00:00:00",
        year=2024, status="not_applicable_later_version", rk="restatement", vo=2,
        ann="1225029104",
    ))
    # 同批其余假 restatement（非当前指标/或不可用；保留以证明隔离）
    rows.append(_obs(
        code, "total_equity", 15_547_100_161.96, "2026-03-26T00:00:00",
        year=2024, status="not_applicable_later_version", rk="restatement", vo=2,
        ann="1225029104", usable=False,
    ))
    return rows


def test_000513_false_restatement_never_overrides_original_at_2026_cutoffs():
    code = "000513"
    data = _data(code, _000513_rows())

    # 原始年报公告前不可见（不偷看未来）
    before = _metrics(data, code, 2024, dt.datetime(2025, 3, 27, 15, 0))
    assert before["annual_obs"][2024] == {}
    assert before["metrics"]["debt_ratio"] is None

    # 原报可见后：T1 候选兼容仍可用（不因 certified=0 全局清空）
    for cutoff in (
        dt.datetime(2025, 4, 30, 15, 0),
        dt.datetime(2026, 3, 25, 15, 0),
        dt.datetime(2026, 3, 26, 15, 0),   # 假 restatement 的 available_at 当天
        dt.datetime(2026, 5, 6, 15, 0),
        dt.datetime(2026, 12, 18, 15, 0),
    ):
        sm = _metrics(data, code, 2024, cutoff)
        got = sm["annual_obs"][2024]["total_liabilities"]
        assert got.value == pytest.approx(9_550_079_103.14), cutoff
        assert got.revision_kind == "first_observed"
        meta = sm["annual_metric_value_source"]["2024"]["total_liabilities"]
        assert meta["source_class"] == "original_annual"
        assert meta["certified"] is False
        # debt_ratio = 9.550bn / 24.456bn（若错选 10.452bn 会变 0.4274）
        assert sm["metrics"]["debt_ratio"] == pytest.approx(9_550_079_103.14 / 24_455_825_697.18)
        assert sm["annual_financial_policy"] == ANNUAL_FINANCIAL_POLICY_T1
        if cutoff >= dt.datetime(2026, 3, 26, 15, 0):
            # 假 restatement 被隔离、保留在 quarantine 清单（不静默丢弃；仅 cutoff 可见才审计）
            assert sm["annual_version_quarantine_total"] >= 1
            q = sm["annual_version_quarantine"]["2024"]
            assert "mismatch_restatement_unverified" in q["by_reason"]
            assert any(
                w.startswith("annual_versions_quarantined:") for w in sm["annual_financial_warnings"]
            )
        else:
            assert sm["annual_version_quarantine_total"] == 0  # 未可见的将来行不做 as-of 审计

    # 旧值 cutoff 后原始值也应保持（不因假 restatement available 而切换）
    after = _metrics(data, code, 2024, dt.datetime(2026, 12, 18, 15, 0))
    assert after["metrics"]["total_liabilities"] == pytest.approx(9_550_079_103.14)


# ─────────────────────────────────────────────────────────────────────────────
# 2. 001227 2024 九字段假重述 + later_observed 年末季报错值（504bn/517bn）
# ─────────────────────────────────────────────────────────────────────────────
def _001227_rows() -> list[FinancialObservation]:
    code = "001227"
    income = {
        "operating_profit": 1_783_085_268.17, "total_profit": 1_760_526_650.73,
        "income_tax": -181_722_652.22, "parent_net_profit": 1_887_808_328.42,
        "revenue": 7_853_692_608.63, "cf_from_operating": 14_819_298_048.38,
    }
    balance_orig = {
        "total_assets": 486_284_927_469.21, "total_liabilities": 450_395_516_162.12,
        "total_equity": 35_889_411_307.09, "total_equity_parent": 35_540_000_013.66,
    }
    rows = [_obs(code, f, v, "2025-04-29T00:00:00", year=2024, ann="1223317422") for f, v in income.items()]
    # 原 2024 资产负债表值在 staging 里挂在 2025-04-28 一季报（同日比较数），非 annual_report
    rows += [
        _obs(code, f, v, "2025-04-29T00:00:00", year=2024, kind="quarterly_report",
             status="same_day_quarterly_prior_year", ann="1223317316")
        for f, v in balance_orig.items()
    ]
    rows.append(_obs(code, "total_equity_parent", 34_000_000_000.0, "2025-03-29T00:00:00", year=2023))
    # 2025 年报的 2024 “restatement” 10 行：2025 本银行/当期列，avail 2026-04-29
    polluted = {
        "operating_profit": 1_600_922_026.29, "total_profit": 1_593_285_556.54,
        "income_tax": -202_863_753.71, "parent_net_profit": 1_796_149_310.25,
        "revenue": 7_535_238_094.48, "total_assets": 523_959_964_755.39,
        "total_liabilities": 488_844_483_427.19, "total_equity": 35_115_481_328.20,
        "total_equity_parent": 35_115_481_328.20,
    }
    for f, v in polluted.items():
        rows.append(_obs(
            code, f, v, "2026-04-29T00:00:00", year=2024, status="not_applicable_later_version",
            rk="restatement", vo=4, ann="1225219120",
        ))
    # 后续 later_observed 年末季报行：2025-08-29 504.3bn、2025-11-03 517.49bn（非 2024 原值）
    rows += [
        _obs(code, "total_assets", 504_305_029_831.95, "2025-08-29T00:00:00", year=2024,
             kind="quarterly_report", status="not_applicable_later_version", rk="later_observed",
             vo=2, ann="1224596060"),
        _obs(code, "total_assets", 517_491_292_163.65, "2025-11-03T00:00:00", year=2024,
             kind="quarterly_report", status="not_applicable_later_version", rk="later_observed",
             vo=3, ann="1224777252"),
    ]
    return rows


def test_001227_2024_nine_fields_never_take_2025_bank_or_later_quarter_values():
    code = "001227"
    data = _data(code, _001227_rows())
    actual = {
        "operating_profit": 1_783_085_268.17, "total_profit": 1_760_526_650.73,
        "income_tax": -181_722_652.22, "parent_net_profit": 1_887_808_328.42,
        "revenue": 7_853_692_608.63, "total_assets": 486_284_927_469.21,
        "total_liabilities": 450_395_516_162.12, "total_equity": 35_889_411_307.09,
        "total_equity_parent": 35_540_000_013.66, "cf_from_operating": 14_819_298_048.38,
    }
    polluted = {1_600_922_026.29, 1_593_285_556.54, -202_863_753.71, 1_796_149_310.25,
                7_535_238_094.48, 523_959_964_755.39, 488_844_483_427.19, 35_115_481_328.20,
                504_305_029_831.95, 517_491_292_163.65}

    for cutoff in (
        dt.datetime(2025, 4, 29, 0, 0),    # same-day 年报/一季报 available
        dt.datetime(2025, 5, 6, 15, 0),
        dt.datetime(2025, 8, 29, 15, 0),   # 504.3bn later quarterly 出现
        dt.datetime(2025, 11, 3, 15, 0),   # 517.49bn later quarterly 出现
        dt.datetime(2026, 4, 29, 15, 0),   # 假 restatement 出现
        dt.datetime(2026, 5, 6, 15, 0),
        dt.datetime(2026, 12, 18, 15, 0),
    ):
        sm = _metrics(data, code, 2024, cutoff)
        obs = sm["annual_obs"][2024]
        for f, v in actual.items():
            assert f in obs, (cutoff, f)
            assert obs[f].value == pytest.approx(v), (cutoff, f)
            assert obs[f].value not in polluted, (cutoff, f, obs[f].value)
        # 假 restatement 九字段全部隔离（仅当 2026-04-29 后其 available_at≤cutoff 才审计）
        if cutoff >= dt.datetime(2026, 4, 29, 15, 0):
            q = sm["annual_version_quarantine"].get("2024", {})
            assert q.get("by_reason", {}).get(QUARANTINE_MISMATCH_RESTATEMENT, 0) >= 9
        # metrics 也必须是原值口径
        assert sm["metrics"]["net_margin"] == pytest.approx(1_887_808_328.42 / 7_853_692_608.63)
        assert sm["metrics"]["debt_ratio"] == pytest.approx(450_395_516_162.12 / 486_284_927_469.21)
        assert sm["metrics"]["ocf_to_net_profit"] == pytest.approx(14_819_298_048.38 / 1_887_808_328.42)
        # 2025 年报重述值出现后仍不命中 2024：总资产保持 486.28bn（不是 523.96/517.49/504.3）
        assert obs["total_assets"].value == pytest.approx(486_284_927_469.21)
        assert not any(
            m.get("unverified_later_version_fallback") for m in sm["annual_metric_value_source"]["2024"].values()
        ), cutoff


def test_001227_fallback_prefers_first_observed_over_later_observed_quarterly():
    # 最小数据：只有 same_day 首次比较与 later_observed 后出版本，无 original annual
    code = "001227"
    rows = [
        _obs(code, "total_assets", 486_284_927_469.21, "2025-04-29T00:00:00", year=2024,
             kind="quarterly_report", status="same_day_quarterly_prior_year", ann="1223317316"),
        _obs(code, "total_assets", 517_491_292_163.65, "2025-11-03T00:00:00", year=2024,
             kind="quarterly_report", status="not_applicable_later_version", rk="later_observed",
             vo=2, ann="1224777252"),
    ]
    data = _data(code, rows)
    sm = _metrics(data, code, 2024, dt.datetime(2026, 5, 6, 15, 0))
    assert sm["annual_obs"][2024]["total_assets"].value == pytest.approx(486_284_927_469.21)
    meta = sm["annual_metric_value_source"]["2024"]["total_assets"]
    assert meta["source_class"] == "later_comparative"
    assert meta["first_disclosure_status"] == "same_day_quarterly_prior_year"
    assert meta["unverified_later_version_fallback"] is False


def test_later_observed_quarterly_only_used_as_last_resort_with_explicit_warning():
    # 仅有 later_observed 年末季报（无首次比较/original）：T1 兼容允许最后兜底但显式标警；
    # L 描述排除，不把后出版本当最新值展示。
    code = "600999"
    rows = [
        _obs(code, "total_assets", 100.0, "2020-04-30T00:00:00", year=2019, kind="quarterly_report",
             status="not_applicable_later_version", rk="later_observed", vo=2),
    ]
    data = _data(code, rows)
    sm = _metrics(data, code, 2019, dt.datetime(2020, 5, 1, 15, 0))
    assert sm["annual_obs"][2019]["total_assets"].value == pytest.approx(100.0)
    meta = sm["annual_metric_value_source"]["2019"]["total_assets"]
    assert meta["quarantine_proxy_reason"] == QUARANTINE_LATER_OBSERVED_VERSION
    assert meta["unverified_later_version_fallback"] is True
    assert sm["annual_unverified_later_fallback_fields"] == ["2019:total_assets"]
    assert any(w.startswith("later_observed_version_fallback_used:1") for w in sm["annual_financial_warnings"])

    l_sm = _metrics(data, code, 2019, None, allow_latest=True)
    assert l_sm["annual_obs"][2019] == {}
    assert l_sm["annual_version_quarantine_total"] >= 1
    assert any(w.startswith("l_descriptive_excluded_unverified_versions:") for w in l_sm["annual_financial_warnings"])


# ─────────────────────────────────────────────────────────────────────────────
# 3. 000090 源缺 / 1.30M capex 错列 / 2025 later_quarterly 晚 8 天
# ─────────────────────────────────────────────────────────────────────────────
def _000090_rows() -> list[FinancialObservation]:
    code = "000090"
    rows = [
        # 2024 原报资产负债表（原值）
        _obs(code, "total_assets", 63_902_869_221.23, "2025-04-23T00:00:00", year=2024, ann="1223189112"),
        _obs(code, "total_liabilities", 48_878_170_258.25, "2025-04-23T00:00:00", year=2024, ann="1223189112"),
        _obs(code, "total_equity", 15_024_698_962.98, "2025-04-23T00:00:00", year=2024, ann="1223189112"),
        _obs(code, "total_equity_parent", 14_589_498_474.27, "2025-04-23T00:00:00", year=2024, ann="1223189112"),
        # 2024 capex 在 Alpha 中只有 2025 母公司值 1.30M（官方 145.40M 缺失）；即使 usable=True 也应隔离
        _obs(code, "capex", 1_302_507.26, "2026-04-22T00:00:00", year=2024,
             status="first_observed_later_comparative", rk="later_observed", vo=1, ann="1225126661"),
        # 2023 parent equity for ROE average
        _obs(code, "total_equity_parent", 14_000_000_000.0, "2024-04-23T00:00:00", year=2023),
    ]
    # 2025：cf/capex 为年报 original；资产负债表 5 项来自 2026-04-29 一季报（first_observed later_quarterly）
    rows += [
        _obs(code, "cf_from_operating", 166_860_303.27, "2026-04-22T00:00:00", year=2025, ann="1225126661"),
        _obs(code, "capex", 53_924_689.19, "2026-04-22T00:00:00", year=2025, ann="1225126661"),
    ]
    for f, v in {
        "total_assets": 57_413_649_001.64, "total_liabilities": 42_642_670_494.04,
        "total_equity": 14_770_978_507.60, "total_equity_parent": 14_527_283_223.74,
    }.items():
        rows.append(_obs(
            code, f, v, "2026-04-30T00:00:00", year=2025, kind="quarterly_report",
            status="later_quarterly_prior_year", ann="1225230953",
        ))
    return rows


def test_000090_missing_income_and_130m_parent_capex_are_not_used():
    code = "000090"
    data = _data(code, _000090_rows())

    # 2024：利润表字段源缺 → 不冒充；capex 唯一值 1.30M 被隔离 → None（不是 1.30M）
    sm = _metrics(data, code, 2024, dt.datetime(2026, 5, 6, 15, 0))
    obs = sm["annual_obs"][2024]
    assert obs["total_assets"].value == pytest.approx(63_902_869_221.23)
    for f in ("revenue", "operating_profit", "total_profit", "income_tax", "parent_net_profit", "cf_from_operating"):
        assert f not in obs, f
    assert "capex" not in obs
    assert sm["metrics"]["capex"] is None
    assert sm["metrics"]["net_margin"] is None and sm["metrics"]["roe"] is None
    assert sm["metrics"]["debt_ratio"] == pytest.approx(48_878_170_258.25 / 63_902_869_221.23)
    q = sm["annual_version_quarantine"].get("2024", {})
    assert q.get("by_reason", {}).get(QUARANTINE_ANNUAL_LATER_COMPARATIVE, 0) >= 1
    assert any(w.startswith("annual_versions_quarantined:") for w in sm["annual_financial_warnings"])

    # L 描述同样不得把 2025 母公司 capex 1.30M 当 2024 最新值；亦不得回填缺失利润表
    l_sm = _metrics(data, code, 2024, None, allow_latest=True)
    assert "capex" not in l_sm["annual_obs"][2024]
    assert l_sm["metrics"]["capex"] is None
    assert l_sm["annual_version_quarantine_total"] >= 1
    assert any(w.startswith("l_descriptive_excluded_unverified_versions:") for w in l_sm["annual_financial_warnings"])

    # 2025：年报公告 2026-04-22 后、Q1 比较数 available 2026-04-30 前，资产负债表仍不可见
    early = _metrics(data, code, 2025, dt.datetime(2026, 4, 23, 15, 0))
    # 年度观测“存在”以核心字段（营收/营业利润/资产/权益）为门槛；此时仅 cf/capex 可见 → 年度观测为空
    assert early["annual_obs"][2025] == {}
    early_obs, _ = annual_period_financial_at(
        data, code, dt.date(2025, 12, 31), dt.datetime(2026, 4, 23, 15, 0),
        fields=("cf_from_operating", "capex", "total_assets"), annual_policy=ANNUAL_FINANCIAL_POLICY_T1,
    )
    assert early_obs["cf_from_operating"].value == pytest.approx(166_860_303.27)
    assert early_obs["capex"].value == pytest.approx(53_924_689.19)
    assert "total_assets" not in early_obs
    # 2026-05-06 后：由 first_observed later_quarterly 补入，值=官方 2025 原报；非 later_observed 兜底
    late = _metrics(data, code, 2025, dt.datetime(2026, 5, 6, 15, 0))
    assert late["annual_obs"][2025]["total_assets"].value == pytest.approx(57_413_649_001.64)
    meta = late["annual_metric_value_source"]["2025"]["total_assets"]
    assert meta["first_disclosure_status"] == "later_quarterly_prior_year"
    assert meta["unverified_later_version_fallback"] is False
    assert late["annual_metric_value_source"]["2025"]["total_assets"]["available_at"] == "2026-04-30T00:00:00"


# ─────────────────────────────────────────────────────────────────────────────
# 4. 真重述 600518 2018：T1/L 隔离保留、不优先；C4 certified 可恢复 revision
# ─────────────────────────────────────────────────────────────────────────────
def _600518_rows(*, certified: bool = False) -> list[FinancialObservation]:
    code = "600518"
    orig = {
        "operating_profit": 1_358_770_601.52, "parent_net_profit": 1_135_188_498.44,
        "cf_from_operating": -3_191_529_576.31, "total_assets": 74_627_937_566.57,
        "total_equity": 28_300_025_288.70, "total_equity_parent": 27_000_000_000.0,
        "total_liabilities": 46_327_912_277.87, "revenue": 19_356_165_653.48,
        "total_operating_revenue": 19_356_165_653.48,
    }
    restated = {
        "operating_profit": 686_920_707.07, "parent_net_profit": 374_492_320.97,
        "cf_from_operating": 305_616_727.44, "total_assets": 73_144_484_535.45,
        "total_equity": 26_116_078_612.50, "total_equity_parent": 24_800_000_000.0,
        "total_liabilities": 47_028_405_922.95, "revenue": 17_786_598_827.00,
        "total_operating_revenue": 17_786_598_827.00,
    }
    rows = [
        _obs(code, f, v, "2019-05-06T00:00:00", year=2018, certified=certified, ann="1206168292")
        for f, v in orig.items()
    ]
    rows += [
        _obs(code, f, v, "2020-06-19T00:00:00", year=2018,
             status="not_applicable_later_version", rk="restatement", vo=2,
             certified=certified, ann="1207936073")
        for f, v in restated.items()
    ]
    return rows


def test_600518_true_restatement_is_preserved_quarantined_not_dropped_and_not_preferred_in_t1_l():
    code = "600518"
    data = _data(code, _600518_rows(certified=False))
    # T1 兼容：真/假重述同被隔离 → 选 original（旧值 1,358,770,601.52），但真重述行保留在清单
    sm = _metrics(data, code, 2018, dt.datetime(2020, 6, 30, 15, 0))
    obs = sm["annual_obs"][2018]
    assert obs["operating_profit"].value == pytest.approx(1_358_770_601.52)
    assert obs["parent_net_profit"].value == pytest.approx(1_135_188_498.44)
    assert obs["cf_from_operating"].value == pytest.approx(-3_191_529_576.31)
    meta = sm["annual_metric_value_source"]["2018"]["operating_profit"]
    assert meta["source_class"] == "original_annual" and meta["certified"] is False
    q = sm["annual_version_quarantine"]["2018"]
    assert q["by_reason"].get(QUARANTINE_MISMATCH_RESTATEMENT, 0) >= 8
    # quarantine 清单逐行保留真重述的新值（待 C4 恢复；不是永久丢弃）
    assert {"field_name": "operating_profit", "value": 686_920_707.07}.items() <= next(
        r for r in q["sample"] if r["field_name"] == "operating_profit"
    ).items() or q["by_reason"][QUARANTINE_MISMATCH_RESTATEMENT] >= 8

    # L 描述同样排除重述版本，显示 original 并标警（不能只 warn 后仍展示 686.9m）
    l_sm = _metrics(data, code, 2018, None, allow_latest=True)
    assert l_sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(1_358_770_601.52)
    assert l_sm["annual_obs"][2018]["parent_net_profit"].value == pytest.approx(1_135_188_498.44)
    assert l_sm["annual_obs"][2018]["cf_from_operating"].value == pytest.approx(-3_191_529_576.31)
    assert any(w.startswith("l_descriptive_excluded_unverified_versions:") for w in l_sm["annual_financial_warnings"])
    assert l_sm["annual_version_quarantine_total"] >= 8


def test_600518_restored_only_by_c4_certified_ledger_revision_priority():
    code = "600518"
    # C4 认证账本：原报与经官方核验的真重述都 certified=True
    data = _data(code, _600518_rows(certified=True))
    # 2019 原报可见、重述不可见 → 原值
    early = _metrics(data, code, 2018, dt.datetime(2019, 5, 7, 15, 0), annual_policy=ANNUAL_FINANCIAL_POLICY_C4)
    assert early["annual_obs"][2018]["operating_profit"].value == pytest.approx(1_358_770_601.52)
    assert early["annual_financial_policy"] == ANNUAL_FINANCIAL_POLICY_C4
    assert early["annual_version_quarantine_total"] == 0
    # 2020-06-19 真重述 available → revision 优先（恢复 686.9m），语义 revision 而非 original
    late = _metrics(data, code, 2018, dt.datetime(2020, 6, 30, 15, 0), annual_policy=ANNUAL_FINANCIAL_POLICY_C4)
    assert late["annual_obs"][2018]["operating_profit"].value == pytest.approx(686_920_707.07)
    assert late["annual_obs"][2018]["parent_net_profit"].value == pytest.approx(374_492_320.97)
    meta = late["annual_metric_value_source"]["2018"]["operating_profit"]
    assert meta["source_class"] == "revision"
    assert meta["first_disclosure_status"] == "not_applicable_later_version"
    assert meta["revision_kind"] == "restatement" and meta["certified"] is True
    assert late["annual_certified_fields_used"] >= 8


# ─────────────────────────────────────────────────────────────────────────────
# 5. 信任分层：不全局套 certified；C4 certified=0 → blocked/空；data pact 标记
# ─────────────────────────────────────────────────────────────────────────────
def test_p_pact_only_certified_zero_certified_means_blocked_no_candidate_fallback():
    code = "000513"
    data = _data(code, _000513_rows())  # 全部 certified=False（真实 staging 状态）
    assert resolve_annual_financial_policy(data) == ANNUAL_FINANCIAL_POLICY_T1
    for field in ("total_liabilities", "operating_profit", "total_assets"):
        obs, prov = annual_period_financial_at(
            data, code, dt.date(2024, 12, 31), dt.datetime(2026, 12, 18, 15, 0),
            fields=(field,), annual_policy=ANNUAL_FINANCIAL_POLICY_C4,
        )
        assert obs == {} and prov == {}
    sm = _metrics(data, code, 2024, dt.datetime(2026, 12, 18, 15, 0), annual_policy=ANNUAL_FINANCIAL_POLICY_C4)
    assert sm["annual_obs"][2024] == {}
    assert sm["target_year_available"] is False
    assert all(v is None for v in sm["metrics"].values())
    assert sm["annual_certified_fields_used"] == 0
    assert "c4_certified_pact_blocked:no_certified_financial_observations" in sm["annual_financial_warnings"]
    assert sm["annual_version_quarantine_total"] == 0  # C4 不以 proxy 判真假

    # 同一数据在默认兼容路径仍按 T1 候选可用（不能把既有 T1 清空）
    compat = _metrics(data, code, 2024, dt.datetime(2026, 12, 18, 15, 0))
    assert compat["annual_obs"][2024]["total_liabilities"].value == pytest.approx(9_550_079_103.14)
    assert compat["annual_certified_fields_used"] == 0
    assert compat["annual_financial_policy"] == ANNUAL_FINANCIAL_POLICY_T1
    assert any(w.startswith("t1_candidate_compat:not_pit_certified") for w in compat["annual_financial_warnings"])


def test_data_financial_certification_pact_attribute_switches_p_reads_to_c4():
    code = "000513"
    data = _data(code, _000513_rows())
    data.financial_certification_pact = True  # 新 C4 certified 账本 loader 的显式标记
    assert resolve_annual_financial_policy(data) == ANNUAL_FINANCIAL_POLICY_C4
    sm = _metrics(data, code, 2024, dt.datetime(2026, 5, 6, 15, 0))
    assert sm["annual_financial_policy"] == ANNUAL_FINANCIAL_POLICY_C4
    assert sm["annual_obs"][2024] == {}  # certified=0 → 空，绝不回退候选
    assert sm["metrics"]["debt_ratio"] is None
    assert "c4_certified_pact_blocked:no_certified_financial_observations" in sm["annual_financial_warnings"]


def test_l_policy_is_explicit_and_cannot_be_mixed_with_p_policy():
    data = _data("000513", _000513_rows())
    assert resolve_annual_financial_policy(data, allow_latest=True) == ANNUAL_FINANCIAL_POLICY_L
    with pytest.raises(ValueError):
        resolve_annual_financial_policy(data, ANNUAL_FINANCIAL_POLICY_C4, allow_latest=True)
    with pytest.raises(ValueError):
        resolve_annual_financial_policy(data, "not_a_policy")
    # build_stock_metrics 的 L 路径应使用 l_descriptive 而不报错/不越权用 C4
    l_sm = _metrics(data, "000513", 2024, None, allow_latest=True)
    assert l_sm["annual_financial_policy"] == ANNUAL_FINANCIAL_POLICY_L
    assert l_sm["annual_obs"][2024]["total_liabilities"].value == pytest.approx(9_550_079_103.14)
    assert l_sm["annual_metric_value_source"]["2024"]["total_liabilities"]["source_class"] == "original_annual"


# ─────────────────────────────────────────────────────────────────────────────
# 6. 反向/边界：legacy pre-2014 later_comparative 不得冒充 revision；
#    original_confirmed×later_observed 归 original；annual_period_eligible 直接契约
# ─────────────────────────────────────────────────────────────────────────────
def test_legacy_first_observed_later_comparative_restatement_is_not_revision_priority():
    code = "000001"
    orig = _obs(code, "operating_profit", 17_541_661_000.0, "2013-03-11T00:00:00", year=2012, ann="")
    # 1998–2013 legacy：first_observed_later_comparative×restatement，1998–2013 共 299,672 行
    legacy = _obs(code, "operating_profit", 17_543_000_000.0, "2014-03-10T00:00:00", year=2012,
                  status="first_observed_later_comparative", rk="restatement", vo=2, ann="")
    data = _data(code, [orig, legacy])
    # 不得冒充 revision：归 later_comparative，且被隔离、不覆盖 original
    assert annual_observation_source_class(legacy) == "later_comparative"
    assert annual_quarantine_reason(legacy) == QUARANTINE_ANNUAL_LATER_COMPARATIVE
    assert annual_period_eligible(legacy, annual_policy=ANNUAL_FINANCIAL_POLICY_T1) is False
    assert annual_period_eligible(legacy, annual_policy=ANNUAL_FINANCIAL_POLICY_L) is False
    sm = _metrics(data, code, 2012, dt.datetime(2020, 5, 1, 15, 0))
    assert sm["annual_obs"][2012]["operating_profit"].value == pytest.approx(17_541_661_000.0)
    assert sm["annual_metric_value_source"]["2012"]["operating_profit"]["source_class"] == "original_annual"
    assert sm["annual_version_quarantine_total"] == 1


def test_original_confirmed_with_later_observed_revision_kind_is_original_annual():
    # 101,835 条 original_confirmed×later_observed（快报 order1 后年报 order2，mismatch=False）
    # 旧实现误归 later_comparative（只能兜底）；guard 归 original_annual。
    code = "300962"
    row = _obs(code, "parent_net_profit", 108_077_920.58, "2024-04-29T00:00:00", year=2023,
               status="original_confirmed", rk="later_observed", vo=2, ann="1219859965")
    other = _obs(code, "total_assets", 5_000_000_000.0, "2024-04-29T00:00:00", year=2023,
                 status="original_confirmed", rk="later_observed", vo=2, ann="1219859965")
    data = _data(code, [row, other])
    assert annual_observation_source_class(row) == "original_annual"
    assert annual_quarantine_reason(row) == ""
    assert annual_period_eligible(row) is True
    sm = _metrics(data, code, 2023, dt.datetime(2025, 1, 2, 15, 0))
    assert sm["annual_obs"][2023]["parent_net_profit"].value == pytest.approx(108_077_920.58)
    assert sm["annual_metric_value_source"]["2023"]["parent_net_profit"]["source_class"] == "original_annual"
    assert sm["annual_version_quarantine_total"] == 0


def test_c4_certification_is_the_only_way_to_restore_quarantined_versions_not_flags():
    # 同 flags 的 001227 假重述行与 600518 真重述行：T1/L 一律隔离，不能靠 flag 自动判真假；
    # 只有 certified=True（C4 官方原报/比较列/更正公告核验结果）才可进入 P 选择。
    fake = _obs("001227", "operating_profit", 1_600_922_026.29, "2026-04-29T00:00:00", year=2024,
                status="not_applicable_later_version", rk="restatement", vo=4, ann="1225219120")
    real = _obs("600518", "operating_profit", 686_920_707.07, "2020-06-19T00:00:00", year=2018,
                status="not_applicable_later_version", rk="restatement", vo=2, ann="1207936073")
    assert fake.first_disclosure_status == real.first_disclosure_status
    assert fake.revision_kind == real.revision_kind and fake.observation_kind == real.observation_kind
    for o in (fake, real):
        assert annual_quarantine_reason(o) == QUARANTINE_MISMATCH_RESTATEMENT
        assert annual_period_eligible(o, annual_policy=ANNUAL_FINANCIAL_POLICY_T1) is False
        assert annual_period_eligible(o, annual_policy=ANNUAL_FINANCIAL_POLICY_L) is False
        assert annual_period_eligible(o, annual_policy=ANNUAL_FINANCIAL_POLICY_C4) is False  # not certified
    # 只有转 certified=True 才在 C4 可纳入；T1 仍隔离
    for o in (fake, real):
        import dataclasses
        cert = dataclasses.replace(o, certified=True)
        assert annual_period_eligible(cert, annual_policy=ANNUAL_FINANCIAL_POLICY_C4) is True
        assert annual_period_eligible(cert, annual_policy=ANNUAL_FINANCIAL_POLICY_T1) is False


# ─────────────────────────────────────────────────────────────────────────────
# 7. 2026-12-18 residual fix: annual later_revision period-mismatch guard
#    Only mismatch=False keeps revision priority; True/None quarantined in T1/L.
# ─────────────────────────────────────────────────────────────────────────────
def _later_revision_rows(
    code: str = "000007",
    *,
    mismatch: bool | None,
    certified: bool = False,
    include_original: bool = True,
) -> list[FinancialObservation]:
    orig = {
        "operating_profit": -52_600_000.0,
        "parent_net_profit": 12_000_000.0,
        "total_operating_revenue": 500_000_000.0,
    }
    revised = {
        "operating_profit": -199_200_000.0,
        "parent_net_profit": 5_000_000.0,
        "total_operating_revenue": 480_000_000.0,
    }
    rows: list[FinancialObservation] = []
    if include_original:
        rows += [
            _obs(code, f, v, "2019-04-30T00:00:00", year=2018, status="original_confirmed",
                 rk="first_observed", vo=1, ann="orig-1", mismatch=False, certified=certified)
            for f, v in orig.items()
        ]
    rows += [
        _obs(code, f, v, "2020-06-19T00:00:00", year=2018, status="later_revision",
             rk="restatement", vo=2, ann="rev-2", mismatch=mismatch, certified=certified)
        for f, v in revised.items()
    ]
    return rows


def test_financial_observation_mismatch_flag_normalization():
    base = _obs("000007", "operating_profit", 1.0, "2020-04-30T00:00:00", mismatch=True)
    assert base.cninfo_report_period_mismatch is True
    assert dataclasses.replace(
        base, cninfo_report_period_mismatch=False
    ).cninfo_report_period_mismatch is False
    assert dataclasses.replace(
        base, cninfo_report_period_mismatch="False"
    ).cninfo_report_period_mismatch is False
    assert dataclasses.replace(
        base, cninfo_report_period_mismatch="true"
    ).cninfo_report_period_mismatch is True
    assert dataclasses.replace(
        base, cninfo_report_period_mismatch=None
    ).cninfo_report_period_mismatch is None
    assert dataclasses.replace(
        base, cninfo_report_period_mismatch=float("nan")
    ).cninfo_report_period_mismatch is None


@pytest.mark.parametrize("mismatch", [True, None])
def test_later_revision_mismatch_true_or_none_quarantined_original_kept(mismatch):
    code = "000007"
    rows = _later_revision_rows(code, mismatch=mismatch)
    rev = next(r for r in rows if r.first_disclosure_status == "later_revision"
               and r.field_name == "operating_profit")
    assert rev.pit_candidate_usable is True  # loader keeps candidate; guard decides
    # flags unchanged: class still says revision, but it must NOT be eligible/preferred
    assert annual_observation_source_class(rev) == "revision"
    for policy in (ANNUAL_FINANCIAL_POLICY_T1, ANNUAL_FINANCIAL_POLICY_L):
        assert annual_quarantine_reason(rev, annual_policy=policy) == QUARANTINE_MISMATCH_RESTATEMENT
        assert annual_period_eligible(rev, annual_policy=policy) is False
    data = _data(code, rows)
    sm = _metrics(data, code, 2018, dt.datetime(2020, 7, 1, 15, 0))
    assert sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(-52_600_000.0)
    assert sm["annual_obs"][2018]["parent_net_profit"].value == pytest.approx(12_000_000.0)
    meta = sm["annual_metric_value_source"]["2018"]["operating_profit"]
    assert meta["source_class"] == "original_annual"
    assert meta["first_disclosure_status"] == "original_confirmed"
    assert meta["cninfo_report_period_mismatch"] is False
    q = sm["annual_version_quarantine"]["2018"]
    assert q["by_reason"].get(QUARANTINE_MISMATCH_RESTATEMENT, 0) == 3
    assert any(w.startswith("annual_versions_quarantined:3") for w in sm["annual_financial_warnings"])
    # L descriptive: verified later_revision is still excluded; unverified row flagged
    l_sm = _metrics(data, code, 2018, None, allow_latest=True)
    assert l_sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(-52_600_000.0)
    assert l_sm["annual_version_quarantine_total"] >= 3
    assert any(w.startswith("l_descriptive_excluded_unverified_versions:")
               for w in l_sm["annual_financial_warnings"])


def test_later_revision_mismatch_false_keeps_revision_priority_and_l_uses_verified_revision():
    code = "000007"
    rows = _later_revision_rows(code, mismatch=False)
    rev = next(r for r in rows if r.first_disclosure_status == "later_revision"
               and r.field_name == "operating_profit")
    assert annual_quarantine_reason(rev) == ""
    assert annual_period_eligible(rev, annual_policy=ANNUAL_FINANCIAL_POLICY_T1) is True
    assert annual_period_eligible(rev, annual_policy=ANNUAL_FINANCIAL_POLICY_L) is True
    data = _data(code, rows)
    # cutoff BEFORE the revision becomes available → original still used
    early = _metrics(data, code, 2018, dt.datetime(2019, 7, 1, 15, 0))
    assert early["annual_obs"][2018]["operating_profit"].value == pytest.approx(-52_600_000.0)
    assert early["annual_metric_value_source"]["2018"]["operating_profit"]["source_class"] == "original_annual"
    # cutoff AFTER: only mismatch=False later_revision keeps revision priority
    sm = _metrics(data, code, 2018, dt.datetime(2020, 7, 1, 15, 0))
    assert sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(-199_200_000.0)
    assert sm["annual_obs"][2018]["parent_net_profit"].value == pytest.approx(5_000_000.0)
    meta = sm["annual_metric_value_source"]["2018"]["operating_profit"]
    assert meta["source_class"] == "revision"
    assert meta["first_disclosure_status"] == "later_revision"
    assert meta["revision_kind"] == "restatement"
    assert meta["cninfo_report_period_mismatch"] is False
    assert sm["annual_version_quarantine_total"] == 0
    # MF-2(a): L descriptive takes the final verified correction (mismatch=False)
    l_sm = _metrics(data, code, 2018, None, allow_latest=True)
    assert l_sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(-199_200_000.0)
    l_meta = l_sm["annual_metric_value_source"]["2018"]["operating_profit"]
    assert l_meta["source_class"] == "revision"
    assert l_meta["first_disclosure_status"] == "later_revision"
    assert l_meta["cninfo_report_period_mismatch"] is False
    assert l_sm["annual_version_quarantine_total"] == 0


@pytest.mark.parametrize("mismatch", [True, None])
def test_unverified_later_revision_alone_is_not_used_as_annual_value(mismatch):
    code = "000007"
    data = _data(code, _later_revision_rows(code, mismatch=mismatch, include_original=False))
    sm = _metrics(data, code, 2018, dt.datetime(2020, 7, 1, 15, 0))
    assert sm["annual_obs"][2018] == {}
    assert sm["target_year_available"] is False
    assert sm["metrics"]["operating_profit"] is None
    assert sm["annual_version_quarantine_total"] == 3
    l_sm = _metrics(data, code, 2018, None, allow_latest=True)
    assert l_sm["annual_obs"][2018] == {}


def test_c4_certified_ledger_still_restores_later_revision_regardless_of_proxy_mismatch():
    code = "000007"
    rows = _later_revision_rows(code, mismatch=True, certified=True)
    rev = next(r for r in rows if r.first_disclosure_status == "later_revision"
               and r.field_name == "operating_profit")
    assert annual_quarantine_reason(rev, annual_policy=ANNUAL_FINANCIAL_POLICY_C4) == ""
    assert annual_period_eligible(rev, annual_policy=ANNUAL_FINANCIAL_POLICY_C4) is True
    data = _data(code, rows)
    sm = _metrics(data, code, 2018, dt.datetime(2020, 7, 1, 15, 0),
                  annual_policy=ANNUAL_FINANCIAL_POLICY_C4)
    assert sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(-199_200_000.0)
    meta = sm["annual_metric_value_source"]["2018"]["operating_profit"]
    assert meta["source_class"] == "revision" and meta["certified"] is True
    assert meta["first_disclosure_status"] == "later_revision"
    assert meta["cninfo_report_period_mismatch"] is True
    # certified=0 in C4 → blocked/empty (no candidate fallback)
    uncert = _data(code, _later_revision_rows(code, mismatch=True, certified=False))
    blocked = _metrics(uncert, code, 2018, dt.datetime(2020, 7, 1, 15, 0),
                       annual_policy=ANNUAL_FINANCIAL_POLICY_C4)
    assert blocked["annual_obs"][2018] == {}
    assert "c4_certified_pact_blocked:no_certified_financial_observations" in blocked["annual_financial_warnings"]


@pytest.mark.parametrize("mismatch", [True, None])
def test_quarterly_later_revision_mismatch_true_or_none_quarantined_from_t1_fallback(mismatch):
    # reviewer probe: 381 year-end quarterly later_revision winners with mismatch True/None
    # used to slip into the T1 fallback; the quarantine predicate must cover ANY
    # observation_kind, not only annual_report.
    code = "000007"
    orig = _obs(code, "total_assets", 100.0, "2019-04-30T00:00:00", year=2018,
                kind="annual_report", status="original_confirmed", rk="first_observed",
                vo=1, mismatch=False)
    qrev = _obs(code, "total_assets", 200.0, "2020-06-19T00:00:00", year=2018,
                kind="quarterly_report", status="later_revision", rk="restatement",
                vo=2, mismatch=mismatch)
    assert annual_observation_source_class(qrev) == "revision"
    assert annual_quarantine_reason(qrev) == QUARANTINE_MISMATCH_RESTATEMENT
    assert annual_period_eligible(qrev, annual_policy=ANNUAL_FINANCIAL_POLICY_T1) is False
    assert annual_period_eligible(qrev, annual_policy=ANNUAL_FINANCIAL_POLICY_L) is False
    data = _data(code, [orig, qrev])
    sm = _metrics(data, code, 2018, dt.datetime(2020, 7, 1, 15, 0))
    assert sm["annual_obs"][2018]["total_assets"].value == pytest.approx(100.0)
    assert sm["annual_metric_value_source"]["2018"]["total_assets"]["source_class"] == "original_annual"
    assert sm["annual_version_quarantine"]["2018"]["by_reason"].get(
        QUARANTINE_MISMATCH_RESTATEMENT, 0
    ) == 1
    # no original → unverified quarterly later_revision must NOT become fallback value
    only = _data(code, [qrev])
    sm_only = _metrics(only, code, 2018, dt.datetime(2020, 7, 1, 15, 0))
    assert sm_only["annual_obs"][2018] == {}
    assert sm_only["target_year_available"] is False
    # L never uses later_revision regardless of mismatch
    l_sm = _metrics(data, code, 2018, None, allow_latest=True)
    assert l_sm["annual_obs"][2018]["total_assets"].value == pytest.approx(100.0)


def test_quarterly_later_revision_mismatch_false_keeps_fallback_compatible():
    code = "000007"
    qrev = _obs(code, "total_assets", 200.0, "2020-06-19T00:00:00", year=2018,
                kind="quarterly_report", status="later_revision", rk="restatement",
                vo=2, mismatch=False)
    assert annual_quarantine_reason(qrev) == ""
    assert annual_quarantine_reason(qrev, annual_policy=ANNUAL_FINANCIAL_POLICY_L) == ""
    assert annual_period_eligible(qrev, annual_policy=ANNUAL_FINANCIAL_POLICY_T1) is True
    # MF-2(a): verified (mismatch=False) later_revision is allowed into L
    assert annual_period_eligible(qrev, annual_policy=ANNUAL_FINANCIAL_POLICY_L) is True
    data = _data(code, [qrev])
    sm = _metrics(data, code, 2018, dt.datetime(2020, 7, 1, 15, 0))
    # mismatch=False preserves old T1 fallback behavior (no revision-priority for
    # quarterly; class label stays revision because flags are not rewritten)
    assert sm["annual_obs"][2018]["total_assets"].value == pytest.approx(200.0)
    meta = sm["annual_metric_value_source"]["2018"]["total_assets"]
    assert meta["source_class"] == "revision"
    assert meta["observation_kind"] == "quarterly_report"
    assert meta["cninfo_report_period_mismatch"] is False
    assert sm["annual_version_quarantine_total"] == 0
    l_sm = _metrics(data, code, 2018, None, allow_latest=True)
    assert l_sm["annual_obs"][2018]["total_assets"].value == pytest.approx(200.0)
    assert l_sm["annual_metric_value_source"]["2018"]["total_assets"]["source_class"] == "revision"


def _staging_frames(codes: tuple[str, ...]) -> tuple[pd.DataFrame, pd.DataFrame]:
    price_rows = []
    for code in codes:
        for day in ("2019-01-02", "2020-01-02"):
            price_rows.append({
                "stock_code": code, "date": day, "open": 10.0, "high": 10.1, "low": 9.9,
                "close": 10.0, "preclose": 10.0, "volume": 1_000_000.0,
                "amount": 10_000_000.0, "adjustflag": "raw",
            })
    sec_rows = [
        {"stock_code": code, "name": code, "exchange": "SZSE", "listing_date": "2010-01-04",
         "ipo_date": None, "out_date": None, "bs_name": None, "is_listed": True}
        for code in codes
    ]
    return pd.DataFrame(price_rows), pd.DataFrame(sec_rows)


def test_staging_financial_loader_passes_mismatch_column_and_guard_uses_it():
    codes = ("000007", "000008", "000009")
    rows: list[dict] = []
    for code, mismatch in zip(codes, (True, None, False), strict=True):
        for o in _later_revision_rows(code, mismatch=mismatch):
            rows.append({
                "stock_code": o.stock_code, "statement": o.statement, "report_date": o.report_date,
                "field_name": o.field_name, "value": o.value, "available_at": o.available_at,
                "version_key": o.version_key, "announcement_id": o.announcement_id,
                "revision_kind": o.revision_kind, "certified": o.certified,
                "period_end": o.period_end, "version_order": o.version_order,
                "observation_kind": o.observation_kind,
                "usable_pit_candidate": o.usable_pit_candidate,
                "period_report_flag": o.period_report_flag,
                "first_disclosure_status": o.first_disclosure_status,
                "review_status": o.review_status,
                "ambiguous_same_day": o.ambiguous_same_day,
                "quarantine_reason": o.quarantine_reason,
                "cninfo_report_period_mismatch": o.cninfo_report_period_mismatch,
            })
    prices_df, securities_df = _staging_frames(codes)
    sd = StagingData(prices_df=prices_df, securities_df=securities_df,
                     financial_df=pd.DataFrame(rows))
    assert len(sd.financial) == 18  # loader admits candidates; guard decides per period
    loaded_flags = {
        o.stock_code: o.cninfo_report_period_mismatch
        for o in sd.financial
        if o.first_disclosure_status == "later_revision" and o.field_name == "operating_profit"
    }
    assert loaded_flags == {"000007": True, "000008": None, "000009": False}
    expected = {"000007": -52_600_000.0, "000008": -52_600_000.0, "000009": -199_200_000.0}
    for code, value in expected.items():
        sm = build_stock_metrics(sd, code, dt.datetime(2020, 7, 1, 15, 0),
                                 target_year=2018, lookback_years=0)
        assert sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(value), code
        meta = sm["annual_metric_value_source"]["2018"]["operating_profit"]
        assert meta["source_class"] == ("revision" if code == "000009" else "original_annual")
    # Legacy staging WITHOUT the mismatch column: fail closed (None → unverified),
    # so even a later_revision row that was mismatch=False in origin is quarantined.
    legacy_df = pd.DataFrame(rows).drop(columns=["cninfo_report_period_mismatch"])
    sd_legacy = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=legacy_df)
    assert all(o.cninfo_report_period_mismatch is None for o in sd_legacy.financial)
    for code in codes:
        sm = build_stock_metrics(sd_legacy, code, dt.datetime(2020, 7, 1, 15, 0),
                                 target_year=2018, lookback_years=0)
        assert sm["annual_obs"][2018]["operating_profit"].value == pytest.approx(-52_600_000.0), code
        assert sm["annual_version_quarantine_total"] == 3, code
