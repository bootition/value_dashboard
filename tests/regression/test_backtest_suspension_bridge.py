"""Opt-in suspension corporate-action bridge (only complete ex-date-without-bar events).

Default remains fail-closed (action_events_unresolved_or_skipped).  With
bridge_to_next_tradable_bar a complete event whose ex-date falls on a
suspended/no-bar day is applied on the next tradable bar with the prior close
and resumption close: (close*(1+transfer+bonus)+cash)/prev_close.
"""
from __future__ import annotations

import datetime as dt

import pytest

from app.core.backtest import SecurityInfo, SyntheticBacktestData
from app.core.backtest.contracts import CorporateActionEvent
from app.core.backtest.fundamentals import interval_total_return, is_ignorable_decline_rights_price
from app.core.backtest.synthetic import business_days, make_bar


def _bridge_fixture(
    *, announcement=dt.date(2020, 1, 20), status="complete",
    rights_ratio=None, rights_price=None,
):
    calendar = business_days(dt.date(2020, 1, 2), dt.date(2020, 2, 21))
    gap = dt.date(2020, 2, 3)
    bars = []
    for d in calendar:
        if d == gap:
            continue
        close = 9.0 if d > gap else 10.0
        bars.append(make_bar(
            "G1", d, open=close, high=close, low=close, close=close,
            pre_close=10.0 if d > gap else close, compute_limits=False,
        ))
    event = CorporateActionEvent(
        stock_code="G1", event_date=gap, cash_per_share=0.5, transfer_per_share=0.1,
        share_event_class="distribution", status=status,
        rights_ratio=rights_ratio, rights_price=rights_price,
        announcement_date=announcement, evidence_id="bridge-test",
    )
    return SyntheticBacktestData(
        calendar=calendar,
        securities=[SecurityInfo(
            stock_code="G1", exchange="SSE", board="main",
            listing_date=dt.date(2015, 1, 5),
        )],
        prices=bars, corporate_actions=[event],
    )


def test_bridge_default_is_fail_closed_and_opt_in_matches_hand_factor():
    data = _bridge_fixture()
    entry, exit_ = dt.date(2020, 1, 3), dt.date(2020, 2, 4)
    default = interval_total_return(data, "G1", entry, exit_)
    assert default["status"] == "UNPROVABLE"
    assert default["reason"] == "action_events_unresolved_or_skipped"
    bridged = interval_total_return(
        data, "G1", entry, exit_, suspension_action_policy="bridge_to_next_tradable_bar",
    )
    assert bridged["status"] == "PROVABLE", bridged
    # Factor on resumption bar: (9*(1+0.1)+0.5)/10 = 1.04; prior bars flat 10.
    assert bridged["gross_return"] == pytest.approx(0.04, abs=1e-12)
    assert bridged["suspension_action_policy"] == "bridge_to_next_tradable_bar"
    assert bridged["corporate_action_bridges"] == [{
        "original_event_date": "2020-02-03",
        "applied_on_bar_date": "2020-02-04",
        "cash_per_share": 0.5,
        "bonus_per_share": 0.0,
        "transfer_per_share": 0.1,
        "share_event_class": "distribution",
        "status": "complete",
        "bridged_from": "missing_bar",
        "reason": "complete_event_ex_date_without_price_bar_bridged_to_next_tradable_bar",
    }]


def _suspended_bar_fixture(*, announcement=dt.date(2020, 1, 20), status="complete"):
    """Complete ex-date event falls on a SUSPENDED bar (bar exists, tradestatus=0)."""
    calendar = business_days(dt.date(2020, 1, 2), dt.date(2020, 2, 21))
    suspended = {
        dt.date(2020, 2, 3), dt.date(2020, 2, 4), dt.date(2020, 2, 5),
        dt.date(2020, 2, 6), dt.date(2020, 2, 7),
    }
    bars = []
    for d in calendar:
        if d in suspended:
            bars.append(make_bar(
                "G1", d, open=10.0, high=10.0, low=10.0, close=10.0,
                pre_close=10.0, tradestatus=0, compute_limits=False,
            ))
        elif d >= dt.date(2020, 2, 8):
            bars.append(make_bar(
                "G1", d, open=9.0, high=9.0, low=9.0, close=9.0,
                pre_close=10.0 if d == dt.date(2020, 2, 8) else 9.0,
                compute_limits=False,
            ))
        else:
            bars.append(make_bar(
                "G1", d, open=10.0, high=10.0, low=10.0, close=10.0,
                pre_close=10.0, compute_limits=False,
            ))
    event = CorporateActionEvent(
        stock_code="G1", event_date=dt.date(2020, 2, 3), cash_per_share=0.5,
        transfer_per_share=0.1, share_event_class="distribution", status=status,
        announcement_date=announcement, evidence_id="suspended-bar-test",
    )
    return SyntheticBacktestData(
        calendar=calendar,
        securities=[SecurityInfo(
            stock_code="G1", exchange="SSE", board="main",
            listing_date=dt.date(2015, 1, 5),
        )],
        prices=bars, corporate_actions=[event],
    )


def test_empty_partial_flags_are_not_ignorable_under_decline_policy():
    assert is_ignorable_decline_rights_price(["rights_price_missing"], "decline") is True
    assert is_ignorable_decline_rights_price([], "decline") is False
    assert is_ignorable_decline_rights_price(["event_on_suspended_day"], "decline") is False


def test_suspended_bar_event_bridge_is_opt_in_and_fail_closed_by_default():
    data = _suspended_bar_fixture()
    entry, exit_ = dt.date(2020, 1, 3), dt.date(2020, 2, 10)
    default = interval_total_return(data, "G1", entry, exit_)
    assert default["status"] == "UNPROVABLE"
    assert default["reason"] == "action_events_partial"
    assert default["corporate_action_bridges"] == []
    # legacy bridge policy alone must not bridge a suspended-bar event
    legacy = interval_total_return(
        data, "G1", entry, exit_, suspension_action_policy="bridge_to_next_tradable_bar",
    )
    assert legacy["status"] == "UNPROVABLE"
    assert legacy["corporate_action_bridges"] == []
    bridged = interval_total_return(
        data, "G1", entry, exit_, suspension_action_policy="bridge_to_next_tradable_bar",
        bridge_suspended_day_events=True,
    )
    assert bridged["status"] == "PROVABLE", bridged
    # 2020-02-08/09 are weekend; resumption bar is 2/10:
    # factor (9*(1+0.1)+0.5)/10 = 1.04
    assert bridged["gross_return"] == pytest.approx(0.04, abs=1e-12)
    assert bridged["bridge_suspended_day_events"] is True
    assert bridged["corporate_action_bridges"] == [{
        "original_event_date": "2020-02-03",
        "applied_on_bar_date": "2020-02-10",
        "cash_per_share": 0.5,
        "bonus_per_share": 0.0,
        "transfer_per_share": 0.1,
        "share_event_class": "distribution",
        "status": "complete",
        "bridged_from": "suspended_bar",
        "reason": "complete_event_ex_date_without_price_bar_bridged_to_next_tradable_bar",
    }]
    # provisional events on suspended bars stay fail-closed even with opt-in
    prov = _suspended_bar_fixture(status="provisional")
    r = interval_total_return(
        prov, "G1", entry, exit_, suspension_action_policy="bridge_to_next_tradable_bar",
        bridge_suspended_day_events=True,
    )
    assert r["status"] == "UNPROVABLE"
    assert r["corporate_action_bridges"] == []


def test_bridge_stays_fail_closed_for_late_announcement_or_no_resumption_in_window():
    late = _bridge_fixture(announcement=dt.date(2020, 2, 5))
    r = interval_total_return(
        late, "G1", dt.date(2020, 1, 3), dt.date(2020, 2, 4),
        suspension_action_policy="bridge_to_next_tradable_bar",
    )
    assert r["status"] == "UNPROVABLE"
    assert r["reason"] == "announcement_after_event"

    # Exit on the event day while still suspended: the missing tail is caught
    # by price_tail_missing (fail-closed), and no bridge is invented beyond
    # the exit window.  (An exit before the ex-date simply has no event.)
    data = _bridge_fixture()
    r2 = interval_total_return(
        data, "G1", dt.date(2020, 1, 3), dt.date(2020, 2, 3),
        suspension_action_policy="bridge_to_next_tradable_bar",
    )
    assert r2["status"] == "UNPROVABLE"
    assert r2["reason"] == "price_tail_missing"


def test_unknown_suspension_action_policy_is_rejected():
    data = _bridge_fixture()
    with pytest.raises(Exception, match="suspension_action_policy"):
        interval_total_return(
            data, "G1", dt.date(2020, 1, 3), dt.date(2020, 1, 31),
            suspension_action_policy="guess",
        )


def test_provisional_or_unverified_no_bar_event_is_never_bridged():
    for status in ("provisional", "quarantined", "unresolved"):
        data = _bridge_fixture(status=status)
        r = interval_total_return(
            data, "G1", dt.date(2020, 1, 3), dt.date(2020, 2, 4),
            suspension_action_policy="bridge_to_next_tradable_bar",
        )
        assert r["status"] == "UNPROVABLE", status
        assert r["corporate_action_bridges"] == [], status


def test_complete_rights_event_with_no_bar_is_not_bridged():
    data = _bridge_fixture(status="complete", rights_ratio=0.2, rights_price=5.0)
    r = interval_total_return(
        data, "G1", dt.date(2020, 1, 3), dt.date(2020, 2, 4),
        suspension_action_policy="bridge_to_next_tradable_bar",
    )
    assert r["status"] == "UNPROVABLE"
    assert r["corporate_action_bridges"] == []
