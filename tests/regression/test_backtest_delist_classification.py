"""Delisting classification: only delisting_date<=exit is delisted during hold.

A stock with a future delisting date and no price bar at the fixed exit must
be price_tail_missing (not delist_settlement_missing), so the opt-in exit
deferral can trade to its resumption bar.  Unknown delisting date + terminal +
missing tail stays conservatively delisted.
"""
from __future__ import annotations

import datetime as dt

from app.core.backtest import SecurityInfo, SyntheticBacktestData
from app.core.backtest.contracts import TerminalInfo
from app.core.backtest.fundamentals import interval_total_return
from app.core.backtest.synthetic import business_days, make_bar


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
