"""Opt-in suspended-through-delisting terminal settlement (narrow swap-merger policy).

Only a fixed-exit price_tail with a FUTURE delisting date, no tradable bar after
exit through the delisting date, and a settled swap_merger terminal (positive
ratio/successor price, zero cash component, dissenters' cash option not added)
may extend exit to out_date and settle at fixed announced consideration.
No-cash / missing terminal / cash_offer / tradable bar after exit / out_date<=exit
stay fail-closed.
"""
from __future__ import annotations

import datetime as dt

import pytest

from app.core.backtest import SecurityInfo, SyntheticBacktestData
from app.core.backtest.contracts import TerminalInfo
from app.core.backtest.event_study import find_suspended_through_delisting_settlement
from app.core.backtest.fundamentals import interval_total_return
from app.core.backtest.synthetic import business_days, make_bar


def _fixture(
    *,
    out_date=dt.date(2020, 3, 20),
    bars_end=dt.date(2020, 2, 28),
    extra_tradable_day=None,
    status="settled",
    settlement_type="swap_merger",
    swap_ratio=1.5,
    successor_price=8.0,
    cash=0.0,
    terminal=True,
):
    calendar = business_days(dt.date(2020, 1, 2), dt.date(2020, 4, 30))
    bars = []
    for d in calendar:
        if d <= bars_end or (extra_tradable_day is not None and d == extra_tradable_day):
            bars.append(make_bar(
                "G1", d, open=10.0, high=10.0, low=10.0, close=10.0,
                pre_close=10.0, compute_limits=False,
            ))
    terminals = {}
    if terminal:
        terminals["G1"] = TerminalInfo(
            "G1", settlement_status=status, settlement_type=settlement_type,
            swap_ratio=swap_ratio, successor_price=successor_price,
            cash_per_old_share=cash, evidence_id="through-delist-test",
        )
    return SyntheticBacktestData(
        calendar=calendar,
        securities=[SecurityInfo(
            stock_code="G1", exchange="SSE", board="main",
            listing_date=dt.date(2015, 1, 5), delisting_date=out_date,
        )],
        prices=bars, terminals=terminals,
    )


def test_suspended_through_delisting_candidate_requires_all_facts():
    data = _fixture()
    cal = data.calendar()
    exit_day = dt.date(2020, 3, 2)
    # no tradable bar after exit through out_date; settled swap; future out_date
    assert find_suspended_through_delisting_settlement(
        data, "G1", exit_day, cal, max_exit_date=dt.date(2020, 4, 30),
    ) == dt.date(2020, 3, 20)
    # role boundary: out_date beyond allowed date -> reject
    assert find_suspended_through_delisting_settlement(
        data, "G1", exit_day, cal, max_exit_date=dt.date(2020, 3, 19),
    ) is None
    # a tradable bar between exit and out_date -> reject
    assert find_suspended_through_delisting_settlement(
        _fixture(extra_tradable_day=dt.date(2020, 3, 3)), "G1", exit_day, cal,
        max_exit_date=dt.date(2020, 4, 30),
    ) is None
    # missing / no-cash terminal -> reject
    assert find_suspended_through_delisting_settlement(
        _fixture(status="delist_settlement_missing"), "G1", exit_day, cal,
        max_exit_date=dt.date(2020, 4, 30),
    ) is None
    assert find_suspended_through_delisting_settlement(
        _fixture(terminal=False), "G1", exit_day, cal,
        max_exit_date=dt.date(2020, 4, 30),
    ) is None
    # cash offer / non-swap -> reject under this narrow policy
    assert find_suspended_through_delisting_settlement(
        _fixture(settlement_type="cash_offer"), "G1", exit_day, cal,
        max_exit_date=dt.date(2020, 4, 30),
    ) is None
    # cash component or non-positive terms -> reject
    assert find_suspended_through_delisting_settlement(
        _fixture(cash=0.1), "G1", exit_day, cal, max_exit_date=dt.date(2020, 4, 30),
    ) is None
    assert find_suspended_through_delisting_settlement(
        _fixture(swap_ratio=0.0), "G1", exit_day, cal, max_exit_date=dt.date(2020, 4, 30),
    ) is None
    # out_date <= exit -> reject
    assert find_suspended_through_delisting_settlement(
        _fixture(out_date=dt.date(2020, 3, 2)), "G1", exit_day, cal,
        max_exit_date=dt.date(2020, 4, 30),
    ) is None


def test_interval_with_extended_out_date_settles_at_fixed_swap_consideration():
    data = _fixture()  # bars end 2/28 at close 10; out_date 3/20; no bars until then
    r = interval_total_return(
        data, "G1", dt.date(2020, 1, 3), dt.date(2020, 3, 20),
    )
    assert r["status"] == "PROVABLE", r
    assert r["delisted_during_hold"] is True
    assert r["settled"] is True
    # per-old = 1.5*8 = 12; no events; entry open 10, last close 10 -> gross .2
    assert r["gross_return"] == pytest.approx(0.2, abs=1e-12)
