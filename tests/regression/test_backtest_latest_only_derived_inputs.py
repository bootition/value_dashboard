"""L-only descriptive repair: not_mapped derived debt/capex ledger.

- Staging keeps annual `review_status=not_mapped` interest_bearing_debt/capex
  ONLY in a separate L-latest ledger; excluded counts unchanged.
- PIT snapshot hash/payload and all P/non-latest reads remain identical (no leak).
- L descriptive reads may compute ROIC/capex/fcf and MUST flag non-PIT inputs.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from app.core.backtest import (
    FinancialObservation,
    IndustryObservation,
    SecurityInfo,
    ShareObservation,
    StagingData,
    SyntheticBacktestData,
    build_stock_metrics,
    compute_industry_panel,
    run_backtest,
)
from app.core.backtest.contracts import (
    LATEST_ONLY_DERIVED_FIELDS,
    LATEST_ONLY_DERIVED_SOURCE,
)
from app.core.backtest.fundamentals import annual_period_financial_at
from app.core.backtest.synthetic import make_bar
from tests.regression.test_backtest_portfolio import _staging_prices_secs


def _stg_row(code, year, field, value, *, usable=True, review="usable_pit_candidate"):
    return {
        "stock_code": code, "statement": "income_statement", "report_date": f"{year}-12-31",
        "field_name": field, "value": float(value),
        "available_at": f"{year + 1}-04-20 08:00:00",
        "observation_kind": "annual_report",
        "usable_pit_candidate": usable, "review_status": review,
        "period_report_flag": "annual_report", "ambiguous_same_day": False,
        "quarantine_reason": "", "first_disclosure_status": "original_confirmed",
    }


def _staging_rows(code="600001", years=(2018, 2019)):
    rows = []
    for y in years:
        eq = 100.0 + 10.0 * (y - 2018)
        for f, v in (
            ("operating_profit", 50.0), ("total_profit", 60.0), ("income_tax", 15.0),
            ("net_profit", 30.0), ("parent_net_profit", 30.0), ("total_equity", eq),
            ("total_equity_parent", eq), ("total_assets", eq + 50.0),
            ("total_liabilities", 50.0), ("cf_from_operating", 60.0),
            ("revenue", 200.0), ("total_operating_revenue", 200.0),
        ):
            rows.append(_stg_row(code, y, f, v))
        # derived not_mapped fields: retained only in separate L ledger
        rows.append(_stg_row(code, y, "interest_bearing_debt", 50.0, usable=False, review="not_mapped"))
        rows.append(_stg_row(code, y, "capex", 20.0, usable=False, review="not_mapped"))
    return rows


def test_staging_keeps_not_mapped_debt_capex_in_l_only_ledger_snapshot_pit_unchanged():
    prices_df, securities_df = _staging_prices_secs(("600001",))
    df_all = pd.DataFrame(_staging_rows())
    sd = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=df_all)
    # Exclusion accounting unchanged: 4 not_mapped rows excluded from PIT ledger.
    assert sd.financial_excluded_rows == 4
    assert sd.financial_exclusion_reasons["not_usable_pit_candidate"] == 4
    assert any(w.startswith("financial_rows_excluded_not_usable_pit_candidate:4") for w in sd.staging_warnings)
    assert len(sd.financial) == 24  # 12 standard fields x 2 years
    lo = sd.latest_only_derived_observations("600001", dt.date(2019, 12, 31))
    assert sorted(o.field_name for o in lo) == ["capex", "interest_bearing_debt"]
    assert all(o.source == LATEST_ONLY_DERIVED_SOURCE and o.review_status == "not_mapped" for o in lo)
    manifest = sd.latest_only_derived_manifest()
    assert manifest["present"] is True and manifest["n_rows"] == 4
    assert manifest["fields"] == {"capex": 2, "interest_bearing_debt": 2}
    assert manifest["review_status"] == {"not_mapped": 4}
    assert manifest["sha256"]
    # PIT snapshot payload/hash identical to the same staging without not_mapped rows.
    df_clean = df_all[df_all["usable_pit_candidate"]]
    sd_clean = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=df_clean)
    assert sd.snapshot_hash() == sd_clean.snapshot_hash()
    assert "latest_only" not in sd.snapshot_payload()
    assert sd.snapshot_manifest()["counts"]["financial_observations"] == sd_clean.snapshot_manifest()["counts"]["financial_observations"]
    # L financial_at accessor still excludes not_mapped (only annual_period_financial_at(L) merges).
    latest_fin = sd.financial_at("600001", dt.date(2019, 12, 31), None, fields=("interest_bearing_debt", "capex"), allow_latest=True)
    assert latest_fin == {}
    # P reads/metrics stay missing debt/capex/ROIC (no leak, no proxy/zero).
    cutoff = dt.datetime(2020, 5, 1, 15, 0)
    p_obs, _ = annual_period_financial_at(sd, "600001", dt.date(2019, 12, 31), cutoff,
                                          fields=("interest_bearing_debt", "capex"),
                                          allow_latest=False)
    assert "interest_bearing_debt" not in p_obs and "capex" not in p_obs
    p_metrics = build_stock_metrics(sd, "600001", cutoff, target_year=2019, lookback_years=5, allow_latest=False)
    assert p_metrics["metrics"]["roic_nopat"] is None
    assert p_metrics["metrics"]["roic_operating"] is None
    assert p_metrics["metrics"]["capex"] is None
    assert p_metrics["latest_only_derived_inputs"] == {}
    # L reads/metrics compute from the separate ledger and mark it explicitly.
    l_obs, l_prov = annual_period_financial_at(sd, "600001", dt.date(2019, 12, 31), None,
                                                fields=("interest_bearing_debt", "capex"),
                                                allow_latest=True)
    assert l_obs["interest_bearing_debt"].value == 50.0 and l_obs["capex"].value == 20.0
    assert l_prov["interest_bearing_debt"]["source"] == LATEST_ONLY_DERIVED_SOURCE
    assert l_prov["capex"]["usable_pit_candidate"] is False
    l_metrics = build_stock_metrics(sd, "600001", None, target_year=2019, lookback_years=5, allow_latest=True)
    m = l_metrics["metrics"]
    assert m["debt"] == 50.0 and m["capex"] == 20.0 and m["fcf"] == 40.0
    assert m["roic_nopat"] == pytest.approx(37.5 / 155.0, abs=1e-9)  # op50*(1-.25)/avgIC155
    assert m["roic_operating"] == pytest.approx(50.0 / 155.0, abs=1e-9)
    assert m["capex_to_ocf"] == pytest.approx(20.0 / 60.0, abs=1e-9)
    assert l_metrics["latest_only_derived_inputs"]["2019"] == sorted(LATEST_ONLY_DERIVED_FIELDS)
    assert l_metrics["latest_only_derived_policy"].startswith("L latest-restated descriptive only")
    # Even L allow_latest uses these fields ONLY for the L panel path, never as PIT usable candidates.
    assert all(not o.usable_pit_candidate for o in sd.latest_only_derived_observations("600001", dt.date(2019, 12, 31)))


def _synth_years(code="600001"):
    """Synthetic 2014-2019 annual rows: standard fields PIT + debt/capex L-only."""
    fin, lo = [], []
    for y in range(2014, 2020):
        eq = 100.0 + 10.0 * (y - 2015)
        avail = dt.datetime(y + 1, 4, 20, 8, 0)
        std = {
            "operating_profit": 50.0, "total_profit": 60.0, "income_tax": 15.0,
            "net_profit": 30.0, "parent_net_profit": 30.0, "total_equity": eq,
            "total_equity_parent": eq, "total_assets": eq + 50.0, "total_liabilities": 50.0,
            "cf_from_operating": 60.0, "revenue": 200.0, "total_operating_revenue": 200.0,
        }
        for f, v in std.items():
            fin.append(FinancialObservation(
                stock_code=code, statement="income_statement", report_date=dt.date(y, 12, 31),
                field_name=f, value=float(v), available_at=avail,
                version_key=f"{code}-{y}-{f}", observation_kind="annual_report",
                usable_pit_candidate=True, period_report_flag="annual_report",
                first_disclosure_status="original_confirmed", review_status="usable_pit_candidate",
                source="synthetic",
            ))
        for f, v in (("interest_bearing_debt", 50.0), ("capex", 20.0)):
            lo.append(FinancialObservation(
                stock_code=code, statement="balance_sheet", report_date=dt.date(y, 12, 31),
                field_name=f, value=float(v), available_at=avail,
                version_key=f"{code}-{y}-{f}-lo", observation_kind="annual_report",
                usable_pit_candidate=False, period_report_flag="annual_report",
                first_disclosure_status="original_confirmed", review_status="not_mapped",
                source=LATEST_ONLY_DERIVED_SOURCE,
            ))
    return fin, lo


def test_l_industry_panel_uses_latest_only_and_flags_non_pit_p_does_not():
    code = "600001"
    fin, lo = _synth_years(code)
    data = SyntheticBacktestData(
        calendar=[dt.date(2020, 1, 2), dt.date(2020, 5, 1)],
        securities=[SecurityInfo(stock_code=code, exchange="SSE", board="main",
                                 listing_date=dt.date(2014, 1, 2))],
        prices=[make_bar(code, dt.date(2020, 1, 2), open=10.0, high=10.1, low=9.9,
                         close=10.0, pre_close=10.0, volume=1_000_000.0)],
        financial=fin,
        latest_only_derived_financial=lo,
        industry=[IndustryObservation(
            stock_code=code, taxonomy="capco_association", taxonomy_version="v1",
            level1_code="C1", level1_name="C1", level2_code="C1", level2_name="C1",
            report_date=dt.date(2019, 12, 31), available_at=dt.datetime(2020, 4, 30, 8, 0),
            certified=True, source="synthetic", availability_basis="max_statutory_and_announcement",
            statutory_deadline=dt.date(2020, 4, 30), actual_announcement_at=dt.datetime(2020, 4, 30, 8, 0),
            announcement_evidence_ref=f"synthetic:ind:{code}:2019",
        )],
        shares=[ShareObservation(stock_code=code, effective_date=dt.date(2019, 1, 2),
                                 total_shares=1_000_000_000.0, available_at=dt.datetime(2019, 1, 2, 8, 0))],
    )
    assert "latest_only" not in data.snapshot_payload()
    assert data.latest_only_derived_manifest()["n_rows"] == 12
    # P: no usable debt/capex -> ROIC/capex/fcf null; latest-only not used.
    panel_p = compute_industry_panel(data, "2020-05-01", mode="P", lookback_years=5)
    row_p = next(r for r in panel_p["rows"] if r["industry_code"] == "C1")
    assert row_p["metrics"]["roic_nopat_median"]["value"] is None
    assert row_p["metrics"]["roic_nopat_median"]["null_reason"] == "no_effective_roic_nopat"
    assert row_p["metrics"]["capex_to_ocf"]["value"] is None
    # P payload intentionally carries no latest-only key (byte-identical to pre-fix).
    assert "non_pit_latest_only_derived_inputs" not in panel_p
    assert panel_p["backtest_eligible"] is True
    # L: descriptive ROIC/capex/fcf compute and are explicitly flagged non-PIT.
    panel_l = compute_industry_panel(data, "2020-05-01", mode="L", lookback_years=5)
    row_l = next(r for r in panel_l["rows"] if r["industry_code"] == "C1")
    m = row_l["metrics"]
    assert m["roic_nopat_median"]["value"] == pytest.approx(37.5 / 185.0, abs=1e-9)
    assert m["roic_operating_median_5y"]["value"] is not None
    assert m["roic_hurdle_share"]["value"] == pytest.approx(1.0)
    assert m["capex_to_ocf"]["value"] == pytest.approx(20.0 / 60.0, abs=1e-9)
    assert m["fcf_to_net_profit"]["value"] == pytest.approx(40.0 / 30.0, abs=1e-9)
    assert panel_l["backtest_eligible"] is False
    assert any(w.startswith("latest_restated_uses_not_mapped_derived_inputs:") for w in panel_l["warnings"])
    flags = panel_l["non_pit_latest_only_derived_inputs"]
    assert flags["present"] is True
    assert set(flags["fields_stock_year_counts"]) == {"capex", "interest_bearing_debt"}
    assert flags["n_stocks"] == 1
    assert flags["ledger"]["present"] is True and flags["ledger"]["n_rows"] == 12
    assert "L latest-restated descriptive only" in flags["policy"]
    run_l = run_backtest({"mode": "industry_panel", "panel": {"as_of": "2020-05-01", "mode": "L"}}, data)
    assert run_l["verdict"] == "PARTIAL"
    assert "latest_restated_descriptive_only" in run_l["reason_codes"]
    assert any(w.startswith("latest_restated_uses_not_mapped_derived_inputs:") for w in run_l["payload"]["warnings"])
