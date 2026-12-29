"""Event-study opt-in transaction costs: default-off invariance, entry-level net
returns, stamp-duty effective-date switch, U/unprovable not costed, aggregate
net metrics, and hand-calculated formula checks.

Research approximation; see reports/214 §5/§10 and the *_costs definition note.
"""

from __future__ import annotations

import datetime as dt

import pytest

import tests.regression.test_backtest_pit_panel as pit_panel_module
from app.core.backtest import (
    BacktestError,
    SyntheticBacktestData,
    business_days,
    run_backtest,
    run_event_study,
)
from app.core.backtest.contracts import median
from app.core.backtest.event_study import (
    net_return_after_costs,
    normalize_transaction_costs,
    transaction_cost_rates,
)
from tests.regression.test_backtest_pit_panel import CODES, _fin_series, make_fixture

ELIGIBLE = {"include_st": False, "include_suspended": False, "min_listing_years": 1}
STOCK_RULE = {
    "name": "stock_only",
    "match": "all",
    "conditions": [{"field": "stock.roic_nopat", "op": ">=", "value": 0.08}],
    "eligible": ELIGIBLE,
}
COSTS = {
    "commission_rate": 0.00025,
    "transfer_fee_rate": 0.00001,
    "slippage_bps": 5.0,
    "stamp_duty_sell_schedule": [
        {"effective_from": "2016-01-01", "rate": 0.001},
        {"effective_from": "2023-08-28", "rate": 0.0005},
    ],
}


def _defn(**overrides):
    base = {
        "mode": "research_ab",
        "name": "cost_test",
        "rule": STOCK_RULE,
        "formation": {
            "frequency": "annual", "start": "2019-01-01", "end": "2019-12-31",
            "holding_days": 40,
        },
        "benchmark_id": "BM",
        "good_outcome": {"kind": "beat_benchmark"},
        "thresholds": {
            "min_A": 2, "min_B": 2, "max_u_ratio": 0.05, "max_unprovable_ratio": 0.05,
        },
        "walk_forward": None,
    }
    base.update(overrides)
    return base


def _cost_run(**fixture_kwargs):
    data = make_fixture(**fixture_kwargs)
    run = run_backtest(_defn(execution={"transaction_costs": COSTS}), data)
    return run, data


def test_costs_default_off_matches_legacy_call_and_adds_no_cost_keys():
    data = make_fixture()
    run = run_backtest(_defn(), data)
    legacy = run_event_study(
        data, rule=STOCK_RULE, formation_dates=["2019-05-01"], holding_days=40,
        benchmark_id="BM", good_outcome={"kind": "beat_benchmark"},
        min_A=2, min_B=2, max_u_ratio=0.05, max_unprovable_ratio=0.05,
    )
    # Default (no transaction_costs key) must be byte-identical to the legacy
    # run_event_study payload: no new keys, no cost warnings, no net fields.
    assert run["payload"] == legacy
    assert "costs" not in run["payload"]
    assert "transaction_costs_applied" not in run["payload"]["audit"]
    assert not any(w.startswith("TRANSACTION_COSTS_APPLIED") for w in run["payload"]["warnings"])
    assert all("net_return" not in e and "cost_rates" not in e for e in legacy["cohorts"][0]["entries"])
    assert "median_return_A_net" not in legacy["cohorts"][0]["metrics"]
    assert "median_return_A_net_median" not in legacy["aggregate"]

    # Explicit transaction_costs=None is also OFF with the same payload.
    explicit_none = run_backtest(
        _defn(execution={"transaction_costs": None}), data,
    )
    assert explicit_none["payload"] == legacy


def test_enabled_net_return_formula_rates_and_gross_keys_unchanged():
    run, _ = _cost_run()
    payload = run["payload"]
    costs = payload["costs"]
    assert costs["enabled"] is True
    assert costs["min_commission_modeled"] is False
    assert costs["buy_rate"] == pytest.approx(0.00025 + 0.00001 + 0.0005)
    assert payload["audit"]["transaction_costs_applied"] is True
    assert run["audit"]["transaction_costs_applied"] is True
    assert any(w.startswith("TRANSACTION_COSTS_APPLIED:") for w in payload["warnings"])
    assert all(
        any(w.startswith("TRANSACTION_COSTS_APPLIED:") for w in c["warnings"])
        for c in payload["cohorts"]
    )
    cohort = payload["cohorts"][0]
    assert cohort["counts"]["A"] == 3 and cohort["counts"]["B"] == 3
    provable = [e for e in cohort["entries"] if e["return_status"] == "PROVABLE"]
    assert len(provable) == 6
    for e in provable:
        rates = e["cost_rates"]
        assert rates["buy_rate"] == pytest.approx(0.00076)
        assert rates["sell_rate"] == pytest.approx(0.00176)
        assert rates["stamp_duty_sell_rate"] == pytest.approx(0.001)
        assert rates["buy_stamp_duty_rate"] == 0.0
        expected = (1 + e["gross_return"]) * (1 - 0.00076) * (1 - 0.00176) - 1
        assert e["net_return"] == pytest.approx(expected, abs=1e-12)
        assert e["net_return"] == pytest.approx(
            net_return_after_costs(e["gross_return"], rates), abs=1e-12
        )
        assert e["net_return"] < e["gross_return"]
        # good_outcome (beat_benchmark) uses net_return when costs are enabled;
        # the benchmark itself stays gross total return (conservative).
        assert e["benchmark_basis"] == "total_return_index"
        assert e["good_outcome"] == (e["net_return"] > e["benchmark_return"])

    gross_a = sorted(
        e["gross_return"] for e in cohort["entries"]
        if e["group"] == "A" and e["return_status"] == "PROVABLE"
    )
    net_a = sorted(
        e["net_return"] for e in cohort["entries"]
        if e["group"] == "A" and e["return_status"] == "PROVABLE"
    )
    assert gross_a and len(gross_a) == len(net_a)
    # Original keys keep their gross meaning.
    assert cohort["A"]["median_return"] == pytest.approx(median(gross_a))
    assert cohort["metrics"]["median_return_A"] == pytest.approx(median(gross_a))
    assert cohort["metrics"]["median_return_A_net"] == pytest.approx(median(net_a))
    assert cohort["A"]["median_return_net"] == pytest.approx(median(net_a))
    assert cohort["metrics"]["median_return_A_net"] < cohort["metrics"]["median_return_A"]
    # Density uses good_outcome (net-based when costs are on), as before.
    assert cohort["A"]["good_true_n"] == sum(
        1 for e in cohort["entries"]
        if e["group"] == "A" and e["return_status"] == "PROVABLE" and e["good_outcome"] is True
    )
    assert cohort["metrics"]["density_A"] == pytest.approx(
        cohort["A"]["good_true_n"] / cohort["A"]["good_evaluable_n"]
    )
    # Aggregate adds net medians only when enabled; gross medians unchanged.
    agg = payload["aggregate"]
    assert agg["median_return_A_median"] == pytest.approx(cohort["metrics"]["median_return_A"])
    assert agg["median_return_A_net_median"] == pytest.approx(cohort["metrics"]["median_return_A_net"])
    assert agg["median_return_B_net_median"] == pytest.approx(cohort["metrics"]["median_return_B_net"])
    for key in (
        "mean_return_A_net_median", "positive_ratio_A_net_median", "halved_ratio_B_net_median",
        "windows_A_median_net_better", "windows_A_median_net_comparable",
    ):
        assert key in agg
    assert "returns_net" not in cohort["A"] and "returns" not in cohort["A"]


def _late_fixture():
    """Extend the synthetic fixture through 2024 so exits can cross 2023-08-28."""
    extended = business_days(dt.date(2018, 1, 2), dt.date(2024, 12, 31))
    old = pit_panel_module.CAL
    pit_panel_module.CAL = extended
    try:
        base = pit_panel_module.make_fixture()
    finally:
        pit_panel_module.CAL = old
    payload = base.snapshot_payload()
    financial = list(payload["financial_observations"])
    for code in CODES:
        financial.extend(_fin_series(code, 2022))
    return SyntheticBacktestData(
        calendar=payload["trading_dates"],
        securities=payload["securities"],
        prices=payload["prices"],
        corporate_actions=payload["corporate_actions"],
        terminals=payload["terminals"],
        financial=financial,
        industry=payload["industry_observations"],
        shares=payload["share_observations"],
        benchmarks=payload["benchmarks"],
    )


def test_stamp_duty_switch_by_sell_date():
    data = _late_fixture()
    payload = run_event_study(
        data, rule=STOCK_RULE, formation_dates=["2023-08-24", "2023-08-25"],
        holding_days=1, benchmark_id="BM", transaction_costs=COSTS,
        min_A=2, min_B=2, max_u_ratio=0.05, max_unprovable_ratio=0.05,
    )
    c_pre, c_post = payload["cohorts"]
    assert c_pre["formation_date"] == "2023-08-24"
    assert c_post["formation_date"] == "2023-08-25"
    pre = [e for e in c_pre["entries"] if e["return_status"] == "PROVABLE"]
    post = [e for e in c_post["entries"] if e["return_status"] == "PROVABLE"]
    assert pre and post
    # 2023-08-25 sells before the cut; entry deferral moves the 8/25 formation's
    # entry to Monday 8/28, which sells on/after the cut.
    assert all(e["exit_date"] == "2023-08-25" for e in pre)
    assert all(e["exit_date"] == "2023-08-28" for e in post)
    assert all(e["cost_rates"]["stamp_duty_sell_rate"] == pytest.approx(0.001) for e in pre)
    assert all(e["cost_rates"]["sell_rate"] == pytest.approx(0.00176) for e in pre)
    assert all(e["cost_rates"]["stamp_duty_sell_rate"] == pytest.approx(0.0005) for e in post)
    assert all(e["cost_rates"]["sell_rate"] == pytest.approx(0.00126) for e in post)
    assert all(e["cost_rates"]["buy_rate"] == pytest.approx(0.00076) for e in pre + post)
    for e in pre + post:
        rates = e["cost_rates"]
        expected = (1 + e["gross_return"]) * (1 - rates["buy_rate"]) * (1 - rates["sell_rate"]) - 1
        assert e["net_return"] == pytest.approx(expected, abs=1e-12)


def test_stamp_duty_schedule_boundaries_flat_config_and_validation():
    costs = normalize_transaction_costs(COSTS)
    assert costs is not None
    assert transaction_cost_rates(costs, dt.date(2023, 8, 27))["stamp_duty_sell_rate"] == pytest.approx(0.001)
    assert transaction_cost_rates(costs, dt.date(2023, 8, 28))["stamp_duty_sell_rate"] == pytest.approx(0.0005)
    with pytest.raises(BacktestError):
        transaction_cost_rates(costs, dt.date(2015, 12, 31))  # no schedule entry yet -> fail closed
    # Re-normalizing an already-normalized model is idempotent (ablation passes it down).
    assert normalize_transaction_costs(costs) == costs

    flat_spec = {
        "commission_rate": 0.00025, "transfer_fee_rate": 0.00001,
        "slippage_bps": 5.0, "stamp_duty_sell": 0.001,
    }
    flat = normalize_transaction_costs(flat_spec)
    assert flat["stamp_duty_sell_schedule"] == []
    assert transaction_cost_rates(flat, dt.date(2030, 1, 1))["sell_rate"] == pytest.approx(0.00176)
    assert normalize_transaction_costs(flat) == flat

    bad_specs = (
        {"commission_rate": 0.00025},  # missing transfer/slippage/stamp
        {**COSTS, "commission_rate": -0.001},
        {**COSTS, "stamp_duty_sell": 0.001},  # both schedule and flat
        {"commission_rate": 0.00025, "transfer_fee_rate": 0.00001, "slippage_bps": 5.0},
        {"commission_rate": 0.00025, "transfer_fee_rate": 0.00001, "slippage_bps": 5.0,
         "stamp_duty_sell_schedule": []},
        {**COSTS, "stamp_duty_sell_schedule": [{"rate": 0.001}]},
        {**COSTS, "stamp_duty_sell_schedule": [
            {"effective_from": "2016-01-01", "rate": 0.001},
            {"effective_from": "2016-01-01", "rate": 0.0005},
        ]},
    )
    for bad in bad_specs:
        with pytest.raises(BacktestError):
            normalize_transaction_costs(bad)
    assert normalize_transaction_costs(None) is None
    assert normalize_transaction_costs({}) is None
    with pytest.raises(BacktestError):
        normalize_transaction_costs("not-a-dict")


def test_u_and_unprovable_entries_are_not_costed():
    # Missing stock financials: S1 goes to U; U is not evaluated and not costed.
    run_u, _ = _cost_run(missing_stock_fin=("S1", 2018))
    c_u = run_u["payload"]["cohorts"][0]
    assert c_u["counts"]["U"] == 1
    assert c_u["counts"]["A"] == 2 and c_u["counts"]["B"] == 3
    assert c_u["U"] == [{"stock_code": "S1", "reasons": ["stock.roic_nopat:missing_or_unavailable"]}]
    assert all(e["stock_code"] != "S1" for e in c_u["entries"])
    assert all("net_return" not in u and "cost_rates" not in u for u in c_u["U"])
    # Default (costs off) has the same partition: U entries never become A/B.
    data = make_fixture(missing_stock_fin=("S1", 2018))
    plain = run_backtest(_defn(), data)["payload"]["cohorts"][0]
    assert plain["counts"] == c_u["counts"] and plain["U"] == c_u["U"]

    # Unsettled delisting during hold: S5 entry stays UNPROVABLE and is not costed.
    run_d, _ = _cost_run(delisting=("S5", dt.date(2019, 6, 14), False))
    c_d = run_d["payload"]["cohorts"][0]
    s5 = next(e for e in c_d["entries"] if e["stock_code"] == "S5")
    assert s5["group"] == "B" and s5["return_status"] == "UNPROVABLE"
    assert s5["return_reason"] == "delist_settlement_missing"
    assert s5["gross_return"] is None
    assert s5["net_return"] is None and s5["cost_rates"] is None
    # Other provable entries in the same cohort are still costed normally.
    assert any(e["return_status"] == "PROVABLE" and e["net_return"] is not None for e in c_d["entries"])
