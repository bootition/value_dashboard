"""Opt-in exit deferral helper: first TRADABLE bar after a suspended exit,
bounded by max deferral days and the walk-forward role boundary."""
from __future__ import annotations

import datetime as dt

from app.core.backtest import SecurityInfo, SyntheticBacktestData
from app.core.backtest.event_study import find_deferred_exit, find_entry
from app.core.backtest.synthetic import business_days, make_bar


def _fixture():
    calendar = business_days(dt.date(2020, 1, 2), dt.date(2020, 2, 21))
    gap = dt.date(2020, 2, 3)
    bars = []
    for d in calendar:
        if d == gap:
            continue  # original fixed exit bar missing (suspended)
        bars.append(make_bar(
            "G1", d, open=10.0, high=10.0, low=10.0, close=10.0,
            pre_close=10.0, compute_limits=False,
            tradestatus=0 if d == dt.date(2020, 2, 4) else 1,
        ))
    return SyntheticBacktestData(
        calendar=calendar,
        securities=[SecurityInfo(
            stock_code="G1", exchange="SSE", board="main",
            listing_date=dt.date(2015, 1, 5),
        )],
        prices=bars,
    )


def test_deferred_exit_skips_missing_and_untradable_bars_and_returns_offset():
    data = _fixture()
    calendar = data.calendar()
    gap = dt.date(2020, 2, 3)
    # 2/4 is an explicit suspended (tradestatus=0) bar; next tradable is 2/5.
    assert find_deferred_exit(data, "G1", gap, calendar, max_defer_days=5) == (
        dt.date(2020, 2, 5), 2,
    )


def test_deferred_exit_is_bounded_by_days_and_role_boundary():
    data = _fixture()
    calendar = data.calendar()
    gap = dt.date(2020, 2, 3)
    assert find_deferred_exit(data, "G1", gap, calendar, max_defer_days=1) == (None, 0)
    assert find_deferred_exit(
        data, "G1", gap, calendar, max_defer_days=5, max_exit_date=dt.date(2020, 2, 4),
    ) == (None, 0)
    assert find_deferred_exit(
        data, "G1", gap, calendar, max_defer_days=5, max_exit_date=dt.date(2020, 2, 5),
    ) == (dt.date(2020, 2, 5), 2)


def test_entry_suspension_deferral_waits_for_next_tradable_and_preserves_legacy_default():
    data = _fixture()
    cal = data.calendar()
    formation = dt.date(2020, 1, 31)  # T+1 = 2/3 missing; 2/4 suspended; 2/5 tradable
    # opt-in: scan missing/suspended days up to the suspension deferral budget
    assert find_entry(
        data, "G1", formation, cal, max_defer_days=0,
        require_limit_data=False, suspension_defer_days=5,
    ) == (dt.date(2020, 2, 5), 2, None)
    # insufficient budget stops at the suspended bar
    assert find_entry(
        data, "G1", formation, cal, max_defer_days=0,
        require_limit_data=False, suspension_defer_days=1,
    ) == (None, None, "suspended")
    # default (suspension_defer_days=0) keeps legacy behavior: max_defer 0 -> missing_bar
    assert find_entry(
        data, "G1", formation, cal, max_defer_days=0, require_limit_data=False,
    ) == (None, None, "missing_bar")
    # legacy max_defer_days=5 could already look past the T+1 missing bar to a later tradable bar
    assert find_entry(
        data, "G1", formation, cal, max_defer_days=5, require_limit_data=False,
    ) == (dt.date(2020, 2, 5), 2, None)
