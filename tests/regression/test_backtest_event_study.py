"""回测核心：A/B/U/E 事件研究、滚动/OOS、消融、退市结算、配股、回放/漂移反例。"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from app.core.backtest import (
    PolicyViolation,
    SecurityInfo,
    SyntheticBacktestData,
    interval_total_return,
    make_bar,
    replay_run,
    run_backtest,
    run_event_study,
)
from tests.regression.test_backtest_pit_panel import _rule, make_fixture

WALK_FORWARD = {
    "train_start": "2019-01-01", "train_end": "2020-12-31",
    "test_start": "2021-01-01", "test_end": "2021-12-31",
}


def _defn(**overrides):
    base = {
        "mode": "research_ab", "rule": _rule(), "benchmark_id": "BM",
        "good_outcome": {"kind": "beat_benchmark"},
        "formation": {"frequency": "annual", "start": "2019-01-01", "end": "2021-12-31", "holding_days": 40},
        "walk_forward": WALK_FORWARD, "rule_selected_on": "2020-12-31",
        "thresholds": {"min_A": 2, "min_B": 2, "max_u_ratio": 0.05, "max_unprovable_ratio": 0.05},
        "research": {"run_ablation": True},
    }
    base.update(overrides)
    return base


def test_rolling_cohorts_oos_roles_and_ablation_run():
    data = make_fixture(corrected=("S2", 2018))
    run = run_backtest(_defn(), data)
    payload = run["payload"]
    assert run["verdict"] == "CERTIFIED", run["reason_codes"]
    assert payload["formation_dates"] == ["2019-05-01", "2020-05-01", "2021-05-03"]
    roles = [c["sample_role"] for c in payload["cohorts"]]
    assert roles == ["in_sample", "in_sample", "oos"]
    assert payload["oos_summary"]["available"] is True
    assert payload["oos_summary"]["n_cohorts"] == 1
    assert payload["audit"]["lookahead_guard"] is True and payload["audit"]["latest_restated_used"] is False
    # 每个 cohort 的 A/B/U/E 对账；每个返回都在 T+1 开盘之后、exit 在 entry+39 交易日
    for c in payload["cohorts"]:
        cnt = c["counts"]
        assert cnt["universe_listed_asof"] == 6
        assert cnt["A"] + cnt["B"] + cnt["U"] + cnt["E"] == 6
        assert c["partition_ok"] is True
        entries = c["entries"]
        a_entries = [e for e in entries if e["group"] == "A"]
        b_entries = [e for e in entries if e["group"] == "B"]
        assert len(a_entries) == cnt["A"] and len(b_entries) == cnt["B"]
        for e in entries:
            if e["entry_date"]:
                assert dt.date.fromisoformat(e["entry_date"]) > dt.date.fromisoformat(c["formation_date"])
                assert e["entry_delay_days"] == 0
                assert dt.date.fromisoformat(e["exit_date"]) > dt.date.fromisoformat(e["entry_date"])
        assert c["metrics"]["density_A"] == pytest.approx(
            c["A"]["good_true_n"] / c["A"]["good_evaluable_n"], abs=1e-12
        )
        assert c["metrics"]["lift_A_vs_base"] == pytest.approx(
            c["metrics"]["density_A"] / c["metrics"]["base_density_A_plus_B"], abs=1e-12
        )
        assert c["metrics"]["ab_density_ratio"] == pytest.approx(
            c["metrics"]["density_A"] / c["metrics"]["density_B"], abs=1e-12
        )
        a_returns = sorted(e["gross_return"] for e in a_entries if e["return_status"] == "PROVABLE")
        if a_returns:
            assert c["A"]["median_return"] == pytest.approx(
                a_returns[len(a_returns) // 2] if len(a_returns) % 2 else (a_returns[len(a_returns) // 2 - 1] + a_returns[len(a_returns) // 2]) / 2
            )
    # 消融：每个条件各跑一次
    ablation = payload["ablation"]
    assert ablation["n_conditions"] == 2
    assert len(ablation["runs"]) == 2
    assert [r["removed_field"] for r in ablation["runs"]] == [
        "industry.roic_nopat_median_5y", "stock.roic_nopat",
    ]
    assert all("delta" in r and r["verdict"] in {"CERTIFIED", "PARTIAL", "INSUFFICIENT_SAMPLE", "FAIL", "SKIPPED"} for r in ablation["runs"])


def test_oos_guard_rejects_tuning_on_test_window_and_overlapping_train():
    data = make_fixture()
    bad_select = _defn(rule_selected_on="2021-06-01")  # 在 OOS 窗内选参
    with pytest.raises(PolicyViolation):
        run_backtest(bad_select, data)
    bad_overlap = _defn(walk_forward={**WALK_FORWARD, "train_end": "2021-01-01"})
    with pytest.raises(PolicyViolation):
        run_backtest(bad_overlap, data)
    good = _defn()
    run = run_backtest(good, data)
    assert run["verdict"] == "CERTIFIED"


def test_ablation_single_cohort_runs_per_condition():
    data = make_fixture()
    payload = run_event_study(
        data, rule=_rule(), formation_dates=["2019-05-01"], holding_days=40,
        benchmark_id="BM", run_ablation=True,
        min_A=2, min_B=2, max_u_ratio=0.05, max_unprovable_ratio=0.05,
    )
    assert len(payload["ablation"]["runs"]) == 2
    for r in payload["ablation"]["runs"]:
        assert r["removed_field"] in ("industry.roic_nopat_median_5y", "stock.roic_nopat")
        assert r["aggregate"] is not None
        assert r["aggregate"]["n_cohorts"] == 1


def test_delisted_holding_settled_is_provable_and_unsettled_is_unprovable():
    # S5 在 2019-06-14 退市（B 组，形成日 2019-05-01 仍上市、持有到 exit 约 2019-07-01）
    settled = make_fixture(delisting=("S5", dt.date(2019, 6, 14), True))
    d_a = _defn(walk_forward=None, run_ablation=False)
    payload = run_backtest(d_a, settled)["payload"]
    c = payload["cohorts"][0]
    b5 = next(e for e in c["entries"] if e["stock_code"] == "S5")
    assert b5["delisted_during_hold"] is True and b5["settled"] is True
    assert b5["return_status"] == "PROVABLE"
    assert c["B"]["delisted_n"] == 1 and c["B"]["delisted_settled_n"] == 1
    assert c["B"]["delisted_unsettled_n"] == 0
    assert payload["overall_verdict"] in ("CERTIFIED", "PARTIAL")

    missing = make_fixture(delisting=("S5", dt.date(2019, 6, 14), False))
    payload2 = run_backtest(d_a, missing)["payload"]
    c2 = payload2["cohorts"][0]
    b5m = next(e for e in c2["entries"] if e["stock_code"] == "S5")
    assert b5m["delisted_during_hold"] is True and b5m["settled"] is False
    assert b5m["return_status"] == "UNPROVABLE"
    assert b5m["return_reason"] == "delist_settlement_missing"
    assert b5m["gross_return"] is None  # 不填 0、不填最后价
    assert c2["B"]["delisted_unsettled_n"] == 1
    assert c2["B"]["return_unprovable_reasons"].get("delist_settlement_missing") == 1
    assert payload2["overall_verdict"] == "PARTIAL"
    assert "return_unprovable_ratio_above_threshold" in payload2["reason_codes"]
    # 退市样本确实在形成日池中（不是被当前状态提前剔除）
    assert "S5" in {e["stock_code"] for e in c["E"] + c["U"]} or any(e["stock_code"] == "S5" for e in c["entries"])


def _rights_data(*, rights_price: float | None = 5.0) -> SyntheticBacktestData:
    cal = [dt.date(2020, 1, 2), dt.date(2020, 1, 3), dt.date(2020, 1, 6)]
    sec = SecurityInfo(stock_code="R1", exchange="SSE", board="main", listing_date=dt.date(2015, 1, 5))
    prices = {
        "R1": [
            make_bar("R1", cal[0], open=10.0, high=10.0, low=10.0, close=10.0, pre_close=10.0,
                     up_limit=100.0, down_limit=0.01),
            make_bar("R1", cal[1], open=10.0, high=10.0, low=9.4, close=9.4, pre_close=10.0,
                     up_limit=100.0, down_limit=0.01),
            make_bar("R1", cal[2], open=9.4, high=9.6, low=9.4, close=9.5, pre_close=9.4,
                     up_limit=100.0, down_limit=0.01),
        ]
    }
    from app.core.backtest.contracts import CorporateActionEvent

    events = [CorporateActionEvent("R1", dt.date(2020, 1, 3), rights_ratio=0.15, rights_price=rights_price)]
    return SyntheticBacktestData(calendar=cal, securities=[sec], prices=prices, corporate_actions=events)


def test_rights_issue_decline_vs_subscribe_and_missing_price():
    data = _rights_data()
    lapse = interval_total_return(data, "R1", dt.date(2020, 1, 2), dt.date(2020, 1, 6), rights_policy="decline")
    exer = interval_total_return(data, "R1", dt.date(2020, 1, 2), dt.date(2020, 1, 6), rights_policy="subscribe")
    # 不认购：除权参考价下跌全部承担 → 9.5/10 - 1 = -5%
    assert lapse["status"] == "PROVABLE"
    assert lapse["gross_return"] == pytest.approx(9.5 / 10.0 - 1.0, abs=1e-9)
    # 认购：factor=((1+0.15)*9.4 - 0.15*5)/10 = 1.006；再乘 9.5/9.4 → 约 +1.68%
    assert exer["status"] == "PROVABLE"
    assert exer["gross_return"] == pytest.approx(1.006 * 9.5 / 9.4 - 1.0, abs=1e-6)
    assert exer["gross_return"] - lapse["gross_return"] > 0.06  # 配股认缴现金显著改变收益
    # 配股缺价：subscribe 不可算→UNPROVABLE；decline 仍可算（不认购不需要认缴价）
    missing = _rights_data(rights_price=None)
    assert interval_total_return(missing, "R1", dt.date(2020, 1, 2), dt.date(2020, 1, 6), rights_policy="subscribe")["status"] == "UNPROVABLE"
    assert interval_total_return(missing, "R1", dt.date(2020, 1, 2), dt.date(2020, 1, 6), rights_policy="decline")["status"] == "PROVABLE"


def test_replay_ok_and_data_drift_detected():
    data = make_fixture()
    run = run_backtest(_defn(rule=_rule(), walk_forward=None, run_ablation=False,
                             formation={"frequency": "annual", "start": "2019-01-01", "end": "2020-12-31", "holding_days": 40}), data)
    ok = replay_run(run, data)
    assert ok["status"] == "REPLAY_OK"
    # 修改一个在持有期内的价格 → 数据快照变 → 不得静默重放
    payload = data.snapshot_payload()
    changed_prices = {}
    for code, rows in payload["prices"].items():
        changed_prices[code] = [
            dataclasses.replace(b, close=b.close + 0.03) if (code == "S1" and b.trade_date == dt.date(2019, 5, 3)) else b
            for b in rows
        ]
    drifted = SyntheticBacktestData(
        calendar=payload["trading_dates"], securities=payload["securities"], prices=changed_prices,
        corporate_actions=payload["corporate_actions"], terminals=payload["terminals"],
        financial=payload["financial_observations"], industry=payload["industry_observations"],
        shares=payload["share_observations"], benchmarks=payload["benchmarks"],
    )
    drift = replay_run(run, drifted)
    assert drift["status"] == "DATA_DRIFT"
    assert drift["expected_snapshot_hash"] != drift["actual_snapshot_hash"]
    assert drift["actual_result_hash"] is None


def test_price_index_benchmark_is_labeled_not_total_return():
    data = make_fixture(benchmark_tr=False)
    payload = run_event_study(
        data, rule=_rule(), formation_dates=["2019-05-01"], holding_days=40, benchmark_id="BM",
        min_A=2, min_B=2, max_u_ratio=0.05, max_unprovable_ratio=0.05,
    )
    assert "PRICE_INDEX_ONLY_BENCHMARK" in payload["warnings"]
    c = payload["cohorts"][0]
    assert c["entries"][0]["benchmark_basis"] == "price_index"
    assert "PRICE_INDEX_ONLY_BENCHMARK" in c["warnings"]
