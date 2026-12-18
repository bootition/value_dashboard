"""Opt-in Baostock-original-derived annual metric supplement.

Supplement fills only metrics still missing after Alpha annual selection for
the target year; never overwrites Alpha values; requires available_at <= cutoff;
changes the snapshot hash and is exposed in audit/warnings/source totals.
"""
from __future__ import annotations

import datetime as dt

from app.core.backtest import SyntheticBacktestData, run_backtest
from app.core.backtest.contracts import stable_hash
from app.core.backtest.event_study import classify_universe
from app.core.backtest.fundamentals import build_stock_metrics
from tests.regression.test_backtest_pit_panel import make_fixture


def _with_supplement(base, rows):
    payload = base.snapshot_payload()
    return SyntheticBacktestData(
        calendar=base.trading_dates(),
        securities=payload["securities"],
        prices=payload["prices"],
        corporate_actions=payload["corporate_actions"],
        terminals=payload["terminals"],
        financial=payload["financial_observations"],
        industry=payload["industry_observations"],
        shares=payload["share_observations"],
        benchmarks=payload["benchmarks"],
        annual_metric_supplement=rows,
    )


def _supp(code, year, **overrides):
    rec = {
        "stock_code": code, "target_year": year,
        "pub_date": f"{year + 1}-04-21", "available_at": f"{year + 1}-04-22T00:00:00",
        "roe": 0.20, "ocf_to_net_profit": 1.20, "debt_ratio": 0.30, "net_margin": 0.15,
        "parent_np_est": 100.0, "ocf_est": 120.0, "revenue_est": 600.0,
        "source": "baostock_original_derived_v1", "derivation_version": "v1",
    }
    rec.update(overrides)
    return rec


def test_supplement_fills_only_missing_metrics_respects_cutoff_and_never_overwrites():
    base = make_fixture(missing_stock_fin=("S2", 2019))
    rows = [
        _supp("S2", 2019, roe=0.18, ocf_to_net_profit=1.2, debt_ratio=0.3, net_margin=0.15),
        # S1 has complete Alpha metrics; absurd supplement values must be ignored
        _supp("S1", 2019, roe=0.0001, ocf_to_net_profit=9.0, debt_ratio=0.99, net_margin=0.001),
    ]
    data = _with_supplement(base, rows)
    assert data.snapshot_hash() == stable_hash(data.snapshot_payload())
    assert data.snapshot_hash() != base.snapshot_hash()
    assert data.snapshot_manifest()["counts"]["annual_metric_supplement"] == 2
    assert data.annual_metric_supplement_manifest()["present"] is True
    assert "annual_metric_supplement" in data.snapshot_payload()
    assert "annual_metric_supplement" not in base.snapshot_payload()

    cutoff = dt.datetime(2020, 5, 1, 15, 0)
    before = build_stock_metrics(base, "S2", cutoff, target_year=2019)
    after = build_stock_metrics(data, "S2", cutoff, target_year=2019)
    keys = ("roe", "ocf_to_net_profit", "debt_ratio", "net_margin")
    assert all(before["metrics"][k] is None for k in keys)
    assert {k: after["metrics"][k] for k in keys} == {
        "roe": 0.18, "ocf_to_net_profit": 1.2, "debt_ratio": 0.3, "net_margin": 0.15,
    }
    assert after["supplement_metrics_used"] == {"2019": sorted(keys)}
    assert after["annual_metric_supplement_policy"] == "baostock_original_derived_v1"
    assert set(after["annual_metric_value_source_classes"]["2019"][k] for k in keys) == {
        "baostock_original_derived"
    }
    # available_at=2020-04-22T00:00 > cutoff 2020-04-21T15:00 → not yet usable
    early = build_stock_metrics(data, "S2", dt.datetime(2020, 4, 21, 15, 0), target_year=2019)
    assert early["metrics"]["roe"] is None
    assert early["supplement_metrics_used"] == {}

    # S1: Alpha values win; no supplement source class for S1 roe.
    s1_before = build_stock_metrics(base, "S1", cutoff, target_year=2019)
    s1_after = build_stock_metrics(data, "S1", cutoff, target_year=2019)
    assert s1_after["metrics"]["roe"] == s1_before["metrics"]["roe"]
    assert s1_after["supplement_metrics_used"] == {}
    assert s1_after["annual_metric_value_source_classes"]["2019"]["parent_net_profit"] == "original_annual"
    assert "baostock_original_derived" not in s1_after["annual_metric_value_source_classes"]["2019"].values()


def test_classify_and_run_apply_supplement_with_audit_warning_and_source_totals():
    base = make_fixture(missing_stock_fin=("S2", 2019))
    data = _with_supplement(base, [_supp("S2", 2019)])
    rule = {
        "name": "supp_test", "match": "all",
        "conditions": [{"field": "stock.roe", "op": ">=", "value": 0.10}],
        "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1},
    }
    c0 = classify_universe(base, dt.date(2020, 5, 1), rule=rule)
    c1 = classify_universe(data, dt.date(2020, 5, 1), rule=rule)
    assert c0["counts"]["U"] == 1 and c1["counts"]["U"] == 0
    assert next(e["group"] for e in c1["entries"] if e["stock_code"] == "S2") == "A"
    assert "baostock_original_derived" in c1["annual_metric_value_policy"]
    assert "baostock_original_derived" not in c0["annual_metric_value_policy"]

    defn = {
        "mode": "research_ab", "rule": rule, "benchmark_id": "BM",
        "good_outcome": {"kind": "beat_benchmark"},
        "formation": {"frequency": "annual", "start": "2020-01-01", "end": "2020-12-31", "holding_days": 40},
        "thresholds": {"min_A": 1, "min_B": 1, "max_u_ratio": 0.05, "max_unprovable_ratio": 0.05},
        "research": {"run_ablation": False},
    }
    run = run_backtest(defn, data)
    payload = run["payload"]
    assert payload["cohorts"][0]["counts"]["U"] == 0
    assert "ANNUAL_METRIC_SUPPLEMENT_DERIVED_BAOSTOCK" in payload["warnings"]
    audit = payload["audit"]
    assert audit["annual_metric_supplement"]["present"] is True
    assert audit["annual_metric_supplement"]["never_overwrites_alpha"] is True
    assert "baostock_original_derived" in audit["annual_metric_value_source_totals"]
    assert audit["annual_metric_value_source_totals"]["baostock_original_derived"] == 4
    assert "baostock_original_derived" in payload["cohorts"][0]["annual_metric_value_policy"]


def test_supplement_never_fills_lookback_year_metrics():
    """Only target_year may be filled; a supplement row for a lookback year is ignored."""
    base = make_fixture(missing_stock_fin=("S2", 2018))
    data = _with_supplement(base, [_supp("S2", 2018, roe=0.25)])
    cutoff = dt.datetime(2020, 5, 1, 15, 0)
    sm = build_stock_metrics(data, "S2", cutoff, target_year=2019)
    assert sm["supplement_metrics_used"] == {}
    assert sm["years"]["2018"]["metrics"]["roe"] is None
    # 2019 raw metrics are still evaluated; ROE fails only because prior-year
    # parent equity is missing (the 2018 supplement row must not be used).
    assert sm["metrics"]["roe"] is None


def test_action_overlay_manifest_is_exposed_in_audit_and_warnings():
    base = make_fixture()
    overlay = {
        "source": "CNINFO权益分派实施公告 via AkShare",
        "actions_sha256": "abc", "overrides": 2, "same": 1, "override": 1,
    }
    base.staging_sources = {"actions_official_overlay": overlay}
    rule = {
        "name": "overlay_test", "match": "all",
        "conditions": [{"field": "stock.roe", "op": ">=", "value": 0.10}],
        "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1},
    }
    defn = {
        "mode": "research_ab", "rule": rule, "benchmark_id": "BM",
        "good_outcome": {"kind": "beat_benchmark"},
        "formation": {"frequency": "annual", "start": "2020-01-01", "end": "2020-12-31", "holding_days": 40},
        "thresholds": {"min_A": 1, "min_B": 1, "max_u_ratio": 0.05, "max_unprovable_ratio": 0.05},
        "research": {"run_ablation": False},
    }
    run = run_backtest(defn, base)
    payload = run["payload"]
    assert "OFFICIAL_CNINFO_DIVIDEND_ACTION_OVERLAY" in payload["warnings"]
    assert payload["audit"]["actions_official_overlay"]["overrides"] == 2
    # Without overlay the audit key/warning must not appear.
    clean = run_backtest(defn, make_fixture())
    assert "OFFICIAL_CNINFO_DIVIDEND_ACTION_OVERLAY" not in clean["payload"]["warnings"]
    assert "actions_official_overlay" not in clean["payload"]["audit"]
