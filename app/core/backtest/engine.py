"""回测编排：definition 规范化/hash、run_backtest、replay（结果可复跑 + 数据漂移检测）。

用法::

    from app.core.backtest import run_backtest, replay_run, make_demo_data, demo_definition
    data = make_demo_data()
    run = run_backtest(demo_definition(), data)
    print(run["verdict"], run["payload"]["metrics"])
    replay = replay_run(run, data)         # {"status": "REPLAY_OK", ...}

- run_id/result_hash 是确定性的（不含 generated_at）；同一 definition + 同一数据快照 → 同一 hash。
- replay 若发现数据库/数据快照已变 → DATA_DRIFT（不静默用新数据覆盖旧结果）。
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from app.core.backtest.contracts import (
    ENGINE_VERSION,
    BacktestError,
    as_date,
    stable_hash,
)
from app.core.backtest.data import BacktestData
from app.core.backtest.event_study import run_event_study
from app.core.backtest.industry_panel import compute_industry_panel
from app.core.backtest.portfolio import run_portfolio
from app.core.backtest.rules import normalize_rule
from app.core.financial_period import cn_now

MODES = ("research_ab", "portfolio", "industry_panel")

DEFAULT_DEFINITION: dict[str, Any] = {
    "mode": "research_ab",
    "name": "unnamed",
    "rule": {"name": "rule", "match": "all", "conditions": [], "eligible": {}},
    "formation": {},
    "market": {
        "taxonomy": "capco_association",
        "level": "L1",
        "lookback_years": 5,
        "hurdle": 0.10,
        "hurdle_basis": "after_tax",
    },
    "benchmark_id": "000300",
    "good_outcome": {"kind": "beat_benchmark"},
    "walk_forward": None,
    "rule_selected_on": None,
    "rule_selection": None,
    "thresholds": {
        "min_A": 20, "min_B": 50, "max_u_ratio": 0.05, "max_unprovable_ratio": 0.01,
    },
    "execution": {
        "rights_policy": "decline",
        "entry_defer_days": 0,
        "require_limit_data": True,
    },
    "portfolio": {
        "initial_cash": 1_000_000.0,
        "lot_size": 100,
        "fee_schedule": None,
        "slippage_bps": 0.0,
        "max_participation_pct": 0.05,
        "risk_free_rate": 0.0,
        "start_date": None,
        "end_date": None,
    },
    "research": {"run_ablation": False},
    "panel": {"mode": "P", "as_of": None, "cutoff": None},
}


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any]:
    out = copy.deepcopy(dict(base))
    for key, value in (override or {}).items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def normalize_definition(definition: Mapping[str, Any]) -> dict[str, Any]:
    """补默认值并规范化规则；幂等（normalize(normalize(x)) hash 相同）。"""
    if not isinstance(definition, Mapping):
        raise BacktestError("definition must be an object")
    norm = _deep_merge(DEFAULT_DEFINITION, definition)
    mode = str(norm.get("mode", "research_ab"))
    if mode not in MODES:
        raise BacktestError(f"unknown mode {mode!r}; allowed {MODES}")
    norm["mode"] = mode
    # industry_panel 模式不需要选股规则（允许空条件）；research_ab/portfolio 必须有非空条件
    norm["rule"] = normalize_rule(norm.get("rule"), allow_empty=(mode == "industry_panel"))
    # 日期序列化（canonical 可处理 date；统一 iso 便于 JSON 存储/比较）
    wf = norm.get("walk_forward")
    if isinstance(wf, Mapping):
        norm["walk_forward"] = {
            k: (as_date(v).isoformat() if as_date(v) is not None else v) for k, v in wf.items()
        }
    if norm.get("rule_selected_on") is not None:
        norm["rule_selected_on"] = as_date(norm["rule_selected_on"]).isoformat()
    rs = norm.get("rule_selection")
    if isinstance(rs, Mapping) and rs.get("selected_on") is not None:
        norm["rule_selection"] = {
            **rs, "selected_on": as_date(rs["selected_on"]).isoformat(),
        }
    pf = norm.get("formation") or {}
    for k in ("start", "end"):
        if pf.get(k) is not None:
            pf[k] = as_date(pf[k]).isoformat()
    if pf.get("dates"):
        pf["dates"] = [as_date(d).isoformat() for d in pf["dates"]]
    for k in ("start_date", "end_date"):
        if norm["portfolio"].get(k) is not None:
            norm["portfolio"][k] = as_date(norm["portfolio"][k]).isoformat()
    return norm


def definition_hash(definition: Mapping[str, Any]) -> str:
    return stable_hash(normalize_definition(definition))


PANEL_MIN_STOCKS = 5
PANEL_CORE_METRICS: tuple[str, ...] = (
    "roic_nopat_median", "roic_nopat_median_5y", "roic_hurdle_share",
    "cr3", "cr5", "hhi", "capex_to_ocf", "fcf_to_net_profit", "pe_median", "pb_median",
    "pe_percentile", "pb_percentile", "leader_top3_stability",
)
PANEL_MIN_COVERAGE = 0.95


def _panel_verdict(payload: dict[str, Any]) -> tuple[str, list[str]]:
    """面板认证门禁：P 模式只有小样本/覆盖/关键指标全部过关才可 CERTIFIED。"""
    reasons: list[str] = []
    mode = payload.get("mode")
    rows = payload.get("rows") or []
    if not rows:
        return "FAIL", ["no_industry_panel_rows"]
    if mode == "L":
        return "PARTIAL", ["latest_restated_descriptive_only", "backtest_eligible=false"]
    if mode == "A":
        return "PARTIAL", ["asof_uncertified_approximation", "backtest_eligible=false"]
    unknown = int(payload.get("n_industry_unknown") or 0)
    if unknown:
        reasons.append("industry_unknown_present")
    for row in rows:
        code = row.get("industry_code", "?")
        if int(row.get("n_stocks") or 0) < PANEL_MIN_STOCKS:
            reasons.append(f"industry_small_sample:{code}")
        cov = (row.get("details") or {}).get("coverage") or {}
        ann_cov = cov.get("annual_report")
        if ann_cov is None or float(ann_cov) < PANEL_MIN_COVERAGE:
            reasons.append(f"industry_financial_coverage_below_0.95:{code}")
        price_cov = cov.get("price_and_shares")
        if price_cov is None or float(price_cov) < PANEL_MIN_COVERAGE:
            reasons.append(f"industry_price_coverage_below_0.95:{code}")
        metrics = row.get("metrics") or {}
        for name in PANEL_CORE_METRICS:
            cell = metrics.get(name)
            if cell is None or cell.get("value") is None:
                reasons.append(f"industry_metric_unavailable:{code}:{name}")
    for w in payload.get("warnings") or []:
        if w not in reasons:
            reasons.append(str(w))
    return ("PARTIAL" if reasons else "CERTIFIED"), reasons


def run_backtest(definition: Mapping[str, Any], data: BacktestData) -> dict[str, Any]:
    """运行一次回测（research_ab / portfolio / industry_panel）；返回可序列化 run 记录。"""
    defn = normalize_definition(definition)
    mode = defn["mode"]
    cfg_hash = stable_hash(defn)
    snapshot_hash = data.snapshot_hash()
    market = defn["market"]
    execution = defn["execution"]

    if mode == "industry_panel":
        p = defn["panel"]
        as_of = p.get("as_of")
        if not as_of:
            raise BacktestError("industry_panel mode requires panel.as_of")
        payload = compute_industry_panel(
            data, as_of, mode=str(p.get("mode", "P")),
            taxonomy=str(p.get("taxonomy", market["taxonomy"])),
            level=str(p.get("level", market["level"])),
            cutoff=p.get("cutoff"),
            lookback_years=int(p.get("lookback_years", market["lookback_years"])),
            hurdle=float(p.get("hurdle", market["hurdle"])),
            hurdle_basis=str(p.get("hurdle_basis", market["hurdle_basis"])),
        )
        verdict, reasons = _panel_verdict(payload)
        audit = {
            "lookahead_guard": True,
            "pit_only": payload.get("mode") == "P",
            "latest_restated_used": payload.get("mode") == "L",
            "backtest_eligible": bool(payload.get("backtest_eligible")),
        }
    elif mode == "research_ab":
        thresholds = defn["thresholds"]
        payload = run_event_study(
            data,
            rule=defn["rule"],
            formation=defn["formation"],
            holding_days=defn["formation"].get("holding_days", 250),
            benchmark_id=str(defn["benchmark_id"]),
            good_outcome=defn["good_outcome"],
            lookback_years=int(market["lookback_years"]),
            hurdle=float(market["hurdle"]),
            hurdle_basis=str(market["hurdle_basis"]),
            taxonomy=str(market["taxonomy"]),
            level=str(market["level"]),
            rights_policy=str(execution["rights_policy"]),
            entry_defer_days=int(execution.get("entry_defer_days", 0)),
            require_limit_data=bool(execution.get("require_limit_data", True)),
            suspension_action_policy=str(
                execution.get("suspension_action_policy", "fail_closed")
            ),
            exit_policy=str(execution.get("exit_policy", "fixed")),
            exit_defer_max_days=int(execution.get("exit_defer_max_days", 250)),
            entry_suspension_defer_days=int(
                execution.get("entry_suspension_defer_days", 0)
            ),
            bridge_suspended_day_events=bool(
                execution.get("bridge_suspended_day_events", False)
            ),
            settle_suspended_through_delisting=bool(
                execution.get("settle_suspended_through_delisting", False)
            ),
            min_A=int(thresholds.get("min_A", 20)),
            min_B=int(thresholds.get("min_B", 50)),
            max_u_ratio=float(thresholds.get("max_u_ratio", 0.05)),
            max_unprovable_ratio=float(thresholds.get("max_unprovable_ratio", 0.01)),
            walk_forward=defn["walk_forward"],
            rule_selected_on=defn["rule_selected_on"],
            rule_selection=defn.get("rule_selection"),
            run_ablation=bool(defn["research"].get("run_ablation", False)),
            transaction_costs=execution.get("transaction_costs"),
            allow_uncertified_industry_scope=bool(
                defn["research"].get("allow_uncertified_industry_scope", False)
            ),
        )
        verdict = str(payload["overall_verdict"])
        reasons = list(payload.get("reason_codes", []))
        audit = {
            "lookahead_guard": True,
            "pit_only": True,
            "latest_restated_used": False,
            "backtest_eligible": True,
            **payload.get("audit", {}),
        }
    else:  # portfolio
        pf = defn["portfolio"]
        payload = run_portfolio(
            data,
            rule=defn["rule"],
            formation=defn["formation"],
            start_date=pf.get("start_date"),
            end_date=pf.get("end_date"),
            initial_cash=float(pf.get("initial_cash", 1_000_000.0)),
            benchmark_id=str(defn["benchmark_id"]),
            lookback_years=int(market["lookback_years"]),
            hurdle=float(market["hurdle"]),
            hurdle_basis=str(market["hurdle_basis"]),
            taxonomy=str(market["taxonomy"]),
            level=str(market["level"]),
            rights_policy=str(execution["rights_policy"]),
            lot_size=int(pf.get("lot_size", 100)),
            fee_schedule=pf.get("fee_schedule"),
            slippage_bps=float(pf.get("slippage_bps", 0.0)),
            max_participation_pct=pf.get("max_participation_pct", 0.05),
            require_limit_data=bool(execution.get("require_limit_data", True)),
            max_u_ratio=float(defn["thresholds"].get("max_u_ratio", 0.05)),
            risk_free_rate=float(pf.get("risk_free_rate", 0.0)),
        )
        verdict = str(payload["verdict"])
        reasons = list(payload.get("reason_codes", []))
        audit = {
            "lookahead_guard": True,
            "pit_only": True,
            "latest_restated_used": False,
            "backtest_eligible": True,
            **payload.get("audit", {}),
        }

    result_hash = stable_hash({
        "engine_version": ENGINE_VERSION,
        "config_hash": cfg_hash,
        "snapshot_hash": snapshot_hash,
        "payload": payload,
    })
    run_id = "bt-" + result_hash[:16]
    return {
        "run_id": run_id,
        "engine_version": ENGINE_VERSION,
        "mode": mode,
        "generated_at": cn_now().isoformat(),
        "verdict": verdict,
        "reason_codes": reasons,
        "definition": defn,
        "config_hash": cfg_hash,
        "snapshot_hash": snapshot_hash,
        "snapshot_manifest": data.snapshot_manifest(),
        "result_hash": result_hash,
        "payload": payload,
        "audit": audit,
    }


def replay_run(run: Mapping[str, Any], data: BacktestData) -> dict[str, Any]:
    """重放：快照 hash 一致才重算；不一致→DATA_DRIFT。一致但结果 hash 不同→REPLAY_MISMATCH。"""
    if not isinstance(run, Mapping) or "definition" not in run:
        raise BacktestError("replay_run needs a run record with definition/snapshot_hash/result_hash")
    expected_snapshot = run.get("snapshot_hash")
    actual_snapshot = data.snapshot_hash()
    if expected_snapshot != actual_snapshot:
        return {
            "status": "DATA_DRIFT",
            "expected_snapshot_hash": expected_snapshot,
            "actual_snapshot_hash": actual_snapshot,
            "expected_result_hash": run.get("result_hash"),
            "actual_result_hash": None,
            "message": "data snapshot changed since run; refusing to replay silently; re-run as a new definition/run or restore pinned snapshot",
        }
    fresh = run_backtest(run["definition"], data)
    if fresh["result_hash"] == run.get("result_hash"):
        return {
            "status": "REPLAY_OK",
            "run_id": fresh["run_id"],
            "expected_result_hash": run.get("result_hash"),
            "actual_result_hash": fresh["result_hash"],
            "snapshot_hash": actual_snapshot,
            "verdict": fresh["verdict"],
            "replayed_at": cn_now().isoformat(),
        }
    return {
        "status": "REPLAY_MISMATCH",
        "expected_result_hash": run.get("result_hash"),
        "actual_result_hash": fresh["result_hash"],
        "snapshot_hash": actual_snapshot,
        "message": "same snapshot/config but recomputation differs; engine or payload non-deterministic",
    }


def compare_runs(a: Mapping[str, Any], b: Mapping[str, Any]) -> dict[str, Any]:
    """两个 run 的摘要对比（同数据/不同规则；或同规则不同快照）。"""
    return {
        "same_config": a.get("config_hash") == b.get("config_hash"),
        "same_snapshot": a.get("snapshot_hash") == b.get("snapshot_hash"),
        "verdict_a": a.get("verdict"),
        "verdict_b": b.get("verdict"),
        "config_hash_a": a.get("config_hash"),
        "config_hash_b": b.get("config_hash"),
        "snapshot_hash_a": a.get("snapshot_hash"),
        "snapshot_hash_b": b.get("snapshot_hash"),
        "result_hash_a": a.get("result_hash"),
        "result_hash_b": b.get("result_hash"),
    }
