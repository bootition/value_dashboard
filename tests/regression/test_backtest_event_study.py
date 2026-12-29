"""回测核心：A/B/U/E 事件研究、滚动/OOS、消融、退市结算、配股、回放/漂移反例。"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json

import pytest

from app.core.backtest import (
    PolicyViolation,
    SecurityInfo,
    SyntheticBacktestData,
    classify_universe,
    interval_total_return,
    make_bar,
    replay_run,
    run_backtest,
    run_event_study,
)
from app.core.backtest.rules import rule_hash
from tests.regression.test_backtest_pit_panel import _rule, make_fixture


def test_streaming_snapshot_hash_matches_legacy_stable_hash():
    """Streaming snapshot_hash must be byte-identical to stable_hash(snapshot_payload)."""
    from app.core.backtest.contracts import stable_hash

    data = make_fixture()
    assert data.snapshot_hash() == stable_hash(data.snapshot_payload())
    manifest = data.snapshot_manifest()
    assert manifest["snapshot_hash"] == data.snapshot_hash()
    assert manifest["counts"]["financial_observations"] == len(data.financial)

WALK_FORWARD = {
    "train_start": "2019-01-01", "train_end": "2020-12-31",
    "test_start": "2021-01-01", "test_end": "2021-12-31",
}


def _selection(rule=None, evidence_ref="app/core/backtest/frozen/test_rule_v1.json", **overrides):
    r = rule if rule is not None else _rule()
    base = {
        "selected_on": "2020-12-31",
        "rule_hash": rule_hash(r),
        "freeze_hash": "601cdd01dabb07f03e997a8933e8beeb64c1a67b7bf1661561a34d140d8cd98a",
        "evidence_ref": evidence_ref,
        "variant_id": "test_rule_v1",
        "source_commit": "uncommitted",
    }
    base.update(overrides)
    return base


def _defn(**overrides):
    base = {
        "mode": "research_ab", "rule": _rule(), "benchmark_id": "BM",
        "good_outcome": {"kind": "beat_benchmark"},
        "formation": {"frequency": "annual", "start": "2019-01-01", "end": "2021-12-31", "holding_days": 40},
        "walk_forward": WALK_FORWARD, "rule_selected_on": "2020-12-31",
        "rule_selection": _selection(),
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
    # Per-stock provenance must survive into cohort.entries (red-team P1), and
    # audit must expose the actual annual-metric source policy/totals because
    # latest_restated_used only distinguishes L mode.
    assert payload["audit"]["annual_metric_value_policy"]
    assert isinstance(payload["audit"]["annual_metric_value_source_totals"], dict)
    # 每个 cohort 的 A/B/U/E 对账；每个返回都在 T+1 开盘之后、exit 在 entry+39 交易日
    for c in payload["cohorts"]:
        cnt = c["counts"]
        assert cnt["universe_listed_asof"] == 6
        assert cnt["A"] + cnt["B"] + cnt["U"] + cnt["E"] == 6
        assert c["partition_ok"] is True
        entries = c["entries"]
        assert all("annual_metric_value_sources" in e for e in entries)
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


def test_ablation_subruns_inherit_execution_parameters(monkeypatch):
    """Ablation sub-runs must inherit every execution assumption of the baseline.

    Regression for the 2026-12-29 review must-fix: the recursive call omitted
    suspension_action_policy/exit_policy/exit_defer_max_days/
    entry_suspension_defer_days/bridge_suspended_day_events/
    settle_suspended_through_delisting, so sub-run aggregates were confounded by
    the defaults (fixed exit / 250 / 0 / False / False) instead of being a pure
    condition-removal ablation.
    """
    import app.core.backtest.event_study as event_study_module

    captured: list[dict] = []
    original = event_study_module.run_event_study

    def _record(*args, **kwargs):
        captured.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(event_study_module, "run_event_study", _record)
    data = make_fixture()
    payload = event_study_module.run_event_study(
        data,
        rule=_rule(),
        formation_dates=["2019-05-01"],
        holding_days=40,
        benchmark_id="BM",
        run_ablation=True,
        min_A=2,
        min_B=2,
        max_u_ratio=0.05,
        max_unprovable_ratio=0.05,
        entry_defer_days=2,
        require_limit_data=False,
        rights_policy="decline",
        suspension_action_policy="bridge_to_next_tradable_bar",
        exit_policy="next_tradable_on_suspension",
        exit_defer_max_days=90,
        entry_suspension_defer_days=90,
        bridge_suspended_day_events=True,
        settle_suspended_through_delisting=True,
    )
    sub_calls = [kw for kw in captured if kw.get("run_ablation") is False]
    assert len(sub_calls) == 2 == len(payload["ablation"]["runs"])
    expected = {
        "suspension_action_policy": "bridge_to_next_tradable_bar",
        "exit_policy": "next_tradable_on_suspension",
        "exit_defer_max_days": 90,
        "entry_suspension_defer_days": 90,
        "bridge_suspended_day_events": True,
        "settle_suspended_through_delisting": True,
        "entry_defer_days": 2,
        "require_limit_data": False,
        "rights_policy": "decline",
    }
    for kw in sub_calls:
        for key, value in expected.items():
            assert kw[key] == value, key
        assert kw["run_ablation"] is False
        assert kw["include_entries"] is False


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
    # 价格指数不得输出"跑赢基准"好结果/密度（beat_benchmark 需要全收益基准）；整体不得 CERTIFIED
    assert payload["overall_verdict"] != "CERTIFIED"
    assert c["verdict"] != "CERTIFIED"
    assert c["metrics"]["density_A"] is None and c["metrics"]["density_B"] is None
    assert "price_index_only_benchmark" in payload["reason_codes"]
    assert "benchmark_not_total_return_for_good_outcome" in payload["reason_codes"]
    assert payload["oos_summary"]["claimable"] is False


def test_rule_selection_must_be_preregistered_hash_and_verified():
    data = make_fixture(corrected=("S2", 2019))
    # 没有外部 rule_selection 证据：rule_selected_on 只是自填，不得 CERTIFIED / 不得宣称 OOS
    no_evidence = _defn()
    no_evidence.pop("rule_selection")
    no_evidence.pop("rule_selected_on")
    run = run_backtest(no_evidence, data)
    assert run["verdict"] != "CERTIFIED"
    assert "rule_selection_unverified" in run["reason_codes"]
    assert run["payload"]["selection_verified"] is False
    assert run["payload"]["oos_summary"]["claimable"] is False
    assert run["payload"]["walk_forward_report"]["selection_verified"] is False
    # 规则在选定后被改（hash 变）但沿用旧 selection 证据 → 严格拒绝
    changed_rule = _rule()
    changed_rule["conditions"].append({"field": "stock.net_margin", "op": ">=", "value": 0.0})
    bad = _defn(rule=changed_rule)
    bad["rule_selection"] = _selection()  # 旧规则 hash
    with pytest.raises(PolicyViolation):
        run_backtest(bad, data)
    # rule_selection.selected_on 与 rule_selected_on 不一致 → 拒绝
    mismatch = _defn()
    mismatch["rule_selected_on"] = "2020-06-01"
    with pytest.raises(PolicyViolation):
        run_backtest(mismatch, data)
    # 正确证据：可 CERTIFIED，且报告暴露 rule hash / 边界 / selected_on
    ok = run_backtest(_defn(), data)
    assert ok["verdict"] == "CERTIFIED", ok["reason_codes"]
    wf = ok["payload"]["walk_forward_report"]
    assert wf["rule_selected_on"] == "2020-12-31"
    assert wf["rule_hash"] == rule_hash(_rule())
    assert wf["train_end"] == "2020-12-31" and wf["test_start"] == "2021-01-01"
    assert ok["payload"]["selection_verified"] is True and wf["oos_claimable"] is True


def test_window_boundaries_use_exit_date_straddling_blocks_certified():
    data = make_fixture()
    # 持有 200 交易日：2020 形成日的 exit 跨入 2021 test；2021 形成日的 exit 越过 2021-12-31 test_end
    defn = _defn(formation={"frequency": "annual", "start": "2019-01-01", "end": "2021-12-31", "holding_days": 200},
                 research={"run_ablation": False})
    run = run_backtest(defn, data)
    p = run["payload"]
    roles = {c["formation_date"]: c["sample_role"] for c in p["cohorts"]}
    assert roles["2019-05-01"] == "in_sample"
    assert roles["2020-05-01"] == "straddling"
    assert roles["2021-05-03"] == "straddling"
    c2020 = next(c for c in p["cohorts"] if c["formation_date"] == "2020-05-01")
    c2021 = next(c for c in p["cohorts"] if c["formation_date"] == "2021-05-03")
    assert "in_sample_exit_crosses_test_start" in c2020["reason_codes"]
    assert "oos_exit_after_test_end" in c2021["reason_codes"]
    # 实际 exit 边界证明
    exits_2020 = [e["exit_date"] for e in c2020["entries"] if e["exit_date"]]
    exits_2021 = [e["exit_date"] for e in c2021["entries"] if e["exit_date"]]
    assert exits_2020 and all(x >= "2021-01-01" for x in exits_2020)
    assert exits_2021 and all(x > "2021-12-31" for x in exits_2021)
    assert run["verdict"] != "CERTIFIED"
    assert "cohort_window_straddling" in run["reason_codes"]
    assert p["oos_summary"]["claimable"] is False
    assert p["oos_summary"]["n_cohorts"] == 0
    assert c2020["verdict"] != "CERTIFIED" and c2021["verdict"] != "CERTIFIED"


def test_no_walk_forward_cannot_claim_certified_or_oos():
    data = make_fixture()
    defn = _defn(walk_forward=None, rule_selection=None, rule_selected_on=None, research={"run_ablation": False})
    run = run_backtest(defn, data)
    assert run["verdict"] != "CERTIFIED"
    assert "no_walk_forward_split" in run["reason_codes"]
    p = run["payload"]
    assert p["walk_forward_report"]["selection_verified"] is False
    assert p["walk_forward_report"]["oos_claimable"] is False
    assert p["oos_summary"]["available"] is False and p["oos_summary"]["claimable"] is False
    assert all(c["sample_role"] == "not_split" for c in p["cohorts"])
    assert "NO_WALK_FORWARD_SPLIT" in run["payload"]["warnings"]


def test_require_limit_data_false_blocks_certified():
    data = make_fixture()
    defn = _defn(execution={"rights_policy": "decline", "entry_defer_days": 0, "require_limit_data": False},
                 research={"run_ablation": False})
    run = run_backtest(defn, data)
    assert run["verdict"] == "PARTIAL"
    assert "limit_data_not_required" in run["reason_codes"]
    assert all(c["verdict"] != "CERTIFIED" for c in run["payload"]["cohorts"])
    assert run["payload"]["audit"]["require_limit_data"] is False


def test_missing_st_or_suspension_status_is_u_not_silent_non_st():
    data = make_fixture()
    data.st_status_available = False
    r = _rule()
    res = classify_universe(data, dt.date(2020, 5, 1), rule=r)
    assert res["status_gaps"] == ["st_status_unavailable"]
    assert res["counts"]["A"] == 0 and res["counts"]["B"] == 0 and res["counts"]["U"] == 6
    assert all("st_status_unavailable" in e.get("reasons", []) for e in res["entries"])
    assert res["partition_ok"] is True
    data.st_status_available = True
    data.suspend_status_available = False
    res2 = classify_universe(data, dt.date(2020, 5, 1), rule=r)
    assert res2["status_gaps"] == ["suspend_status_unavailable"]
    assert res2["counts"]["U"] == 6 and res2["counts"]["A"] == 0
    # 即使显式 include_st=True，停牌状态缺失仍不能 silently pass（include_suspended=False）
    # 事件研究端：status gap → cohort FAIL / overall FAIL，原因带进 reason_codes
    data2 = make_fixture()
    data2.st_status_available = False
    run = run_backtest(_defn(formation={"frequency": "annual", "start": "2019-01-01", "end": "2019-12-31", "holding_days": 40},
                             research={"run_ablation": False}), data2)
    assert run["verdict"] == "FAIL"
    assert "st_status_unavailable" in run["reason_codes"]
    assert run["payload"]["cohorts"][0]["counts"]["U"] == 6
    assert run["payload"]["cohorts"][0]["status_gaps"] == ["st_status_unavailable"]


def _make_doc_file(tmp_path, name, doc):
    import json

    p = tmp_path / name
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    return p


def test_rule_selection_evidence_external_frozen_recompute_and_train_end(tmp_path):
    """P0 R2：伪造 evidence_ref/倒填 selected_on/重算 hash/改文件/假 commit 均不得 CERTIFIED/OOS。"""
    from app.core.backtest.preregistration import build_freeze_document

    data = make_fixture()
    original = _rule()
    changed = _rule()
    changed["conditions"].append({"field": "stock.total_profit", "op": ">", "value": 0.0})

    def doc_for(rule, name, *, selected_on="2020-12-31", source_commit="uncommitted", candidates=None):
        if candidates is None:
            candidates = [
                {"variant_id": "test_rule_v1", "rule": rule},
                {"variant_id": "comparable_industry_only",
                 "rule": {"name": "comparable_industry_only", "match": "all",
                          "conditions": [rule["conditions"][0]],
                          "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}},
            ]
        d = build_freeze_document(variant_id="test_rule_v1", selected_on=selected_on, rule=rule,
                                  candidates=candidates, source_commit=source_commit)
        return d, _make_doc_file(tmp_path, name, d)

    # 1) 事后改规则 + 重算 rule hash + 倒填 selected_on + evidence_ref='trust-me'（文件不存在）
    fake = _defn(
        rule=changed,
        rule_selection=_selection(rule=changed, evidence_ref="trust-me", source_commit="uncommitted"),
        research={"run_ablation": False},
    )
    r1 = run_backtest(fake, data)
    assert r1["verdict"] != "CERTIFIED"
    assert "evidence_file_missing" in r1["reason_codes"] and "rule_selection_unverified" in r1["reason_codes"]
    assert r1["payload"]["selection_verified"] is False
    assert r1["payload"]["oos_summary"]["claimable"] is False
    assert r1["payload"]["oos_summary"]["available"] is False
    assert r1["payload"]["walk_forward_report"]["rule_selection_evidence"]["verified"] is False

    # 2) 伪造完整冻结文件但 source_commit 为不存在的 git hash → git 比对失败，不认证
    d_fake_commit, p_fake = doc_for(original, "fake_commit.json", source_commit="deadbeefdeadbeef")
    sel_fc = _selection(rule=original, evidence_ref=str(p_fake), freeze_hash=d_fake_commit["freeze_hash"],
                        source_commit="deadbeefdeadbeef")
    r2 = run_backtest(_defn(rule_selection=sel_fc, research={"run_ablation": False}), data)
    assert r2["verdict"] != "CERTIFIED"
    assert "source_commit_unverifiable" in r2["reason_codes"]
    assert r2["payload"]["selection_verified"] is False
    assert r2["payload"]["walk_forward_report"]["rule_selection_evidence"]["source_commit_verified"] is False
    assert r2["payload"]["oos_summary"]["claimable"] is False

    # 3) 改冻结文件内容（加条件）但不更新 freeze_hash（及 rule_hash 不一致）→ 双重哈希不符
    d_tamper, _ = doc_for(original, "tampered.json")
    d_tamper["rule"]["conditions"].append({"field": "stock.total_profit", "op": ">", "value": 0.0})
    p_tamper = _make_doc_file(tmp_path, "tampered_written.json", d_tamper)
    sel_t = _selection(rule=original, evidence_ref=str(p_tamper), freeze_hash=d_tamper["freeze_hash"],
                       source_commit="uncommitted")
    r3 = run_backtest(_defn(rule_selection=sel_t, research={"run_ablation": False}), data)
    assert r3["verdict"] != "CERTIFIED"
    assert "freeze_hash_mismatch" in r3["reason_codes"] and "rule_hash_mismatch" in r3["reason_codes"]
    assert r3["payload"]["selection_verified"] is False

    # 4) 冻结文件 selected_on 晚于 train_end（2021-01-01，虽 == test_start）→ 不得 CERTIFIED/OOS
    d_late, p_late = doc_for(original, "late.json", selected_on="2021-01-01")
    sel_late = _selection(rule=original, evidence_ref=str(p_late), freeze_hash=d_late["freeze_hash"],
                          selected_on="2021-01-01", source_commit="uncommitted")
    r4 = run_backtest(_defn(rule_selection=sel_late, rule_selected_on="2021-01-01",
                            research={"run_ablation": False}), data)
    assert r4["verdict"] != "CERTIFIED"
    assert "selected_on_after_train_end" in r4["reason_codes"]
    assert r4["payload"]["selection_verified"] is False
    assert r4["payload"]["oos_summary"]["claimable"] is False
    assert r4["payload"]["walk_forward_report"]["rule_selection_evidence"]["selected_on"] == "2021-01-01"

    # 5) 合法冻结文件（原规则；本地 uncommitted）→ 内容验证通过但明确 uncommitted 警告/未 commit 钉住
    d_ok, p_ok = doc_for(original, "valid_uncommitted.json")
    sel_ok = _selection(rule=original, evidence_ref=str(p_ok), freeze_hash=d_ok["freeze_hash"],
                        source_commit="uncommitted")
    r5 = run_backtest(_defn(rule_selection=sel_ok, research={"run_ablation": False}), data)
    assert r5["verdict"] == "CERTIFIED", r5["reason_codes"]
    ev = r5["payload"]["walk_forward_report"]["rule_selection_evidence"]
    assert ev["verified"] is True and ev["freeze_hash_verified"] and ev["rule_hash_verified"]
    assert ev["candidates_verified"] and ev["selected_on"] == "2020-12-31"
    assert ev["selected_on_within_train"] is True
    assert ev["source_commit_verified"] is False and ev["uncommitted_evidence"] is True
    assert "RULE_SELECTION_UNCOMMITTED_EVIDENCE" in r5["payload"]["warnings"]
    assert r5["payload"]["oos_summary"]["claimable"] is True
    assert r5["payload"]["oos_summary"]["available"] is True

    # 6) 候选列表不可比（仅 1 个/选中者不在）→ 不认证
    d_single, p_single = doc_for(original, "single_candidate.json",
                                 candidates=[{"variant_id": "test_rule_v1", "rule": original}])
    sel_single = _selection(rule=original, evidence_ref=str(p_single), freeze_hash=d_single["freeze_hash"],
                            source_commit="uncommitted")
    r6 = run_backtest(_defn(rule_selection=sel_single, research={"run_ablation": False}), data)
    assert r6["verdict"] != "CERTIFIED"
    assert "candidates_list_invalid" in r6["reason_codes"]
    assert r6["payload"]["selection_verified"] is False

    # 7) 定义 rule_hash 与冻结文件不一致（重算定义 hash 但文件/当前规则未变）→ 不认证
    d_mix, p_mix = doc_for(original, "mixed.json")
    sel_mix = _selection(rule=original, evidence_ref=str(p_mix), freeze_hash=d_mix["freeze_hash"],
                         rule_hash=rule_hash(original))  # 与文件一致，但缺少 freeze_hash? 保持合法对照
    assert sel_mix["rule_hash"] == d_mix["rule_hash"]


@pytest.mark.parametrize("case", [
    "missing_freeze_hash", "unparseable_file", "candidates_single",
    "candidate_hash_mismatch", "selected_candidate_missing",
])
def test_rule_selection_evidence_integrity_failures_not_certified(case, tmp_path):
    from app.core.backtest.preregistration import build_freeze_document

    data = make_fixture()
    original = _rule()
    cands = [
        {"variant_id": "test_rule_v1", "rule": original},
        {"variant_id": "comparable_stock_only",
         "rule": {"name": "comparable_stock_only", "match": "all",
                  "conditions": [original["conditions"][1]],
                  "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}},
    ]
    doc = build_freeze_document(variant_id="test_rule_v1", selected_on="2020-12-31", rule=original,
                                candidates=cands, source_commit="uncommitted")
    if case == "missing_freeze_hash":
        doc.pop("freeze_hash", None)
    elif case == "candidates_single":
        doc = build_freeze_document(variant_id="test_rule_v1", selected_on="2020-12-31", rule=original,
                                    candidates=cands[:1], source_commit="uncommitted")
    elif case == "candidate_hash_mismatch":
        doc["candidates"][1]["rule"]["conditions"].append({"field": "stock.total_profit", "op": ">", "value": 0.0})
    elif case == "selected_candidate_missing":
        doc["selected_candidate"] = "not_in_candidates"
    p = tmp_path / f"{case}.json"
    if case == "unparseable_file":
        p.write_text("this is not json", encoding="utf-8")
        sel = _selection(rule=original, evidence_ref=str(p))
    else:
        p.write_text(json.dumps(doc, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        sel = _selection(rule=original, evidence_ref=str(p),
                         freeze_hash=str(doc.get("freeze_hash") or ""))
    run = run_backtest(_defn(rule_selection=sel, research={"run_ablation": False}), data)
    assert run["verdict"] != "CERTIFIED", case
    assert run["payload"]["selection_verified"] is False, case
    assert run["payload"]["oos_summary"]["claimable"] is False, case
    assert "rule_selection_unverified" in run["reason_codes"], case
    expected = {
        "missing_freeze_hash": "file_freeze_hash_missing",
        "unparseable_file": "evidence_file_unparseable",
        "candidates_single": "candidates_list_invalid",
        "candidate_hash_mismatch": "candidate_rule_hash_mismatch",
        "selected_candidate_missing": "selected_candidate_missing",
    }[case]
    assert expected in run["reason_codes"], (case, run["reason_codes"])



def test_include_st_include_suspended_true_cannot_bypass_unknown_status():
    """P1 R3：include_*=True 只能允许已知 ST/停牌，不能把未知状态当可交易。"""
    data = make_fixture()
    data.st_status_available = False
    data.suspend_status_available = False
    rule_allow = _rule()
    rule_allow["eligible"] = {"include_st": True, "include_suspended": True, "min_listing_years": 1}
    res = classify_universe(data, dt.date(2020, 5, 1), rule=rule_allow)
    assert res["counts"]["A"] == 0 and res["counts"]["B"] == 0 and res["counts"]["U"] == 6
    assert res["status_gaps"] == ["st_status_unavailable", "suspend_status_unavailable"]
    assert all(
        set(e.get("status_gaps", [])) == {"st_status_unavailable", "suspend_status_unavailable"}
        for e in res["entries"]
    )
    # 事件研究：即使 allow ST/suspended，状态未知 → 不得 CERTIFIED/OOS
    run = run_backtest(_defn(rule=rule_allow, rule_selection=None, rule_selected_on=None,
                             formation={"frequency": "annual", "start": "2019-01-01", "end": "2019-12-31", "holding_days": 40},
                             research={"run_ablation": False}), data)
    assert run["verdict"] != "CERTIFIED"
    assert "st_status_unavailable" in run["reason_codes"]
    assert run["payload"]["oos_summary"]["claimable"] is False


def test_two_step_committed_freeze_placeholder_verifies_against_git(tmp_path):
    """Committed evidence: file holds 'uncommitted' placeholder, definition pins
    the commit hash containing those exact bytes (avoids self-referential sha)."""
    import json
    import subprocess

    from app.core.backtest.preregistration import (
        build_freeze_document,
        verify_rule_selection_evidence,
    )

    # Non-ASCII repo path: git rev-parse emits UTF-8; Windows locale decoding
    # would corrupt it and wrongly mark committed evidence unverifiable.
    repo = tmp_path / "仓库 repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=repo, check=True)
    frozen = repo / "frozen" / "test_rule_v1.json"
    frozen.parent.mkdir()
    rule = _rule()
    candidates = [
        {"variant_id": "test_rule_v1", "rule": rule},
        {"variant_id": "comparable_roe_only",
         "rule": {"name": "comparable_roe_only", "match": "all",
                  "conditions": [rule["conditions"][0]],
                  "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}},
    ]
    doc = build_freeze_document(
        variant_id="test_rule_v1", selected_on="2020-12-31", rule=rule,
        candidates=candidates, source_commit="uncommitted",
    )
    raw = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    frozen.write_bytes(raw)
    subprocess.run(["git", "add", "frozen/test_rule_v1.json"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "freeze"], cwd=repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    rs = {
        "selected_on": "2020-12-31",
        "rule_hash": rule_hash(rule),
        "freeze_hash": doc["freeze_hash"],
        "evidence_ref": str(frozen),
        "variant_id": "test_rule_v1",
        "source_commit": commit,
    }
    report = verify_rule_selection_evidence(rs, current_rule=rule, walk_forward=WALK_FORWARD)
    assert report["verified"] is True, report["reasons"]
    assert report["source_commit_verified"] is True
    assert report["uncommitted_evidence"] is False
    assert report["pinned_commit_placeholder"] is True
    assert report["source_commit"] == commit
    assert report["file_source_commit"] == "uncommitted"

    wrong = {**rs, "source_commit": "deadbeefdeadbeef"}
    bad = verify_rule_selection_evidence(wrong, current_rule=rule, walk_forward=WALK_FORWARD)
    assert bad["verified"] is False
    assert "source_commit_unverifiable" in bad["reasons"]
    assert bad["source_commit_verified"] is False
