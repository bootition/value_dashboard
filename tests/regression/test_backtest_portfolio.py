"""回测核心：只做多等权组合执行器、T+1/停牌/涨跌停/整手/费用/滑点、退市不强平、账本恒等、staging 适配。"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pandas as pd
import pytest

from app.core.backtest import (
    BenchmarkPoint,
    CorporateActionEvent,
    DataContractError,
    FinancialObservation,
    PolicyViolation,
    RawPriceRequiredError,
    SecurityInfo,
    ShareObservation,
    SyntheticBacktestData,
    TerminalInfo,
    build_demo_market,
    business_days,
    classify_universe,
    demo_definition,
    fee_for_trade,
    interval_total_return,
    make_bar,
    replay_run,
    run_backtest,
    sellable_shares,
)
from app.core.backtest.event_study import buy_block_reason, sell_block_reason
from app.core.backtest.metrics import compute_nav_metrics
from app.core.backtest.portfolio import DEFAULT_FEE_SCHEDULE, _normalize_fee_schedule
from app.core.backtest.staging import StagingData

CAL = business_days(dt.date(2020, 1, 2), dt.date(2020, 12, 31))
P_CODES = ("P1", "P2", "P3", "P4")
P_NOPAT = {"P1": 0.15, "P2": 0.12, "P3": 0.03, "P4": 0.02}
ZERO_FEE = [{"effective_from": None, "commission_rate": 0.0, "min_commission": 0.0,
             "stamp_duty_sell": 0.0, "transfer_fee_rate": 0.0}]


def _fin_rows(code: str, year: int, nopat: float) -> list[FinancialObservation]:
    i = P_CODES.index(code)
    equity = (100.0 + 10.0 * i) * (1.05 ** (year - 2018))
    prev_eq = (100.0 + 10.0 * i) * (1.05 ** (year - 2019))
    debt = 25.0
    avg_ic = ((equity + debt) + (prev_eq + debt)) / 2.0
    op = avg_ic * nopat / 0.75
    tp = op * 1.10
    tax = tp * 0.25
    net = tp - tax
    vals = {
        "revenue": avg_ic * 2.0, "operating_profit": op, "total_profit": tp, "income_tax": tax,
        "net_profit": net, "parent_net_profit": net, "total_equity": equity,
        "total_equity_parent": equity, "total_assets": equity + 40.0, "total_liabilities": 40.0,
        "short_term_loans": 10.0, "long_term_loans": 10.0, "bonds_payable": 5.0,
        "cf_from_operating": net * 1.25, "capex": net * 1.25 * 0.3,
    }
    stmt = {
        "revenue": "income_statement", "operating_profit": "income_statement",
        "total_profit": "income_statement", "income_tax": "income_statement",
        "net_profit": "income_statement", "parent_net_profit": "income_statement",
        "total_equity": "balance_sheet", "total_equity_parent": "balance_sheet",
        "total_assets": "balance_sheet", "total_liabilities": "balance_sheet",
        "short_term_loans": "balance_sheet", "long_term_loans": "balance_sheet",
        "bonds_payable": "balance_sheet", "cf_from_operating": "cash_flow",
        "capex": "cash_flow_activity",
    }
    avail = dt.datetime(year + 1, 4, 20, 8, 0)
    return [
        FinancialObservation(
            stock_code=code, statement=stmt[f], report_date=dt.date(year, 12, 31),
            field_name=f, value=float(v), available_at=avail,
            version_key=f"{code}-{year}-{f}", certified=True,
            observation_kind="annual_report",
        )
        for f, v in vals.items()
    ]


def pf_fixture(
    *,
    restate_p1: bool = False,
    overrides: dict[tuple[str, dt.date], dict] | None = None,
    actions: tuple[CorporateActionEvent, ...] = (),
    delisting: tuple[str, dt.date, bool] | None = None,
    bench_tr: bool = True,
) -> SyntheticBacktestData:
    securities, financial, shares, prices = [], [], [], {}
    terminals: dict[str, TerminalInfo] = {}
    delist_code = delisting[0] if delisting else None
    for code in P_CODES:
        delist_date = delisting[1] if delisting and code == delist_code else None
        securities.append(SecurityInfo(
            stock_code=code, exchange="SSE", board="main", listing_date=dt.date(2015, 1, 5),
            delisting_date=delist_date,
        ))
        for year in (2018, 2019):
            financial.extend(_fin_rows(code, year, P_NOPAT[code]))
        if restate_p1 and code == "P1":
            # 2020-08-15 起 2019 年营业利润/净利被下修：第二次形成日之前已可见，P1 出局
            corr_avail = dt.datetime(2020, 8, 15, 8, 0)
            for obs in _fin_rows("P1", 2019, P_NOPAT["P1"]):
                if obs.field_name in ("operating_profit", "total_profit", "income_tax", "net_profit", "parent_net_profit"):
                    financial.append(FinancialObservation(
                        stock_code="P1", statement=obs.statement, report_date=obs.report_date,
                        field_name=obs.field_name, value=obs.value * 0.2, available_at=corr_avail,
                        version_key=f"P1-2019-{obs.field_name}-corr", certified=True,
                        revision_kind="correction", version_order=1, announcement_id="corr",
                        observation_kind="annual_report",
                    ))
        shares.append(ShareObservation(
            stock_code=code, effective_date=dt.date(2020, 1, 2), total_shares=1_000_000_000.0,
            available_at=dt.datetime(2020, 1, 2, 8, 0),
        ))
        rows = []
        prev = 10.0
        for day in CAL:
            if delisting and code == delist_code and day > delisting[1]:
                break
            ov = dict((overrides or {}).get((code, day), {}))
            kw = {
                "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": prev,
                "volume": 50_000_000.0, "tradestatus": 1, "is_st": False, "board": "main",
                "up_limit": 99.0, "down_limit": 0.01, "compute_limits": False,
            }
            kw.update(ov)
            bar = make_bar(code, day, **kw)
            rows.append(bar)
            prev = bar.close
        if delisting and code == delist_code:
            last_close = rows[-1].close
            if delisting[2]:
                terminals[code] = TerminalInfo(
                    code, settlement_status="settled", settlement_type="cash_offer",
                    offer_price=round(last_close * 0.95, 2), evidence_id="pf-terminal",
                )
            else:
                terminals[code] = TerminalInfo(
                    code, settlement_status="delist_settlement_missing", evidence_id="pf-terminal-missing",
                )
        prices[code] = rows
    bench = []
    level = 1000.0
    for idx, day in enumerate(CAL):
        op = level
        close = level * (1.0 + 0.0002 + 0.0001 * __import__("math").sin(idx * 0.05))
        bench.append(BenchmarkPoint("BM", day, close=close, open=op, is_total_return=bench_tr))
        level = close
    return SyntheticBacktestData(
        calendar=CAL, securities=securities, prices=prices, financial=financial,
        corporate_actions=actions, terminals=terminals, shares=shares, benchmarks={"BM": bench},
    )


def _rule():
    return {"name": "pf_rule", "match": "all",
            "conditions": [{"field": "stock.roic_nopat", "op": ">=", "value": 0.05}],
            "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}


def _pf_defn(**overrides):
    base = {
        "mode": "portfolio", "rule": _rule(),
        "formation": {"dates": ["2020-06-01", "2020-09-01"]},
        "benchmark_id": "BM",
        "thresholds": {"max_u_ratio": 0.05},
        "execution": {"rights_policy": "decline", "require_limit_data": True},
        "portfolio": {
            "initial_cash": 100_000.0, "lot_size": 100, "fee_schedule": ZERO_FEE,
            "slippage_bps": 0.0, "max_participation_pct": None, "risk_free_rate": 0.0,
            "start_date": "2020-01-02", "end_date": "2020-12-31",
        },
    }
    base.update(overrides)
    return base


def _assert_nav_identity(payload, initial_cash=100_000.0):
    rows = payload["nav"]
    assert rows
    assert rows[0]["nav"] == pytest.approx(initial_cash, abs=0.01) or rows[0]["nav"] <= initial_cash + 0.01
    for r in rows:
        assert r["nav"] == pytest.approx(r["cash"] + r["holdings_value"], abs=0.01), r["trade_date"]
        assert r["cash"] >= -0.01, r["trade_date"]
        assert r["holdings_value"] >= -0.01
    # cost 与逐笔 trades 对账
    expected_cost = sum(
        t["slippage_cost"] + t["commission"] + t["stamp_duty"] + t["transfer_fee"] for t in payload["trades"]
    )
    assert sum(r["cost"] for r in rows) == pytest.approx(expected_cost, abs=0.02)
    assert payload["metrics"]["total_cost"] == pytest.approx(sum(r["cost"] for r in rows), abs=0.02)


def test_equal_weight_rebalance_ledger_identity_and_metrics():
    # 第二次调仓前：P1 涨到 12、P2 跌到 8（其余日 10）；目标在第二执行日 2020-09-02 等权再平衡
    overrides = {}
    for day in CAL:
        if day >= dt.date(2020, 9, 2):
            overrides[("P1", day)] = {"open": 12.0, "high": 12.0, "low": 12.0, "close": 12.0}
            overrides[("P2", day)] = {"open": 8.0, "high": 8.0, "low": 8.0, "close": 8.0}
    data = pf_fixture(overrides=overrides)
    run = run_backtest(_pf_defn(), data)
    p = run["payload"]
    assert run["verdict"] == "CERTIFIED", run["reason_codes"]
    assert [r["execution_date"] for r in p["rebalances"]] == ["2020-06-02", "2020-09-02"]
    assert [r["targets"] for r in p["rebalances"]] == [["P1", "P2"], ["P1", "P2"]]
    # 第一次：50k 各买 5000 股
    buys_first = [t for t in p["trades"] if t["trade_date"] == "2020-06-02"]
    assert [(t["stock_code"], t["side"], t["filled_shares"], t["price_raw"]) for t in buys_first] == [
        ("P1", "BUY", 5000.0, 10.0), ("P2", "BUY", 5000.0, 10.0),
    ]
    # 第二次：P1 从 5000 减到 4100（卖 900），P2 从 5000 增到 6200（买 1200）
    trades2 = [t for t in p["trades"] if t["trade_date"] == "2020-09-02"]
    assert [(t["stock_code"], t["side"], t["filled_shares"]) for t in trades2] == [
        ("P1", "SELL", 900.0), ("P2", "BUY", 1200.0),
    ]
    assert p["final_positions"] == {"P1": 4100.0, "P2": 6200.0}
    _assert_nav_identity(p)
    e2 = next(r for r in p["nav"] if r["trade_date"] == "2020-09-02")
    assert e2["nav"] == pytest.approx(100_000.0, abs=0.01)  # 12*4100 + 8*6200 + cash 1200
    assert e2["cash"] == pytest.approx(1200.0, abs=0.01)
    # 换手/收益/基准/回撤指标存在且可复算
    m = p["metrics"]
    assert m["cumulative_return"] == pytest.approx(p["nav"][-1]["nav"] / 100_000.0 - 1.0, abs=1e-9)
    assert m["max_drawdown"] <= 0
    assert m["annualized_return"] is not None
    assert m["sharpe"] is None or m["sharpe"] == pytest.approx(m["sharpe"])  # 本样本净值近乎恒定，Sharpe 可为 None
    assert m["benchmark_basis"] == "total_return_index"
    assert m["excess_cumulative_return"] == pytest.approx(
        m["cumulative_return"] - m["benchmark_cumulative_return"], abs=1e-9
    )
    assert m["total_turnover_ratio"] > 0


def test_fees_slippage_lots_schedule_and_cash_constraint():
    schedule = [
        {"effective_from": None, "effective_to": "2020-07-01", "commission_rate": 0.001,
         "min_commission": 5.0, "stamp_duty_sell": 0.001, "transfer_fee_rate": 0.0},
        {"effective_from": "2020-07-02", "commission_rate": 0.0005,
         "min_commission": 5.0, "stamp_duty_sell": 0.0005, "transfer_fee_rate": 0.00001},
    ]
    overrides = {}
    for day in CAL:
        if day >= dt.date(2020, 9, 2):
            overrides[("P1", day)] = {"open": 12.0, "high": 12.0, "low": 12.0, "close": 12.0}
            overrides[("P2", day)] = {"open": 8.0, "high": 8.0, "low": 8.0, "close": 8.0}
    data = pf_fixture(overrides=overrides)
    defn = _pf_defn()
    defn["portfolio"].update({
        "fee_schedule": schedule, "slippage_bps": 10.0, "initial_cash": 100_000.0,
        "max_participation_pct": None,
    })
    p = run_backtest(defn, data)["payload"]
    # 第一次买：exec=10.01；目标 50,000 → floor(50000/10.01/100)*100 = 4900 股；佣金 0.1%、最低 5 元
    first = [t for t in p["trades"] if t["trade_date"] == "2020-06-02"]
    assert [t["filled_shares"] for t in first] == [4900.0, 4900.0]
    assert first[0]["price_raw"] == 10.0 and first[0]["exec_price"] == pytest.approx(10.01)
    assert first[0]["slippage_cost"] == pytest.approx(4900 * 0.01, abs=1e-6)
    assert first[0]["commission"] == pytest.approx(49_049 * 0.001, abs=1e-4)
    assert first[0]["stamp_duty"] == 0.0 and first[0]["transfer_fee"] == 0.0
    # 第二次（2020-09-02）用新费率：卖出印花税 0.05%、过户费 0.001%，佣金 0.05%
    second = [t for t in p["trades"] if t["trade_date"] == "2020-09-02"]
    sells = [t for t in second if t["side"] == "SELL"]
    buys2 = [t for t in second if t["side"] == "BUY"]
    assert len(sells) == 1 and len(buys2) == 1
    s = sells[0]
    assert s["stamp_duty"] == pytest.approx(s["notional"] * 0.0005, abs=1e-4)
    assert s["commission"] == pytest.approx(max(s["notional"] * 0.0005, 5.0), abs=1e-4)
    assert s["transfer_fee"] == pytest.approx(s["notional"] * 0.00001, abs=1e-4)
    assert buys2[0]["stamp_duty"] == 0.0  # 买入不缴印花税
    _assert_nav_identity(p)
    # 现金不得为负；最终现金 = 10万 - 买入花费 - 卖出费用 + 卖出收入 ... 与 nav 对账
    final = p["nav"][-1]
    assert final["nav"] == pytest.approx(final["cash"] + final["holdings_value"], abs=0.01)
    assert final["cash"] >= -0.01
    assert p["metrics"]["cost_drag"] is not None and p["metrics"]["total_cost"] > 0


def test_t_plus_one_blocks_same_day_sell_of_bonus_shares():
    # 第二次形成日前 P1 被更正 → P1 出局；除权日恰为第二执行日，送股新批次当日不可卖
    action = CorporateActionEvent("P1", dt.date(2020, 9, 2), bonus_per_share=0.1,
                                  evidence_id="pf-bonus")
    data = pf_fixture(restate_p1=True, actions=(action,))
    p = run_backtest(_pf_defn(), data)["payload"]
    p1_sells = [t for t in p["trades"] if t["stock_code"] == "P1" and t["side"] == "SELL"]
    assert len(p1_sells) == 1
    assert p1_sells[0]["filled_shares"] == 5000.0  # 只能卖 E1 取得的旧批次 5000 股
    assert p["final_positions"].get("P1") == 500.0  # 0.1×5000 送股批次 acquired_on=E2，当日被 T+1 锁定
    t1_unfilled = [u for u in p["unfilled_orders"] if u["stock_code"] == "P1" and u["reason"] == "t_plus_one"]
    assert len(t1_unfilled) == 1 and t1_unfilled[0]["intended_shares"] == pytest.approx(500.0)
    _assert_nav_identity(p)
    # 纯函数：当日取得批次不可卖，前日批次可卖
    assert sellable_shares([{"shares": 500.0, "acquired_on": dt.date(2020, 9, 2)}], dt.date(2020, 9, 2)) == 0.0
    assert sellable_shares([
        {"shares": 500.0, "acquired_on": dt.date(2020, 9, 2)},
        {"shares": 5000.0, "acquired_on": dt.date(2020, 6, 2)},
    ], dt.date(2020, 9, 2)) == 5000.0


@pytest.mark.parametrize("kind,expect_reason", [
    ("suspended", "suspended"),
    ("limit_up", "limit_up_sealed"),
    ("missing_limits", "limit_data_missing"),
])
def test_buy_blocked_on_suspended_sealed_limit_up_or_missing_limits(kind, expect_reason):
    if kind == "suspended":
        ov = {"tradestatus": 0, "volume": 0.0, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0}
    elif kind == "limit_up":
        ov = {"open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "up_limit": 11.0, "down_limit": 9.0}
    else:
        ov = {"up_limit": None, "down_limit": None}
    data = pf_fixture(overrides={("P1", dt.date(2020, 6, 2)): ov})
    p = run_backtest(_pf_defn(), data)["payload"]
    assert p["unfilled_reasons"].get(expect_reason) == 1
    # E1（2020-06-02）当日 P1 不得成交；后续调仓日若已可交易可再买入（未成交不是永久黑名单）
    assert not any(t["stock_code"] == "P1" and t["side"] == "BUY" and t["trade_date"] == "2020-06-02" for t in p["trades"])
    p2_buys = [t for t in p["trades"] if t["stock_code"] == "P2" and t["side"] == "BUY"]
    assert len(p2_buys) == 1 and p2_buys[0]["filled_shares"] == 5000.0
    assert p["final_positions"].get("P1", 0.0) <= 5000.0
    _assert_nav_identity(p)
    # 直接 helper 的语义与结果一致
    if kind == "limit_up":
        bar = data.price_bar("P1", dt.date(2020, 6, 2))
        assert buy_block_reason(bar, require_limit_data=True) == "limit_up_sealed"
        assert sell_block_reason(bar, require_limit_data=True) is None
    if kind == "missing_limits":
        bar = data.price_bar("P1", dt.date(2020, 6, 2))
        assert buy_block_reason(bar, require_limit_data=True) == "limit_data_missing"
        assert buy_block_reason(bar, require_limit_data=False) is None


@pytest.mark.parametrize("kind,expect_reason", [
    ("suspended", "suspended"),
    ("limit_down", "limit_down_sealed"),
])
def test_sell_blocked_on_suspended_or_sealed_limit_down_keeps_position(kind, expect_reason):
    if kind == "suspended":
        ov = {"tradestatus": 0, "volume": 0.0, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0}
    else:
        ov = {"open": 9.0, "high": 9.0, "low": 9.0, "close": 9.0, "up_limit": 11.0, "down_limit": 9.0}
    data = pf_fixture(restate_p1=True, overrides={("P1", dt.date(2020, 9, 2)): ov})
    p = run_backtest(_pf_defn(), data)["payload"]
    assert p["unfilled_reasons"].get(expect_reason, 0) >= 1
    p1_sells = [t for t in p["trades"] if t["stock_code"] == "P1" and t["side"] == "SELL"]
    assert p1_sells == []  # 卖出未成交，不产生假成交
    assert p["final_positions"].get("P1") == 5000.0  # 持仓保留
    _assert_nav_identity(p)
    # P2 目标因无现金（卖单未成交）也不得超买，现金不得为负
    assert p["nav"][-1]["cash"] >= -0.01
    if kind == "limit_down":
        bar = data.price_bar("P1", dt.date(2020, 9, 2))
        assert sell_block_reason(bar, require_limit_data=True) == "limit_down_sealed"
        assert buy_block_reason(bar, require_limit_data=True) is None


def test_delisted_settled_converts_to_cash_and_unsettled_is_marked_not_forced_sold():
    # 结算：P1 于 2020-07-15 退市，现金要约 10*0.95=9.50；2020-07-16 首个交易日转现金
    settled = pf_fixture(delisting=("P1", dt.date(2020, 7, 15), True))
    p = run_backtest(_pf_defn(), settled)["payload"]
    assert len(p["settlements"]) == 1
    st = p["settlements"][0]
    assert st["stock_code"] == "P1" and st["trade_date"] == "2020-07-16"
    assert st["settlement_type"] == "cash_offer" and st["per_old_share"] == pytest.approx(9.5)
    assert st["shares"] == 5000.0 and st["cash_proceeds"] == pytest.approx(47_500.0)
    assert "P1" not in p["final_positions"]
    assert p["counts"]["unsettled_delisting_positions"] == 0
    assert "delist_unsettled" not in p["reason_codes"]
    _assert_nav_identity(p)
    # 未结算：terminal 缺失 → 不强平、不把最后收盘当现金；持仓保留并标 stale，verdict=PARTIAL
    missing = pf_fixture(delisting=("P1", dt.date(2020, 7, 15), False))
    p2 = run_backtest(_pf_defn(), missing)["payload"]
    assert p2["settlements"] == []
    assert p2["final_positions"].get("P1") == 5000.0
    assert p2["unsettled_delisting_positions"] == ["P1"]
    assert "delist_unsettled" in p2["reason_codes"]
    assert p2["verdict"] == "PARTIAL"
    # 退市后仍持有 P1，按最后原始收盘 10 盯市（不是 0、不是强平现金）
    last = p2["nav"][-1]
    assert last["positions"]["P1"]["shares"] == 5000.0
    assert last["positions"]["P1"]["stale"] is True
    assert last["positions"]["P1"]["close"] == 10.0
    assert last["holdings_value"] >= 5000.0 * 10.0 - 0.01
    assert not any(t["stock_code"] == "P1" and t["side"] == "SELL" for t in p2["trades"])
    assert any(u["stock_code"] == "P1" and u["side"] == "SELL" and u["reason"] == "missing_bar" for u in p2["unfilled_orders"])
    _assert_nav_identity(p2)


def test_portfolio_replay_deterministic():
    data = pf_fixture()
    run = run_backtest(_pf_defn(), data)
    ok = replay_run(run, data)
    assert ok["status"] == "REPLAY_OK" and ok["expected_result_hash"] == ok["actual_result_hash"]
    # 同定义再跑一次 hash 相同（不含 generated_at）
    again = run_backtest(_pf_defn(), data)
    assert again["result_hash"] == run["result_hash"] and again["run_id"] == run["run_id"]


def test_rights_declined_in_portfolio_logs_no_new_shares():
    action = CorporateActionEvent("P1", dt.date(2020, 7, 15), rights_ratio=0.1, rights_price=5.0,
                                  evidence_id="pf-rights")
    data = pf_fixture(actions=(action,))
    p = run_backtest(_pf_defn(), data)["payload"]
    rights_logs = [e for e in p["corporate_action_log"] if e.get("type") == "rights_declined"]
    assert len(rights_logs) == 1 and rights_logs[0]["stock_code"] == "P1"
    assert rights_logs[0]["entitled_shares"] == 5000.0
    assert p["final_positions"].get("P1") == 5000.0 or p["final_positions"].get("P1") is not None
    # 未认购不新增股份：P1 持仓股数仍为 5000（第二次调仓仍 target P1/P2，价格未变 → 股数不变）
    assert p["final_positions"]["P1"] == 5000.0
    _assert_nav_identity(p)


def test_fee_helper_effective_dates_min_commission_and_missing_schedule():
    sched = _normalize_fee_schedule(DEFAULT_FEE_SCHEDULE)
    before = fee_for_trade("SELL", 10_000.0, dt.date(2023, 8, 27), sched)
    after = fee_for_trade("SELL", 10_000.0, dt.date(2023, 8, 28), sched)
    assert before["stamp_duty"] == pytest.approx(10.0)   # 0.1%
    assert after["stamp_duty"] == pytest.approx(5.0)     # 0.05%
    assert before["commission"] == pytest.approx(5.0)     # 10,000*0.00025=2.5 < 最低 5 元
    big = fee_for_trade("BUY", 100_000.0, dt.date(2024, 1, 2), sched)
    assert big["commission"] == pytest.approx(25.0)       # 0.025% 高于最低佣金
    # 最低佣金 5 元
    small = fee_for_trade("BUY", 1_000.0, dt.date(2024, 1, 2), sched)
    assert small["commission"] == 5.0 and small["stamp_duty"] == 0.0
    # 缺适用日期条目 → 抛错，不默认 0
    only_after = _normalize_fee_schedule([{"effective_from": "2023-08-28", "commission_rate": 0.001,
                                           "min_commission": 5.0, "stamp_duty_sell": 0.001, "transfer_fee_rate": 0.0}])
    with pytest.raises(PolicyViolation):
        fee_for_trade("BUY", 10_000.0, dt.date(2023, 8, 27), only_after)


def test_nav_metrics_sharpe_drawdown_benchmark_turnover_and_cost():
    # 手工净值序列：100 → 104 → 99 → 107 → 112；基准 100 → 101 → 100 → 103 → 106
    nav = [100.0, 104.0, 99.0, 107.0, 112.0]
    bench = [100.0, 101.0, 100.0, 103.0, 106.0]
    rows = [
        {"trade_date": f"2020-01-0{i + 2}", "nav": n, "benchmark_nav": b,
         "turnover_ratio": t, "cost": c}
        for i, (n, b, t, c) in enumerate(zip(nav, bench, [0.1, 0.2, 0.05, 0.2, 0.0], [1.0, 2.0, 0.5, 2.0, 0.0], strict=True))
    ]
    m = compute_nav_metrics(rows, initial_cash=100.0, benchmark_basis="total_return_index")
    assert m["cumulative_return"] == pytest.approx(0.12)
    assert m["annualized_return"] == pytest.approx((112 / 100) ** (252 / 5) - 1, rel=1e-9)
    assert m["max_drawdown"] == pytest.approx(99 / 104 - 1, abs=1e-9)  # 峰值 104 → 99 回撤
    assert m["sharpe"] is not None and m["annualized_volatility"] > 0
    assert m["benchmark_cumulative_return"] == pytest.approx(0.06)
    assert m["excess_cumulative_return"] == pytest.approx(0.06)
    assert m["tracking_error"] is not None and m["information_ratio"] is not None
    assert m["total_turnover_ratio"] == pytest.approx(0.55)
    assert m["total_cost"] == pytest.approx(5.5)
    assert m["cost_drag"] == pytest.approx(5.5 / (sum(nav) / 5))
    assert m["benchmark_price_index_only"] is False
    # 价格指数基准必须显式标 PRICE_INDEX_ONLY
    m2 = compute_nav_metrics(rows, initial_cash=100.0, benchmark_basis="price_index")
    assert m2["benchmark_price_index_only"] is True and "PRICE_INDEX_ONLY_BENCHMARK" in m2["warnings"]


def test_staging_builds_st_intervals_from_daily_is_st_without_unpack_error():
    days = ["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08"]
    prices_df = pd.DataFrame([
        {"stock_code": "600001", "date": d, "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
         "preclose": 10.0, "volume": 1_000_000.0, "amount": 10_000_000.0,
         "adjustflag": "raw", "tradestatus": 1, "is_st": 1 if i in (1, 2) else 0}
        for i, d in enumerate(days)
    ])
    securities_df = pd.DataFrame([
        # listing_date 为空、ipo_date 有值：退市/非上市股必须能 fallback 出上市日
        {"stock_code": "600001", "name": "测试", "exchange": "SSE", "listing_date": None,
         "ipo_date": "1997-06-12", "out_date": None, "bs_name": None, "is_listed": True},
    ])
    sd = StagingData(prices_df=prices_df, securities_df=securities_df)
    sec = sd.security("600001")
    assert sec.listing_date == dt.date(1997, 6, 12)  # 不再因 listing_date 为空而丢身份
    assert sec.is_st_as_of(dt.date(2020, 1, 2)) is False
    assert sec.is_st_as_of(dt.date(2020, 1, 3)) is True
    assert sec.is_st_as_of(dt.date(2020, 1, 6)) is True
    assert sec.is_st_as_of(dt.date(2020, 1, 7)) is False
    # 日频 is_st 压缩成 1 个连续区间（不是 list-of-tuple 解包崩溃）
    assert len(sec.status_intervals) == 1
    assert sec.status_intervals[0].effective_from == dt.date(2020, 1, 3)
    assert sec.status_intervals[0].effective_to == dt.date(2020, 1, 7)
    # 非 ST 段与 ST 段之外均无资格误判
    assert sd.price_bar("600001", dt.date(2020, 1, 3)).is_st is True
    assert sd.price_bar("600001", dt.date(2020, 1, 2)).is_st is False


def test_staging_adapter_maps_raw_rows_limits_and_rejects_qfq():
    prices_df = pd.DataFrame([
        {"stock_code": "600001", "date": "2020-01-02", "open": 10.0, "high": 10.5, "low": 9.8,
         "close": 10.2, "preclose": 10.0, "volume": 1_000_000.0, "amount": 10_000_000.0,
         "adjustflag": "3", "tradestatus": 1, "is_st": 0},
        {"stock_code": "600001", "date": "2020-01-03", "open": 10.2, "high": 10.8, "low": 10.0,
         "close": 10.6, "preclose": 10.2, "volume": 1_200_000.0, "amount": 12_000_000.0,
         "adjustflag": "3", "tradestatus": 1, "is_st": 0},
    ])
    securities_df = pd.DataFrame([
        {"stock_code": "600001", "exchange": "SSE", "ipo_date": "1997-06-12", "out_date": None,
         "bs_name": "演示证券"},
    ])
    sd = StagingData(prices_df=prices_df, securities_df=securities_df)
    assert sd.trading_dates() == [dt.date(2020, 1, 2), dt.date(2020, 1, 3)]
    bar = sd.price_bar("600001", dt.date(2020, 1, 2))
    assert bar is not None and bar.pre_close == 10.0 and bar.adjust == "raw"
    assert bar.up_limit == pytest.approx(11.0) and bar.down_limit == pytest.approx(9.0)  # 主板 10%
    assert sd.security("600001").listing_date == dt.date(1997, 6, 12)
    assert "limits_derived_from_preclose_and_board_st_approx" in sd.staging_warnings
    assert sd.snapshot_manifest()["counts"]["prices"] == 2
    # qfq/hfq 行直接拒绝
    qfq_df = prices_df.copy()
    qfq_df.loc[0, "adjustflag"] = "2"
    with pytest.raises(RawPriceRequiredError):
        StagingData(prices_df=qfq_df, securities_df=securities_df)


def test_provisional_and_unresolved_events_not_accrued_with_status_flags_logged():
    # 与 total_return 同源：provisional 冲突现金/送转→不入账，NAV 与无事件基线一致
    provisional_actions = (
        CorporateActionEvent("P1", dt.date(2020, 6, 15), cash_per_share=0.50,
                             status="provisional", flags=("cash_source_conflict",), evidence_id="prov-cash"),
        CorporateActionEvent("P1", dt.date(2020, 7, 15), bonus_per_share=0.10,
                             status="provisional", flags=("share_source_conflict",), evidence_id="prov-share"),
    )
    base = run_backtest(_pf_defn(), pf_fixture())["payload"]
    prov_data = pf_fixture(actions=provisional_actions)
    p = run_backtest(_pf_defn(), prov_data)["payload"]
    assert p["final_positions"] == base["final_positions"]
    assert p["nav"][-1]["nav"] == pytest.approx(base["nav"][-1]["nav"], abs=0.01)
    assert p["trades"] == base["trades"]
    skipped = [e for e in p["corporate_action_log"] if e.get("applied") is False]
    assert len(skipped) == 2 and all(e["stock_code"] == "P1" for e in skipped)
    assert {e["status"] for e in skipped} == {"provisional"}
    assert all(e["flags"] for e in skipped)
    assert all(e["reason"] == "action_partial_or_conflicting" for e in skipped)
    assert not any(e.get("type") in ("cash_dividend", "bonus_or_transfer") for e in p["corporate_action_log"])
    assert "corporate_action_partial_event" in p["reason_codes"]
    assert p["verdict"] == "PARTIAL"
    assert p["long_term_claim_eligible"] is False
    _assert_nav_identity(p)
    # 同一事件在事件研究总回报里也是 UNPROVABLE（口径统一）
    tr = interval_total_return(prov_data, "P1", dt.date(2020, 6, 2), dt.date(2020, 7, 31))
    assert tr["status"] == "UNPROVABLE" and tr["reason"] == "action_events_partial"

    # 配股 subscribe 缺价 unresolved → 不入账 + corporate_action_unresolved_event
    unresolved = CorporateActionEvent("P1", dt.date(2020, 6, 15), rights_ratio=0.2,
                                      rights_price=None, status="unresolved",
                                      flags=("rights_price_missing",), evidence_id="rights-unresolved")
    defn_sub = _pf_defn()
    defn_sub["execution"] = {"rights_policy": "subscribe", "require_limit_data": True}
    data_u = pf_fixture(actions=(unresolved,))
    pu = run_backtest(defn_sub, data_u)["payload"]
    assert pu["final_positions"] == base["final_positions"]
    assert pu["nav"][-1]["nav"] == pytest.approx(base["nav"][-1]["nav"], abs=0.01)
    sk = [e for e in pu["corporate_action_log"] if e.get("applied") is False]
    assert len(sk) == 1 and sk[0]["status"] == "unresolved"
    assert "rights_price_missing" in sk[0]["policy_flags"]
    assert "corporate_action_unresolved_event" in pu["reason_codes"]
    assert pu["verdict"] == "PARTIAL" and pu["long_term_claim_eligible"] is False
    tr_u = interval_total_return(data_u, "P1", dt.date(2020, 6, 2), dt.date(2020, 7, 31), rights_policy="subscribe")
    assert tr_u["status"] == "UNPROVABLE"


def test_announcement_after_event_not_accrued_and_missing_date_disclosed():
    baseline_actions: tuple[CorporateActionEvent, ...] = ()
    base = run_backtest(_pf_defn(), pf_fixture(actions=baseline_actions))["payload"]
    # 公告日晚于除权日：除权时不可知 → 不入账、PARTIAL、log 标注
    late = CorporateActionEvent("P1", dt.date(2020, 6, 15), cash_per_share=0.50,
                                announcement_date=dt.date(2020, 6, 20), evidence_id="late-ann")
    late_data = pf_fixture(actions=(late,))
    p = run_backtest(_pf_defn(), late_data)["payload"]
    assert p["nav"][-1]["nav"] == pytest.approx(base["nav"][-1]["nav"], abs=0.01)
    assert p["final_positions"] == base["final_positions"]
    skipped = [e for e in p["corporate_action_log"] if e.get("applied") is False]
    assert len(skipped) == 1 and skipped[0]["reason"] == "announcement_after_event"
    assert skipped[0]["announcement_date"] == "2020-06-20"
    assert "announcement_after_event" in p["reason_codes"]
    assert p["verdict"] == "PARTIAL" and p["long_term_claim_eligible"] is False
    tr = interval_total_return(late_data, "P1", dt.date(2020, 6, 2), dt.date(2020, 6, 30))
    assert tr["status"] == "UNPROVABLE" and tr["reason"] == "announcement_after_event"
    # 公告日缺失：可保守按 ex_date 入账，但必须 log flag + warning + count（不阻断但披露）
    no_ann = CorporateActionEvent("P1", dt.date(2020, 6, 15), cash_per_share=0.50,
                                  announcement_date=None, evidence_id="no-ann")
    p2 = run_backtest(_pf_defn(), pf_fixture(actions=(no_ann,)))["payload"]
    assert p2["nav"][-1]["nav"] > base["nav"][-1]["nav"] + 2000.0  # 5000 股 × 0.50 = 2500 现金入账
    entries = [e for e in p2["corporate_action_log"] if e.get("applied") is True]
    assert len(entries) == 1 and entries[0]["type"] == "cash_dividend"
    assert "announcement_date_missing" in entries[0]["flags"]
    assert entries[0]["announcement_date"] is None
    assert "ACTION_ANNOUNCEMENT_DATE_MISSING" in p2["warnings"]
    assert p2["counts"]["announcement_date_missing_events"] == 1
    _assert_nav_identity(p2)


def test_demo_long_term_gate_requires_certified_and_total_return_benchmark():
    base = build_demo_market()
    clean = run_backtest(demo_definition("portfolio"), base)
    assert clean["verdict"] == "CERTIFIED", clean["reason_codes"]
    cp = clean["payload"]
    assert cp["long_term_claim_eligible"] is True
    assert cp["long_term_blockers"] == []
    assert cp["benchmark_basis"] == "total_return_index"
    assert cp["metrics"]["excess_cumulative_return"] is not None
    assert cp["metrics"]["information_ratio"] is not None
    assert cp["counts"]["rebalances_executed"] == 3
    assert cp["counts"]["corporate_action_skipped"] == 0
    # 同一组合若基准改为价格指数：不得 CERTIFIED、不得输出 excess/IR、不得长期宣称
    p = base.snapshot_payload()
    bench_px = {
        bid: [dataclasses.replace(pt, is_total_return=False) for pt in pts]
        for bid, pts in p["benchmarks"].items()
    }
    px_data = SyntheticBacktestData(
        calendar=p["trading_dates"], securities=p["securities"], prices=p["prices"],
        corporate_actions=p["corporate_actions"], terminals=p["terminals"],
        financial=p["financial_observations"], industry=p["industry_observations"],
        shares=p["share_observations"], benchmarks=bench_px,
    )
    run_px = run_backtest(demo_definition("portfolio"), px_data)
    pp = run_px["payload"]
    assert run_px["verdict"] == "PARTIAL"
    assert "price_index_only_benchmark" in run_px["reason_codes"]
    m = pp["metrics"]
    assert m["benchmark_price_index_only"] is True and m["excess_comparable"] is False
    assert m["excess_cumulative_return"] is None and m["excess_annualized_return"] is None
    assert m["tracking_error"] is None and m["information_ratio"] is None
    assert "NOT_TOTAL_RETURN_COMPARABLE" in m["warnings"]
    assert pp["long_term_claim_eligible"] is False
    assert any("benchmark_basis=price_index" in b for b in pp["long_term_blockers"])
    assert any("verdict=PARTIAL" in b for b in pp["long_term_blockers"])


def test_default_fee_schedule_transfer_and_stamp_dates():
    sched = _normalize_fee_schedule(DEFAULT_FEE_SCHEDULE)
    before_2022 = fee_for_trade("SELL", 10_000.0, dt.date(2022, 4, 28), sched)
    after_2022 = fee_for_trade("SELL", 10_000.0, dt.date(2022, 4, 29), sched)
    assert before_2022["transfer_fee"] == pytest.approx(0.2)   # 0.002% 双向
    assert after_2022["transfer_fee"] == pytest.approx(0.1)    # 0.001%
    assert before_2022["stamp_duty"] == pytest.approx(10.0) and after_2022["stamp_duty"] == pytest.approx(10.0)
    assert after_2022["commission"] == pytest.approx(5.0)      # 最低 5 元
    after_2023 = fee_for_trade("SELL", 10_000.0, dt.date(2023, 8, 28), sched)
    assert after_2023["stamp_duty"] == pytest.approx(5.0) and after_2023["transfer_fee"] == pytest.approx(0.1)


def test_max_drawdown_measured_from_initial_capital():
    rows = [
        {"trade_date": "2020-01-02", "nav": n, "benchmark_nav": b, "turnover_ratio": 0.0, "cost": 0.0}
        for n, b in zip([80.0, 90.0, 95.0], [100.0, 100.0, 100.0], strict=True)
    ]
    m = compute_nav_metrics(rows, initial_cash=100.0, benchmark_basis="total_return_index")
    # 首日即亏损 20%：MDD 必须从初始资金起算，而不是从首日净值 80 起算得到 0
    assert m["max_drawdown"] == pytest.approx(-0.20, abs=1e-12)


def test_liquidity_cap_buy_intended_shares_and_sell_remainder():
    # 买入：P1 当日 volume=10,000，cap=5%→500 股；目标 5000 股 → filled 500, intended 5000, 余 4500 记 liquidity
    data_b = pf_fixture(overrides={("P1", dt.date(2020, 6, 2)): {"volume": 10_000.0}})
    defn = _pf_defn()
    defn["portfolio"]["max_participation_pct"] = 0.05
    pb = run_backtest(defn, data_b)["payload"]
    buys_p1 = [t for t in pb["trades"] if t["stock_code"] == "P1" and t["side"] == "BUY" and t["trade_date"] == "2020-06-02"]
    assert len(buys_p1) == 1 and buys_p1[0]["intended_shares"] == 5000.0 and buys_p1[0]["filled_shares"] == 500.0
    liq = [u for u in pb["unfilled_orders"] if u["stock_code"] == "P1" and u["side"] == "BUY" and u["reason"] == "liquidity"]
    assert any(u["intended_shares"] == pytest.approx(4500.0) for u in liq)
    _assert_nav_identity(pb)
    # 卖出：P1 出局目标清仓 5000 股，E2 volume=10,000，cap=500；filled 500，余 4500 记 liquidity 且保留持仓
    data_s = pf_fixture(restate_p1=True, overrides={("P1", dt.date(2020, 9, 2)): {"volume": 10_000.0}})
    ps = run_backtest(defn, data_s)["payload"]
    sells_p1 = [t for t in ps["trades"] if t["stock_code"] == "P1" and t["side"] == "SELL" and t["trade_date"] == "2020-09-02"]
    assert len(sells_p1) == 1 and sells_p1[0]["filled_shares"] == 500.0
    s_liq = [u for u in ps["unfilled_orders"] if u["stock_code"] == "P1" and u["side"] == "SELL" and u["reason"] == "liquidity"]
    assert any(u["intended_shares"] == pytest.approx(4500.0) for u in s_liq)
    assert ps["final_positions"].get("P1") == 4500.0
    _assert_nav_identity(ps)
    # 不设上限必须显式披露 UNCONSTRAINED_LIQUIDITY
    pnone = run_backtest(_pf_defn(), pf_fixture())["payload"]
    assert pnone["policies"]["max_participation_pct"] is None
    assert "UNCONSTRAINED_LIQUIDITY" in pnone["warnings"]


def test_staging_status_missing_flags_and_financial_observation_kind_contract():
    prices_df = pd.DataFrame([
        {"stock_code": "600001", "date": "2020-01-02", "open": 10.0, "high": 10.2, "low": 9.8,
         "close": 10.0, "preclose": 10.0, "volume": 1_000_000.0, "amount": 10_000_000.0,
         "adjustflag": "raw", "tradestatus": 1, "is_st": 0},
        {"stock_code": "600001", "date": "2020-01-03", "open": 10.0, "high": 10.2, "low": 9.8,
         "close": 10.0, "preclose": 10.0, "volume": 1_000_000.0, "amount": 10_000_000.0,
         "adjustflag": "raw", "tradestatus": 1, "is_st": 0},
    ])
    securities_df = pd.DataFrame([
        {"stock_code": "600001", "name": "测试", "exchange": "SSE", "listing_date": "1997-06-12",
         "ipo_date": None, "out_date": None, "bs_name": None, "is_listed": True},
    ])
    sd = StagingData(prices_df=prices_df, securities_df=securities_df)
    # 全部 is_st=0 / 全部 tradestatus=1 且无 status_known 列：无法区分"真的非ST/未停牌"与"数据缺失"
    # → 逐股 known 集合为空，整体不可用（legacy 无 status_known 的安全默认）
    assert sd.st_known_codes == set() and sd.suspend_known_codes == set()
    assert sd.st_status_available is False and sd.suspend_status_available is False
    assert "ST_STATUS_UNAVAILABLE" in sd.staging_warnings and "SUSPEND_STATUS_UNAVAILABLE" in sd.staging_warnings
    rule = {"name": "r", "match": "all", "conditions": [{"field": "stock.roic_nopat", "op": ">=", "value": 0.0}],
            "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}
    cls = classify_universe(sd, dt.date(2020, 1, 2), rule=rule)
    assert cls["status_gaps"] == ["st_status_unavailable", "suspend_status_unavailable"]
    assert cls["counts"]["A"] == 0 and cls["counts"]["B"] == 0 and cls["counts"]["U"] == 1
    assert cls["entries"][0]["group"] == "U"
    # 组合侧同样不得假绿：无目标 → no_execution + status gap → FAIL；long_term false
    pf = run_backtest({
        "mode": "portfolio", "rule": rule,
        "formation": {"dates": ["2020-01-02"]}, "benchmark_id": "BM",
        "portfolio": {"initial_cash": 100_000.0, "fee_schedule": ZERO_FEE, "max_participation_pct": None},
    }, sd)
    assert "st_status_unavailable" in pf["reason_codes"] and "suspend_status_unavailable" in pf["reason_codes"]
    assert pf["verdict"] == "FAIL" and pf["payload"]["long_term_claim_eligible"] is False
    # 财务 staging 必须带 observation_kind；缺失/空 → 安全拒绝，不把快报当年报
    fin_flags = {
        "usable_pit_candidate": True, "period_report_flag": "official_periodic_report",
        "review_status": "usable_pit_candidate", "ambiguous_same_day": False,
        "quarantine_reason": "", "first_disclosure_status": "original_confirmed",
    }
    fin_base = {
        "stock_code": "600001", "statement": "income_statement", "report_date": "2019-12-31",
        "field_name": "operating_profit", "value": 100.0, "available_at": "2020-04-20 08:00:00",
        **fin_flags,
    }
    fin_no_kind = pd.DataFrame([fin_base])
    with pytest.raises(DataContractError):
        StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=fin_no_kind)
    fin_null_kind = pd.DataFrame([{**fin_base, "observation_kind": None}])
    with pytest.raises(DataContractError):
        StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=fin_null_kind)
    fin_ok = pd.DataFrame([{**fin_base, "observation_kind": "annual_report"}])
    sd_ok = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=fin_ok)
    obs = sd_ok.financial_at("600001", dt.date(2019, 12, 31), dt.datetime(2020, 5, 1, 15, 0), certified_only=False)
    assert obs["operating_profit"].observation_kind == "annual_report"


def _staging_prices_secs(codes=("600001", "600002", "600003", "600004"), *, status_rows=None):
    rows = []
    for code in codes:
        for day in ("2020-01-02", "2020-01-03"):
            base = {
                "stock_code": code, "date": day, "open": 10.0, "high": 10.1, "low": 9.9,
                "close": 10.0, "preclose": 10.0, "volume": 1_000_000.0,
                "amount": 10_000_000.0, "adjustflag": "raw",
            }
            rows.append({**base, **(status_rows(code, day) if status_rows else {})})
    prices_df = pd.DataFrame(rows)
    securities_df = pd.DataFrame([
        {"stock_code": code, "name": code, "exchange": "SSE", "listing_date": "1997-06-12",
         "ipo_date": None, "out_date": None, "bs_name": None, "is_listed": True}
        for code in codes
    ])
    return prices_df, securities_df


def test_per_stock_status_known_mixed_source_fails_closed_unknown_stocks():
    """P0 R1：混合源——1 只 Baostock 已知 + 3 只无 status_known 硬编码 0/1 → 后 3 只逐股 U，不得假当非ST。"""
    codes = ("600001", "600002", "600003", "600004")

    def st_rows(code, day):
        if code == "600001":
            # Baostock：逐行 status_known=true，01-03 为已知 ST；01-02 已知非 ST
            return {"tradestatus": 1, "is_st": 1 if day == "2020-01-03" else 0,
                    "status_known": True, "status_source": "baostock"}
        # Alpha/DB：无状态来源，硬编码 0/1 但 status_known=false（root 版为 NULL）
        return {"tradestatus": 1, "is_st": 0, "status_known": False, "status_source": "unknown"}

    prices_df, securities_df = _staging_prices_secs(codes, status_rows=st_rows)
    sd = StagingData(prices_df=prices_df, securities_df=securities_df)
    assert sd.st_known_codes == {"600001"} and sd.suspend_known_codes == {"600001"}
    assert sd.st_status_available is True and sd.suspend_status_available is True  # dataset has some known
    assert any(w.startswith("ST_STATUS_PARTIAL:1/4") for w in sd.staging_warnings)
    assert any(w.startswith("SUSPEND_STATUS_PARTIAL:1/4") for w in sd.staging_warnings)
    rule = {"name": "r", "match": "all", "conditions": [{"field": "stock.roic_nopat", "op": ">=", "value": 0.0}],
            "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}
    cls = classify_universe(sd, dt.date(2020, 1, 2), rule=rule)
    by = {e["stock_code"]: e for e in cls["entries"]}
    for code in ("600002", "600003", "600004"):
        assert by[code]["group"] == "U"
        assert set(by[code]["status_gaps"]) == {"st_status_unavailable", "suspend_status_unavailable"}
    # 已知非ST 的 600001 无状态 gap（它因缺财务/行业而 U，但不是状态未知）
    assert "st_status_unavailable" not in by["600001"].get("status_gaps", [])
    assert "suspend_status_unavailable" not in by["600001"].get("status_gaps", [])
    assert cls["status_gap_counts"] == {"st_status_unavailable": 3, "suspend_status_unavailable": 3}
    # Baostock 已知 ST 日：include_st=False → 600001 按 E(st) 排除；未知三只仍 U（不是 E/A）
    cls_st = classify_universe(sd, dt.date(2020, 1, 3), rule=rule)
    by_st = {e["stock_code"]: e for e in cls_st["entries"]}
    assert by_st["600001"]["group"] == "E" and by_st["600001"]["exclusion_reason"] == "st"
    for code in ("600002", "600003", "600004"):
        assert by_st[code]["group"] == "U" and by_st[code]["status_gaps"]
    # R3：include_st=True / include_suspended=True 不能绕过未知三只；已知 ST 的 600001 才可交易（不因 ST 被 E）
    rule_allow = {"name": "r", "match": "all", "conditions": [{"field": "stock.roic_nopat", "op": ">=", "value": 0.0}],
                  "eligible": {"include_st": True, "include_suspended": True, "min_listing_years": 1}}
    cls_allow = classify_universe(sd, dt.date(2020, 1, 3), rule=rule_allow)
    by_allow = {e["stock_code"]: e for e in cls_allow["entries"]}
    assert by_allow["600001"]["group"] != "E"  # 已知 ST 允许 → 进入规则求值（缺财务为 U）
    for code in ("600002", "600003", "600004"):
        assert by_allow[code]["group"] == "U"
        assert set(by_allow[code]["status_gaps"]) == {"st_status_unavailable", "suspend_status_unavailable"}


def test_industry_staging_missing_evidence_columns_quarantines_rows_without_crash():
    """P1 R4：缺证据列不整表崩；白名单 basis 缺证据逐行隔离；非白名单 basis P 排除；L 可读。"""
    codes = ("600001", "600002", "600003")
    prices_df, securities_df = _staging_prices_secs(codes)
    base_ind = {
        "report_date": "2019-12-31", "taxonomy": "capco_association", "taxonomy_version": "capco_association_v1",
        "level1_code": "C1", "level1_name": "C1", "level2_code": "C101", "level2_name": "C1细类",
        "available_at": "2020-04-30 08:00:00", "source": "test",
    }
    # (a) 缺 statutory_deadline / actual_announcement_at / announcement_evidence_ref 三列
    ind_missing_cols = pd.DataFrame([
        {**base_ind, "stock_code": "600001", "availability_basis": "max_statutory_and_announcement", "certified": True},
        {**base_ind, "stock_code": "600002", "availability_basis": "statutory_deadline_plus_frd_unverified", "certified": True},
    ])
    sd_a = StagingData(prices_df=prices_df, securities_df=securities_df, industry_df=ind_missing_cols,
                       certify_industry=True)
    assert sd_a.industry_quarantined_rows == 1
    assert any("industry_rows_quarantined_incomplete_or_invalid_evidence:1" in w for w in sd_a.staging_warnings)
    assert sd_a._industry_by_code.get("600001", []) == []
    assert [o.stock_code for o in sd_a._industry_by_code.get("600002", [])] == ["600002"]
    assert sd_a.industry_as_of("600001", dt.datetime(2020, 5, 1, 15, 0), taxonomy="capco_association", certified_only=True) is None
    assert sd_a.industry_as_of("600002", dt.datetime(2020, 5, 1, 15, 0), taxonomy="capco_association", certified_only=True) is None
    assert sd_a.industry_as_of("600002", None, taxonomy="capco_association", allow_latest=True) is not None  # 非白名单仅 L 可读
    # (b) 三列齐全：完整证据 basis 可 pit_verified；缺 evidence_ref 的行被隔离；非白名单 basis 排除
    ind_full = pd.DataFrame([
        {**base_ind, "stock_code": "600001", "availability_basis": "max_statutory_and_announcement",
         "certified": True, "statutory_deadline": "2020-04-30",
         "actual_announcement_at": "2020-04-20 08:00:00", "announcement_evidence_ref": "EV-600001-2019"},
        {**base_ind, "stock_code": "600002", "availability_basis": "max_statutory_and_announcement",
         "certified": True, "statutory_deadline": "2020-04-30",
         "actual_announcement_at": "2020-04-20 08:00:00", "announcement_evidence_ref": ""},
        {**base_ind, "stock_code": "600003", "availability_basis": "statutory_deadline_plus_frd_unverified",
         "certified": True},
    ])
    sd_b = StagingData(prices_df=prices_df, securities_df=securities_df, industry_df=ind_full,
                       certify_industry=True)
    assert sd_b.industry_quarantined_rows == 1  # 600002 缺 announcement_evidence_ref 逐行隔离
    got = sd_b.industry_as_of("600001", dt.datetime(2020, 5, 1, 15, 0), taxonomy="capco_association", certified_only=True)
    assert got is not None and got.pit_verified is True and got.announcement_evidence_ref == "EV-600001-2019"
    assert sd_b.industry_as_of("600002", dt.datetime(2020, 5, 1, 15, 0), taxonomy="capco_association", certified_only=True) is None
    assert sd_b.industry_as_of("600003", dt.datetime(2020, 5, 1, 15, 0), taxonomy="capco_association", certified_only=True) is None
    assert sd_b.industry_as_of("600003", None, taxonomy="capco_association", allow_latest=True) is not None


def _n_fin(sd):
    return sum(len(v) for v in sd._financial.values())


def test_financial_staging_consumes_quarantine_and_usable_candidate_flags():
    """P1 R5：只允许 usable candidate + official/later annual；隔离/歧义/无候选行排除；缺列拒绝。"""
    codes = ("600001",)
    prices_df, securities_df = _staging_prices_secs(codes)
    base = {
        "stock_code": "600001", "statement": "income_statement", "report_date": "2019-12-31",
        "field_name": "operating_profit", "value": 100.0, "available_at": "2020-04-20 08:00:00",
        "observation_kind": "annual_report", "usable_pit_candidate": True,
        "period_report_flag": "official_periodic_report", "review_status": "usable_pit_candidate",
        "ambiguous_same_day": False, "quarantine_reason": "", "first_disclosure_status": "original_confirmed",
    }
    # 基线可入
    sd0 = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=pd.DataFrame([base]))
    assert sd0.financial_excluded_rows == 0 and len(sd0.financial) == 1
    obs = sd0.financial_at("600001", dt.date(2019, 12, 31), dt.datetime(2020, 5, 1, 15, 0))
    assert obs["operating_profit"].value == 100.0
    # 各类隔离/歧义/非候选 → 全部排除
    bad_cases = [
        {"usable_pit_candidate": False},
        {"usable_pit_candidate": True, "ambiguous_same_day": True},
        {"usable_pit_candidate": True, "review_status": "quarantined"},
        {"usable_pit_candidate": True, "quarantine_reason": "unit_anomaly"},
        {"usable_pit_candidate": True, "period_report_flag": "fast_report_or_early"},
        {"usable_pit_candidate": True, "first_disclosure_status": "unknown_frd_missing"},
        {"usable_pit_candidate": True, "observation_kind": "express_report"},
    ]
    for patch in bad_cases:
        row = {**base, **patch, "value": 777.0}
        sd = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=pd.DataFrame([row]))
        assert len(sd.financial) == 0 and sd.financial_excluded_rows == 1, patch
        assert sd.financial_at("600001", dt.date(2019, 12, 31), dt.datetime(2020, 5, 1, 15, 0)) == {}
        assert any(w.startswith("financial_rows_excluded_not_usable_pit_candidate:1") for w in sd.staging_warnings)
    # 可选 quarantine 列 True + usable True 也排除
    row_q = {**base, "quarantine": True, "value": 888.0}
    sd_q = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=pd.DataFrame([row_q]))
    assert len(sd_q.financial) == 0 and sd_q.financial_excluded_rows == 1
    # 缺任一标记列 → fail-closed（不明确旧语义），DataContractError
    for col in ("usable_pit_candidate", "period_report_flag", "review_status",
                "ambiguous_same_day", "quarantine_reason", "first_disclosure_status"):
        with pytest.raises(DataContractError):
            StagingData(prices_df=prices_df, securities_df=securities_df,
                        financial_df=pd.DataFrame([{k: v for k, v in base.items() if k != col}]))


@pytest.mark.parametrize("bad_patch", [
    {"usable_pit_candidate": False},
    {"ambiguous_same_day": True},
    {"review_status": "quarantined"},
    {"quarantine_reason": "unit_anomaly"},
    {"period_report_flag": "fast_report_or_early"},
    {"first_disclosure_status": "unknown_frd_missing"},
    {"observation_kind": "express_report"},
])
def test_financial_flag_parametrized_rows_excluded(bad_patch):
    prices_df, securities_df = _staging_prices_secs(("600001",))
    row = {
        "stock_code": "600001", "statement": "income_statement", "report_date": "2019-12-31",
        "field_name": "operating_profit", "value": 777.0, "available_at": "2020-04-20 08:00:00",
        "observation_kind": "annual_report", "usable_pit_candidate": True,
        "period_report_flag": "official_periodic_report", "review_status": "usable_pit_candidate",
        "ambiguous_same_day": False, "quarantine_reason": "", "first_disclosure_status": "original_confirmed",
        **bad_patch,
    }
    sd = StagingData(prices_df=prices_df, securities_df=securities_df, financial_df=pd.DataFrame([row]))
    assert len(sd.financial) == 0 and sd.financial_excluded_rows == 1, bad_patch
    assert sd.financial_at("600001", dt.date(2019, 12, 31), dt.datetime(2020, 5, 1, 15, 0)) == {}
    assert "financial_rows_excluded_not_usable_pit_candidate:1" in sd.staging_warnings
