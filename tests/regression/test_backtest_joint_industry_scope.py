"""Opt-in uncertified industry scope for mixed industry.*/stock.* research screens:
default path stays PIT fail-closed; opt-in uses the mode A as-of panel; verdict
cap / audit / warning / reason codes; missing industry metric never enters A.

Research approximation only; see reports/216 and the joint-screen definition note.
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from app.core.backtest import SyntheticBacktestData, classify_universe, run_backtest
from app.core.backtest.rules import evaluate_conditions, normalize_rule
from tests.regression.test_backtest_event_study import _defn as _wf_defn
from tests.regression.test_backtest_pit_panel import make_fixture

ELIGIBLE = {"include_st": False, "include_suspended": False, "min_listing_years": 1}
INDUSTRY_ONLY_RULE = {
    "name": "industry_only",
    "match": "all",
    "conditions": [
        {"field": "industry.roic_nopat_median_5y", "op": ">=", "value": 0.0},
        {"field": "industry.profit_growth_volatility", "op": "<=", "value": 1.0},
        {"field": "industry.leader_top3_stability", "op": ">=", "value": 0.0},
        {"field": "industry.fcf_to_net_profit", "op": ">=", "value": 0.0},
    ],
    "eligible": ELIGIBLE,
}
JOINT_TEST_RULE = {
    "name": "joint_test",
    "match": "all",
    "conditions": [
        {"field": "industry.roic_nopat_median_5y", "op": ">=", "value": 0.10},
        {"field": "industry.profit_growth_volatility", "op": "<=", "value": 0.15},
        {"field": "industry.leader_top3_stability", "op": ">=", "value": 0.66},
        {"field": "industry.fcf_to_net_profit", "op": ">=", "value": 0.80},
        {"field": "stock.roe", "op": ">=", "value": 0.20},
        {"field": "stock.ocf_to_net_profit", "op": ">=", "value": 0.8},
        {"field": "stock.debt_ratio", "op": "<=", "value": 0.6},
        {"field": "stock.net_margin", "op": ">=", "value": 0.09},
    ],
    "eligible": ELIGIBLE,
}
MISSING_METRIC_RULE = {
    "name": "missing_industry_metric",
    "match": "all",
    "conditions": [
        {"field": "industry.leader_top3_stability", "op": ">=", "value": 0.0},
        {"field": "stock.roe", "op": ">=", "value": 0.0},
    ],
    "eligible": ELIGIBLE,
}
STOCK_ONLY_RULE = {
    "name": "stock_only",
    "match": "all",
    "conditions": [{"field": "stock.roic_nopat", "op": ">=", "value": 0.05}],
    "eligible": ELIGIBLE,
}


def _uncertified_fixture() -> SyntheticBacktestData:
    """Synthetic fixture with all industry labels uncertified (certified=False)."""
    base = make_fixture()
    payload = base.snapshot_payload()
    return SyntheticBacktestData(
        calendar=payload["trading_dates"],
        securities=payload["securities"],
        prices=payload["prices"],
        corporate_actions=payload["corporate_actions"],
        terminals=payload["terminals"],
        financial=payload["financial_observations"],
        industry=[
            dataclasses.replace(o, certified=False) for o in payload["industry_observations"]
        ],
        shares=payload["share_observations"],
        benchmarks=payload["benchmarks"],
    )


def _groups(res: dict) -> dict[str, str]:
    return {e["stock_code"]: e["group"] for e in res["entries"]}


def test_default_mode_with_industry_conditions_fails_closed_to_u():
    data = _uncertified_fixture()
    res = classify_universe(data, dt.date(2019, 5, 1), rule=INDUSTRY_ONLY_RULE)
    assert res["panel_summary"]["mode"] == "P"
    assert res["panel_summary"]["backtest_eligible"] is True
    assert res["counts"]["A"] == 0 and res["counts"]["B"] == 0
    assert res["counts"]["U"] == 6
    assert all(e["group"] == "U" for e in res["entries"])
    assert all("missing_or_uncertified_industry" in e["reasons"][0] for e in res["entries"])
    assert "industry_scope_mode" not in res
    assert "uncertified_industry_research_only" not in res

    # Mixed rule also cannot silently enter A in default mode.
    mixed = classify_universe(data, dt.date(2019, 5, 1), rule=JOINT_TEST_RULE)
    assert mixed["counts"]["A"] == 0
    assert mixed["panel_summary"]["mode"] == "P"


def test_opt_in_scope_evaluates_mixed_industry_and_stock_conditions():
    data = _uncertified_fixture()
    res = classify_universe(
        data, dt.date(2019, 5, 1), rule=JOINT_TEST_RULE,
        allow_uncertified_industry_scope=True,
    )
    assert _groups(res) == {
        "S1": "A", "S2": "B", "S3": "B", "S4": "B", "S5": "B", "S6": "B",
    }
    assert res["counts"]["A"] == 1 and res["counts"]["B"] == 5 and res["counts"]["U"] == 0
    assert res["panel_summary"]["mode"] == "A"
    assert res["panel_summary"]["backtest_eligible"] is False
    assert res["industry_scope_mode"] == "asof_uncertified_research"
    assert res["uncertified_industry_research_only"] is True
    s1 = next(e for e in res["entries"] if e["stock_code"] == "S1")
    assert s1["industry_code"] == "C1" and s1["industry_missing"] is False
    assert all(m["result"] == "true" for m in s1["matched_conditions"])
    assert any(c["field"].startswith("industry.") for c in s1["matched_conditions"])
    assert any(c["field"].startswith("stock.") for c in s1["matched_conditions"])
    # Industry actual values came from the mode A as-of panel (C1).
    ind_actual = {
        c["field"]: c["actual"] for c in s1["matched_conditions"]
        if c["field"].startswith("industry.") and c["result"] == "true"
    }
    assert ind_actual["industry.leader_top3_stability"] == 1.0
    assert ind_actual["industry.roic_nopat_median_5y"] == pytest.approx(0.14)
    assert ind_actual["industry.profit_growth_volatility"] < 0.15
    assert ind_actual["industry.fcf_to_net_profit"] == pytest.approx(0.875)


def test_opt_in_scope_never_certified_and_audit_warns_research_only():
    data = make_fixture()
    base = run_backtest(_wf_defn(research={"run_ablation": False}), data)
    assert base["verdict"] == "CERTIFIED"
    assert base["audit"]["pit_only"] is True and base["audit"]["backtest_eligible"] is True
    assert "industry_scope_mode" not in base["audit"]
    assert "industry_scope_mode" not in base["payload"]["audit"]
    assert "UNCERTIFIED_INDUSTRY_MEMBERSHIP_RESEARCH_ONLY" not in base["payload"]["warnings"]
    assert "uncertified_industry_panel_research_only" not in base["payload"]["reason_codes"]

    # Same fixture/rule/walk-forward would be CERTIFIED by the default PIT path;
    # the opt-in research scope forces PARTIAL and can never claim OOS.
    relaxed = run_backtest(
        _wf_defn(research={
            "run_ablation": False, "allow_uncertified_industry_scope": True,
        }),
        data,
    )
    payload = relaxed["payload"]
    assert base["payload"]["overall_verdict"] == "CERTIFIED"
    assert relaxed["verdict"] == "PARTIAL"
    assert relaxed["verdict"] != "CERTIFIED"
    assert payload["overall_verdict"] == "PARTIAL"
    scope = payload["uncertified_industry_scope"]
    assert scope["mode"] == "asof_uncertified_research"
    assert scope["backtest_eligible"] is False
    assert scope["pit_certified"] is False
    assert scope["verdict_cap"] == "PARTIAL"
    assert scope["roll_forward_claim"] is False
    assert scope["oos_claim"] is False
    assert scope["alpha_claim"] is False
    for cohort in payload["cohorts"]:
        assert cohort["verdict"] == "PARTIAL"
        assert cohort["verdict"] != "CERTIFIED"
        assert "uncertified_industry_panel_research_only" in cohort["reason_codes"]
        assert "UNCERTIFIED_INDUSTRY_MEMBERSHIP_RESEARCH_ONLY" in cohort["warnings"]
        assert cohort["industry_scope_mode"] == "asof_uncertified_research"
    assert "uncertified_industry_panel_research_only" in payload["reason_codes"]
    assert "uncertified_industry_panel_research_only" in relaxed["reason_codes"]
    assert "UNCERTIFIED_INDUSTRY_MEMBERSHIP_RESEARCH_ONLY" in payload["warnings"]
    assert payload["oos_summary"]["available"] is False
    assert payload["oos_summary"]["claimable"] is False
    assert payload["audit"]["oos_claimable"] is False
    for audit in (payload["audit"], relaxed["audit"]):
        assert audit["pit_only"] is False
        assert audit["backtest_eligible"] is False
        assert audit["latest_restated_used"] is False
        assert audit["industry_scope_mode"] == "asof_uncertified_research"


def test_opt_in_scope_missing_industry_metric_is_fail_closed_not_a():
    data = _uncertified_fixture()
    res = classify_universe(
        data, dt.date(2019, 5, 1), rule=MISSING_METRIC_RULE,
        allow_uncertified_industry_scope=True,
    )
    groups = _groups(res)
    # C1 has leader_top3_stability=1.0 -> A; K1/J1 have it null -> U, never A.
    assert groups == {"S1": "A", "S2": "A", "S3": "A", "S4": "U", "S5": "U", "S6": "U"}
    assert res["counts"]["A"] == 3 and res["counts"]["U"] == 3
    for code in ("S4", "S5", "S6"):
        e = next(x for x in res["entries"] if x["stock_code"] == code)
        assert e["group"] == "U"
        assert any("industry.leader_top3_stability" in r for r in e["reasons"])
    # Default mode on the same rule: all U with missing_or_uncertified_industry.
    default = classify_universe(data, dt.date(2019, 5, 1), rule=MISSING_METRIC_RULE)
    assert default["counts"]["A"] == 0 and default["counts"]["U"] == 6


def test_opt_in_flag_without_industry_conditions_keeps_pit_path():
    data = make_fixture()
    run = run_backtest(
        _wf_defn(
            rule=STOCK_ONLY_RULE, walk_forward=None, rule_selected_on=None,
            rule_selection=None,
            research={"run_ablation": False, "allow_uncertified_industry_scope": True},
        ),
        data,
    )
    payload = run["payload"]
    # No industry.* condition: flag has no effect, PIT P path and audit stay intact.
    assert run["verdict"] == "PARTIAL"  # only because walk_forward is None
    assert payload["audit"]["pit_only"] is True
    assert payload["audit"]["latest_restated_used"] is False
    assert "industry_scope_mode" not in payload["audit"]
    assert "uncertified_industry_scope" not in payload
    assert "uncertified_industry_panel_research_only" not in payload["reason_codes"]
    assert "UNCERTIFIED_INDUSTRY_MEMBERSHIP_RESEARCH_ONLY" not in payload["warnings"]
    assert run["audit"]["pit_only"] is True and run["audit"]["backtest_eligible"] is True
    assert payload["cohorts"][0]["A"]["n"] + payload["cohorts"][0]["B"]["n"] == 6


def test_leader_stability_threshold_accepts_two_of_three_leaders() -> None:
    """B-MF1：>=0.66 应放行 2/3（0.666…）、拒绝 1/3；旧阈值 0.67 会把 2/3 误排除。"""
    rule = normalize_rule({
        "name": "leader_threshold_boundary", "match": "all",
        "conditions": [{"field": "industry.leader_top3_stability", "op": ">=", "value": 0.66}],
        "eligible": ELIGIBLE,
    })
    group_two, details_two, reasons_two = evaluate_conditions(
        rule["conditions"], rule["match"], {"leader_top3_stability": 2 / 3}, None
    )
    assert group_two == "A" and reasons_two == []
    assert details_two[0]["actual"] == pytest.approx(2 / 3)
    group_one, _, _ = evaluate_conditions(
        rule["conditions"], rule["match"], {"leader_top3_stability": 1 / 3}, None
    )
    assert group_one == "B"
