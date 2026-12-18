"""Delisting classification: only delisting_date<=exit is delisted during hold.

A stock with a future delisting date and no price bar at the fixed exit must
be price_tail_missing (not delist_settlement_missing), so the opt-in exit
deferral can trade to its resumption bar.  Unknown delisting date + terminal +
missing tail stays conservatively delisted.
"""
from __future__ import annotations

import datetime as dt

from app.core.backtest import SecurityInfo, SyntheticBacktestData, run_backtest
from app.core.backtest.contracts import TerminalInfo
from app.core.backtest.fundamentals import interval_total_return
from app.core.backtest.synthetic import business_days, make_bar
from tests.regression.test_backtest_event_study import _defn
from tests.regression.test_backtest_pit_panel import make_fixture


def _fixture(*, delisting_date, terminal=True):
    calendar = business_days(dt.date(2018, 1, 2), dt.date(2018, 3, 30))
    bars = [
        make_bar(
            "G1", d, open=10.0, high=10.0, low=10.0, close=10.0,
            pre_close=10.0, compute_limits=False,
        )
        for d in calendar
        if d <= dt.date(2018, 1, 31)
    ]
    return SyntheticBacktestData(
        calendar=calendar,
        securities=[SecurityInfo(
            stock_code="G1", exchange="SSE", board="main",
            listing_date=dt.date(2015, 1, 5), delisting_date=delisting_date,
        )],
        prices=bars,
        terminals=(
            [TerminalInfo(stock_code="G1", settlement_status="delist_settlement_missing")]
            if terminal else []
        ),
    )


def test_future_delisting_with_suspended_exit_is_price_tail_not_delist():
    data = _fixture(delisting_date=dt.date(2023, 7, 12))
    r = interval_total_return(data, "G1", dt.date(2018, 1, 3), dt.date(2018, 2, 5))
    assert r["status"] == "UNPROVABLE"
    assert r["reason"] == "price_tail_missing"
    assert r["delisted_during_hold"] is False


def test_actual_delisting_at_or_before_exit_is_delist_settlement_missing():
    data = _fixture(delisting_date=dt.date(2018, 2, 1))
    r = interval_total_return(data, "G1", dt.date(2018, 1, 3), dt.date(2018, 2, 5))
    assert r["status"] == "UNPROVABLE"
    assert r["reason"] == "delist_settlement_missing"
    assert r["delisted_during_hold"] is True
    assert r["settled"] is False


def test_unknown_delisting_date_with_terminal_stays_conservatively_delisted():
    data = _fixture(delisting_date=None)
    r = interval_total_return(data, "G1", dt.date(2018, 1, 3), dt.date(2018, 2, 5))
    assert r["status"] == "UNPROVABLE"
    assert r["reason"] == "delist_settlement_missing"
    assert r["delisted_during_hold"] is True


def test_audit_exposes_delist_policy_counts_and_unresolved_warning():
    """P2 from review16: the delist classification fix must be self-describing."""
    payload = run_backtest(_defn(run_ablation=False), make_fixture())["payload"]
    audit = payload["audit"]
    assert audit["delisted_entries"] == 0
    assert audit["delist_settlement_unresolved_entries"] == 0
    assert "delisted_during_hold iff delisting_date <= exit_date" in audit["delist_classification_policy"]
    assert "DELIST_SETTLEMENT_UNRESOLVED_ENTRIES" not in payload["warnings"]

    unsettled = make_fixture(delisting=("S5", dt.date(2019, 6, 14), False))
    payload2 = run_backtest(_defn(run_ablation=False), unsettled)["payload"]
    a2 = payload2["audit"]
    assert a2["delisted_entries"] == 1
    assert a2["delist_settlement_unresolved_entries"] == 1
    assert "DELIST_SETTLEMENT_UNRESOLVED_ENTRIES" in payload2["warnings"]
    assert "DELIST_SETTLEMENT_UNRESOLVED_ENTRIES" not in payload2["reason_codes"]


def test_audit_exposes_terminal_settlement_overlay_and_settled_counts():
    """Staging terminal overlay must be self-describing (audit + warning)."""
    data = make_fixture(delisting=("S5", dt.date(2019, 6, 14), True))
    overlay = {
        "policy": "settled at fixed announced consideration",
        "manifest_sha256": "abc", "terminals_sha256": "def",
        "n_settled_override": 1, "settled": [{"stock_code": "S5"}],
    }
    data.staging_sources = {"terminal_settlements": overlay}
    payload = run_backtest(_defn(run_ablation=False), data)["payload"]
    audit = payload["audit"]
    assert audit["delisted_entries"] == 1
    assert audit["delist_settlement_unresolved_entries"] == 0
    assert audit["delisted_settlements_settled_entries"] == 1
    assert audit["terminal_settlements"]["policy"] == "settled at fixed announced consideration"
    assert "TERMINAL_SETTLEMENT_OVERLAY" in payload["warnings"]
    clean = run_backtest(_defn(run_ablation=False), make_fixture())["payload"]
    assert "terminal_settlements" not in clean["audit"]
    assert "TERMINAL_SETTLEMENT_OVERLAY" not in clean["warnings"]
