"""真实总回报（total return）纯函数与序列 API 回归（2026-12-17 公司行动/回测数据就绪）。

覆盖：
1. findings 的 600030 / 601916 / 600036 / 600519 事件因子手算回归（认缴 + 不认缴）；
2. 事件日/非事件日/停牌日（tradestatus 与 volume 推断）序列、停牌日 factor=1 且不可成交；
3. 配股缺价 / 缺比例：unresolved_policy=stop|skip 的诚实行为；
4. 未分类股份事件（股改/重整送转）默认排除、显式策略计入；冲突策略 prefer_dividends / xdxr / exclude；
5. 退市/换股终局：结算缺失 → unsettled、total_return=None、只给 mark_nav；现金要约/换股核实 → settled；
6. quarantine 占位日不应用且 partial；qfq 价行被拒绝，compare_qfq_prices 仅作对照。

隔离：全部纯函数/内存数据，不接触正式库或 .planning 产物。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.core.total_return import (
    FLAG_DELIST_SETTLEMENT_MISSING,
    compare_qfq_prices,
    compute_event_factors,
    compute_total_return_series,
    event_return_factor,
)


def _event(**kw):
    base = {
        "stock_code": "600030",
        "event_date": "2022-01-27",
        "cash_per_share": 0.0,
        "bonus_per_share": 0.0,
        "transfer_per_share": 0.0,
        "rights_ratio": None,
        "rights_price": None,
        "share_event_class": "none",
        "status": "complete",
        "flags": [],
        "xdxr_fenhong": None,
        "xdxr_songzhuangu": None,
    }
    base.update(kw)
    return base


def _bars(rows):
    out = []
    for day, close, *rest in rows:
        rec = {"trade_date": day, "close": close}
        if rest:
            rec["volume"] = rest[0]
        if len(rest) > 1:
            rec["tradestatus"] = rest[1]
        out.append(rec)
    return out


# ── 1. 样本因子回归 ─────────────────────────────────────────────────
@pytest.mark.parametrize(
    "prev_close,ex_close,event,kwargs,expected",
    [
        # 600030 2022-01-27 配股 R=.15 K=14.43；25.70 -> 24.15
        (25.70, 24.15, {"rights_ratio": 0.15, "rights_price": 14.43}, {}, 0.99642),
        (25.70, 24.15, {"rights_ratio": 0.15, "rights_price": 14.43}, {"subscription": "lapse"}, 0.939689),
        # 600030 2022-08-26 纯现金 0.54
        (20.12, 19.40, {"cash_per_share": 0.54}, {}, 0.991054),
        # 601916 2023-06-27 配股 R=.3 K=2.02；2.74 -> 2.54
        (2.74, 2.54, {"rights_ratio": 0.30, "rights_price": 2.02}, {}, 0.983942),
        (2.74, 2.54, {"rights_ratio": 0.30, "rights_price": 2.02}, {"subscription": "lapse"}, 0.927007),
        # 600036 2010-03-15 / 2013-09-05 两次配股
        (16.12, 14.89, {"rights_ratio": 0.13, "rights_price": 8.85}, {}, 0.972407),
        (10.66, 10.66, {"rights_ratio": 0.174, "rights_price": 9.29}, {}, 1.022362),
        # 600519 2024-06-19 高额现金 D=30.876；1521.5 -> 1501.0
        (1521.5, 1501.0, {"cash_per_share": 30.876}, {}, 1.00682),
        # 600519 2002-07-25 10 转 1 派 6（B/T 合计 .1, D=.6）；36.40 -> 32.31
        (36.40, 32.31, {"cash_per_share": 0.6, "transfer_per_share": 0.1}, {}, 0.992885),
        # 600519 2003-07-14 10 送 1 派 2；25.70 -> 23.78
        (25.70, 23.78, {"cash_per_share": 0.2, "bonus_per_share": 0.1}, {}, 1.025603),
        # 600036 2010-03-15 不认缴
        (16.12, 14.89, {"rights_ratio": 0.13, "rights_price": 8.85}, {"subscription": "lapse"}, 0.923697),
    ],
)
def test_event_factor_regression(prev_close, ex_close, event, kwargs, expected):
    ev = _event(**event)
    res = event_return_factor(ev, prev_close, ex_close, **kwargs)
    assert res.factor is not None
    assert abs(res.factor - expected) < 5e-5
    assert res.unresolved is False


def test_event_factor_returns_are_literal_total_return():
    # 600030：不认缴/认缴差 5.67pp；确保公式含认缴现金 R*K、含送转乘数。
    exercise = event_return_factor(
        _event(rights_ratio=0.15, rights_price=14.43), 25.70, 24.15, subscription="exercise"
    )
    lapse = event_return_factor(
        _event(rights_ratio=0.15, rights_price=14.43), 25.70, 24.15, subscription="lapse"
    )
    assert (exercise.factor or 0) - (lapse.factor or 0) == pytest.approx(0.056733, abs=1e-5)
    assert exercise.exercised is True and lapse.exercised is False
    # 事件因子不能是 qfq 比例（qfq 0.996698 vs TR 0.996420；601916 差 0.44pp）。
    qfq_601916 = 0.988328
    tr_601916 = event_return_factor(
        _event(rights_ratio=0.30, rights_price=2.02), 2.74, 2.54
    ).factor
    assert tr_601916 is not None and abs(qfq_601916 - tr_601916) > 0.004


# ── 2. 序列：停牌日、事件日、非事件日 ─────────────────────────────
def _bars_600030_2022():
    rows = [
        ("2022-01-17", 25.67, 161_964_314),
        ("2022-01-18", 25.70, 131_025_343),
    ]
    for day in ("2022-01-19", "2022-01-20", "2022-01-21", "2022-01-24", "2022-01-25", "2022-01-26"):
        rows.append((day, 25.70, 0.0))  # 停牌平价（量 0）
    rows += [
        ("2022-01-27", 24.15, 224_922_039),
        ("2022-01-28", 24.60, 179_878_654),
    ]
    return _bars(rows)


def test_series_non_event_event_and_suspended_days():
    ev = _event(rights_ratio=0.15, rights_price=14.43, stock_code="600030")
    res = compute_total_return_series(
        _bars_600030_2022(), [ev], stock_code="600030", unresolved_policy="stop"
    )
    frame = res.frame
    assert list(frame["trade_date"].dt.strftime("%Y-%m-%d")) == [
        "2022-01-17",
        "2022-01-18",
        "2022-01-19",
        "2022-01-20",
        "2022-01-21",
        "2022-01-24",
        "2022-01-25",
        "2022-01-26",
        "2022-01-27",
        "2022-01-28",
    ]
    suspended = frame[frame["day_status"] == "suspended"]
    assert len(suspended) == 6
    assert not bool(suspended["tradable"].any())
    assert (suspended["factor"] == 1.0).all()
    assert (suspended["day_flags"] == "").all()
    row_ex = frame[frame["trade_date"] == "2022-01-27"].iloc[0]
    assert bool(row_ex["event_applied"]) is True
    assert row_ex["factor"] == pytest.approx(0.9964202, abs=1e-6)
    assert row_ex["day_status"] == "event"
    # 非事件日 factor=close/prev；停牌日 NAV 不涨不跌。
    nav_0118 = frame[frame["trade_date"] == "2022-01-18"].iloc[0]["tr_index"]
    nav_0126 = frame[frame["trade_date"] == "2022-01-26"].iloc[0]["tr_index"]
    assert nav_0118 == pytest.approx(1.0 * 25.70 / 25.67, abs=1e-9)
    assert nav_0126 == pytest.approx(nav_0118, abs=1e-9)
    nav_0127 = row_ex["tr_index"]
    assert nav_0127 == pytest.approx(nav_0118 * 0.9964202, abs=1e-7)
    nav_0128 = frame[frame["trade_date"] == "2022-01-28"].iloc[0]["tr_index"]
    assert nav_0128 == pytest.approx(nav_0127 * 24.60 / 24.15, abs=1e-7)
    assert res.completion_status == "complete"
    assert res.settled is False and res.total_return is None
    assert res.mark_nav == pytest.approx(nav_0128, abs=1e-9)
    assert res.mark_return == pytest.approx(nav_0128 - 1.0, abs=1e-9)
    assert res.partial is False and res.unresolved_events == []


def test_series_tradestatus_overrides_volume():
    # tradestatus=0 即使 volume>0 也不可成交；tradestatus=1 即使 volume=0 也视为可交易。
    bars = _bars(
        [
            ("2022-01-26", 25.70, 100, 1),
            ("2022-01-27", 24.15, 100, 0),  # 停牌但事件日：按事件因子计价、标 flag、不可成交
            ("2022-01-28", 24.60, 0, 1),
        ]
    )
    ev = _event(rights_ratio=0.15, rights_price=14.43, stock_code="600030")
    res = compute_total_return_series(bars, [ev], stock_code="600030")
    row = res.frame[res.frame["trade_date"] == "2022-01-27"].iloc[0]
    assert bool(row["tradable"]) is False
    assert row["day_status"] == "event_on_suspended_day"
    assert "event_on_suspended_day" in row["day_flags"]
    assert bool(row["event_applied"]) is True
    assert row["factor"] == pytest.approx(0.9964202, abs=1e-6)
    assert res.partial is True
    # 第三行 tradestatus=1，虽 volume=0 仍按非事件日收益 close/prev。
    row3 = res.frame.iloc[2]
    assert bool(row3["tradable"]) is True
    assert row3["factor"] == pytest.approx(24.60 / 24.15, abs=1e-9)


# ── 3. 配股缺价 / 缺比例（未解决事件）──────────────────────────────
def test_rights_price_missing_exercise_stops_but_lapse_computes():
    ev = _event(rights_ratio=0.4, rights_price=None, flags=["rights_price_missing"], status="unresolved")
    bars = _bars([("2022-01-26", 10.0, 100), ("2022-01-27", 8.0, 100), ("2022-01-28", 8.2, 100)])
    # exercise：缺配股价不可算 → stop：NAV 变 NaN、total_return None、unresolved。
    stopped = compute_total_return_series(bars, [ev], stock_code="600030", unresolved_policy="stop")
    assert stopped.completion_status == "unresolved"
    assert stopped.unresolved_events and stopped.unresolved_events[0]["reason"]
    assert stopped.frame.iloc[1]["tr_index"] != stopped.frame.iloc[1]["tr_index"]  # NaN
    assert stopped.frame.iloc[2]["tr_index"] != stopped.frame.iloc[2]["tr_index"]
    assert stopped.total_return is None and stopped.mark_nav is None
    # exercise + skip：跳过事件按原始价比例继续，但 partial 且 disclosure。
    skipped = compute_total_return_series(bars, [ev], stock_code="600030", unresolved_policy="skip")
    assert skipped.partial is True
    assert skipped.skipped_events and skipped.completion_status == "partial"
    assert skipped.frame.iloc[1]["factor"] == pytest.approx(0.8, abs=1e-9)
    # lapse：不认缴不需要 K → 可算 ((1+B+T)*P_ex + D)/P_prev = 0.8，不 unresolved。
    lapse = compute_total_return_series(
        bars, [ev], stock_code="600030", subscription="lapse", unresolved_policy="stop"
    )
    assert lapse.completion_status == "partial"  # rights_price_missing 仍 partial
    assert lapse.frame.iloc[1]["factor"] == pytest.approx(0.8, abs=1e-9)
    assert lapse.unresolved_events == []


def test_rights_ratio_missing_blocks_even_lapse():
    ev = _event(
        stock_code="300176",
        event_date="2026-08-21",
        rights_ratio=None,
        rights_price=3.36,
        flags=["rights_ratio_missing"],
        status="unresolved",
    )
    bars = _bars([("2026-08-20", 10.0, 100), ("2026-08-21", 8.0, 100)])
    res = compute_total_return_series(bars, [ev], stock_code="300176", subscription="lapse")
    assert res.completion_status == "unresolved"
    assert res.total_return is None and res.mark_nav is None
    assert res.frame.iloc[1]["tr_index"] != res.frame.iloc[1]["tr_index"]


# ── 4. 股份事件策略 / 冲突策略 ──────────────────────────────────────
def test_unclassified_share_event_excluded_by_default_then_included_by_policy():
    # 2006 股改对价示例：B=0.2，D=0；raw 4.27 -> 4.80；qfq 未调。
    ev = _event(
        stock_code="000006",
        event_date="2006-01-12",
        bonus_per_share=0.2,
        share_event_class="suspected_share_reform_consideration",
        flags=["share_event_unclassified", "share_reform_suspected"],
        status="provisional",
    )
    bars = _bars([("2006-01-11", 4.27, 100), ("2006-01-12", 4.80, 100), ("2006-01-13", 4.90, 100)])
    default = compute_total_return_series(
        bars, [ev], stock_code="000006", share_event_policy="verified_only"
    )
    row = default.frame.iloc[1]
    assert row["factor"] == pytest.approx(4.80 / 4.27, abs=1e-12)  # 送股被排除：仅 raw ratio
    assert row["day_status"] == "event_provisional"
    assert default.partial is True
    assert default.excluded_events and default.excluded_events[0]["excluded_share_units"] == pytest.approx(0.2)
    assert default.completion_status == "partial"
    # 显式股改策略：计入 (1+B)，F = 1.2*4.80/4.27 = 1.348945。
    reform = compute_total_return_series(
        bars, [ev], stock_code="000006", share_event_policy="include_share_reform"
    )
    row2 = reform.frame.iloc[1]
    assert row2["factor"] == pytest.approx(1.2 * 4.80 / 4.27, abs=1e-9)
    assert reform.excluded_events == []
    assert reform.partial is True and reform.provisional_events
    # 2014+ 未分类股份事件（重整/送转）只有 include_all 才计入。
    restructure = _event(
        stock_code="000981",
        event_date="2022-02-25",
        bonus_per_share=1.2291,
        share_event_class="suspected_restructuring_or_unclassified",
        flags=["share_event_unclassified", "restructuring_suspected"],
        status="provisional",
    )
    rb = _bars([("2022-02-24", 10.0, 100), ("2022-02-25", 5.7143, 100)])
    reform_policy = compute_total_return_series(
        rb, [restructure], stock_code="000981", share_event_policy="include_share_reform"
    )
    assert reform_policy.frame.iloc[1]["factor"] == pytest.approx(5.7143 / 10.0, abs=1e-9)  # 未计入
    all_policy = compute_total_return_series(
        rb, [restructure], stock_code="000981", share_event_policy="include_all"
    )
    assert all_policy.frame.iloc[1]["factor"] == pytest.approx(2.2291 * 5.7143 / 10.0, abs=1e-9)
    # 单事件纯函数与策略一致。
    r1 = event_return_factor(restructure, 10.0, 5.7143, share_event_policy="include_share_reform")
    r2 = event_return_factor(restructure, 10.0, 5.7143, share_event_policy="include_all")
    assert r1.factor == pytest.approx(0.57143, abs=1e-5)
    assert r2.factor == pytest.approx(1.27378, abs=1e-5)


def test_conflict_policies_cash_and_share_and_exclude():
    # 600642 2000-07-20：dividends D=0.25（CNINFO，三源支持），xdxr fenhong=0.025（错 10 倍）。
    ev = _event(
        stock_code="600642",
        event_date="2000-07-20",
        cash_per_share=0.25,
        flags=["cash_source_conflict"],
        status="provisional",
        xdxr_fenhong=0.025,
    )
    default = event_return_factor(ev, 10.0, 9.80)
    assert default.factor == pytest.approx((9.80 + 0.25) / 10.0, abs=1e-12)
    assert default.provisional is True and default.partial is True
    xdxr = event_return_factor(ev, 10.0, 9.80, conflict_policy="prefer_xdxr")
    assert xdxr.factor == pytest.approx((9.80 + 0.025) / 10.0, abs=1e-12)
    excluded = event_return_factor(ev, 10.0, 9.80, conflict_policy="exclude")
    assert excluded.factor is None and excluded.unresolved is True
    # 送转冲突：dividends B=.2 T=.3；xdxr song=.4 → prefer_dividends 用 .2+.3；prefer_xdxr 用 .4。
    ev2 = _event(
        stock_code="000006",
        event_date="1994-04-29",
        bonus_per_share=0.2,
        transfer_per_share=0.3,
        flags=["share_source_conflict"],
        status="provisional",
        xdxr_songzhuangu=0.4,
    )
    d = event_return_factor(ev2, 10.0, 7.0)
    x = event_return_factor(ev2, 10.0, 7.0, conflict_policy="prefer_xdxr")
    assert d.factor == pytest.approx(1.5 * 7.0 / 10.0, abs=1e-12)
    assert x.factor == pytest.approx(1.4 * 7.0 / 10.0, abs=1e-12)


# ── 5. 退市/换股终局 ────────────────────────────────────────────────
def _bars_delist():
    return _bars(
        [
            ("2014-06-03", 0.86, 100),
            ("2014-06-04", 0.84, 100),
            ("2014-06-05", 0.83, 0),  # 最后一日停牌平价
        ]
    )


def test_terminal_missing_never_realizes_last_price():
    res = compute_total_return_series(
        _bars_delist(),
        [],
        stock_code="600087",
        terminal={"stock_code": "600087", "settlement_status": "delist_settlement_missing"},
    )
    assert res.settled is False
    assert res.completion_status == "unsettled"
    assert res.total_return is None
    assert res.realized_nav is None
    assert res.mark_nav is not None and res.mark_return is not None  # 仅盯市
    assert FLAG_DELIST_SETTLEMENT_MISSING in res.flags
    assert res.terminal["settlement_status"] == "delist_settlement_missing"


def test_terminal_cash_offer_and_swap_merger_when_verified():
    bars = _bars_delist()
    cash = compute_total_return_series(
        bars,
        [],
        stock_code="600087",
        terminal={"settlement_status": "settled", "settlement_type": "cash_offer", "offer_price": 0.90},
    )
    assert cash.settled is True and cash.completion_status == "settled"
    assert cash.realized_nav == pytest.approx(cash.mark_nav * 0.90 / 0.83, abs=1e-9)
    assert cash.total_return == pytest.approx(cash.realized_nav - 1.0, abs=1e-9)
    swap = compute_total_return_series(
        bars,
        [],
        stock_code="600087",
        terminal={
            "settlement_status": "settled",
            "settlement_type": "swap_merger",
            "swap_ratio": 0.5,
            "successor_price": 2.0,
            "cash_per_old_share": 0.1,
        },
    )
    assert swap.settled is True and swap.completion_status == "settled"
    assert swap.realized_nav == pytest.approx(swap.mark_nav * (0.5 * 2.0 + 0.1) / 0.83, abs=1e-9)
    # 换股参数不全 → 仍 unsettled，不默认末行兑现。
    incomplete = compute_total_return_series(
        bars,
        [],
        stock_code="600087",
        terminal={"settlement_status": "settled", "settlement_type": "swap_merger", "swap_ratio": 0.5},
    )
    assert incomplete.completion_status == "unsettled" and incomplete.total_return is None


def test_terminal_missing_flag_without_terminal_is_not_settled():
    res = compute_total_return_series(_bars_delist(), [], stock_code="600087")
    assert res.settled is False and res.total_return is None
    assert res.completion_status == "complete"  # 仅表示序列干净；settled=False 才表示未兑现
    assert res.mark_nav is not None


# ── 6. quarantine 占位日 / qfq 只对照 ──────────────────────────────
def test_quarantined_placeholder_not_applied_and_marks_partial():
    q = _event(
        stock_code="600030",
        event_date="2020-12-31",
        cash_per_share=0.5,
        share_event_class="quarantined_cash",
        flags=["placeholder_ex_date"],
        status="quarantined",
    )
    bars = _bars(
        [
            ("2020-12-30", 10.0, 100),
            ("2020-12-31", 10.2, 100),
            ("2021-01-04", 10.3, 100),
        ]
    )
    res = compute_total_return_series(bars, [q], stock_code="600030")
    row = res.frame[res.frame["trade_date"] == "2020-12-31"].iloc[0]
    assert bool(row["event_applied"]) is False
    assert row["factor"] == pytest.approx(10.2 / 10.0, abs=1e-12)  # 占位事件不应用
    assert res.partial is True
    assert res.unresolved_events and res.unresolved_events[0]["reason"] == "placeholder_ex_date_not_applied"
    assert res.completion_status == "partial"


def test_qfq_prices_rejected_for_total_return():
    qfq_bars = [
        {"trade_date": "2022-01-26", "close": 21.5683652, "adjust": "qfq"},
        {"trade_date": "2022-01-27", "close": 21.49714665, "adjust": "qfq"},
    ]
    with pytest.raises(ValueError, match="raw prices only"):
        compute_total_return_series(qfq_bars, [], stock_code="600030")
    with pytest.raises(ValueError, match="raw prices only"):
        compute_total_return_series(
            [{"trade_date": "2022-01-26", "close": 25.7, "source": "price_daily_qfq"}],
            [],
            stock_code="600030",
        )


def test_compare_qfq_prices_is_reference_only_and_shows_rights_gap():
    raw = _bars([("2023-06-26", 2.74, 100), ("2023-06-27", 2.54, 100)])
    qfq = [
        {"trade_date": "2023-06-26", "close": 2.21796698},
        {"trade_date": "2023-06-27", "close": 2.19207842},
    ]
    cmp_frame = compare_qfq_prices(raw, qfq)
    row = cmp_frame.iloc[1]
    assert row["raw_ratio"] == pytest.approx(2.54 / 2.74, abs=1e-9)
    assert row["qfq_ratio"] == pytest.approx(2.19207842 / 2.21796698, abs=1e-9)
    tr = event_return_factor(_event(rights_ratio=0.3, rights_price=2.02), 2.74, 2.54).factor
    assert abs(row["qfq_ratio"] - tr) == pytest.approx(0.004386, abs=1e-5)  # 0.44pp，不得当 TR
    assert "qfq" not in cmp_frame.columns  # 仅对照表，不产出收益列


def test_event_without_prev_close_and_events_outside_window():
    ev = _event(event_date="2022-01-27", rights_ratio=0.15, rights_price=14.43, stock_code="600030")
    bars = _bars([("2022-01-27", 24.15, 100), ("2022-01-28", 24.60, 100)])
    res = compute_total_return_series(bars, [ev], stock_code="600030")
    assert res.completion_status == "unresolved"
    assert res.frame.iloc[0]["day_status"] == "unresolved"
    assert any("event_without_prev_close" in str(e.get("reason")) for e in res.unresolved_events)
    # 显式 start 在事件之后：事件不影响窗口，不标 partial。
    bars2 = _bars([("2022-01-26", 25.7, 100), ("2022-01-27", 24.15, 100), ("2022-01-28", 24.6, 100)])
    res2 = compute_total_return_series(bars2, [ev], stock_code="600030", start_date="2022-01-28")
    assert res2.partial is False
    assert res2.completion_status == "complete"


def test_compute_event_factors_regression_table():
    events = [
        _event(stock_code="600030", event_date="2022-01-27", rights_ratio=0.15, rights_price=14.43),
        _event(stock_code="600030", event_date="2022-08-26", cash_per_share=0.54),
    ]
    price_by_date = {
        date(2022, 1, 27): (25.70, 24.15),
        "2022-08-26": {"prev_close": 20.12, "close": 19.40},
    }
    frame = compute_event_factors(events, price_by_date)
    assert len(frame) == 2
    assert frame.iloc[0]["factor"] == pytest.approx(0.9964202, abs=1e-6)
    assert frame.iloc[1]["factor"] == pytest.approx(0.991054, abs=1e-6)
