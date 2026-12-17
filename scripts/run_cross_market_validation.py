"""A→US 跨市场外部验证可复跑 runner（task-25）。

用法（在 us-market-data worktree 下；用主线 venv Python）::

    python scripts/run_cross_market_validation.py --stage freeze
    python scripts/run_cross_market_validation.py --stage us      # US 外部 OOS + SPY_TR 敏感性（+ 可选组合）
    python scripts/run_cross_market_validation.py --stage a       # A 股规则评估（滚动 in-sample/OOS）
    python scripts/run_cross_market_validation.py --stage verdict # 门槛判定 + 报告
    # 或一次性（A+US 内存较重，建议分开）：
    python scripts/run_cross_market_validation.py --stage all

结果写到 ``.planning/2026-12-17-global-market/cross-market-results/``（planning 不入 git）：
``rule-freeze.json`` / ``definitions.json`` / ``a_share_run.json`` / ``us_run.json`` /
``us_spy_tr_summary.json`` / ``cross_market_verdict.json`` / ``cross_market_report.md`` 等。
代码/测试在分支提交；数据不提交。

只读：A 股正式 staging（默认位于主线 audit-backtest-data-readiness worktree 的
``.planning/2026-12-17-backtest-completion/backtest-staging/``，绝不写）；US raw opendata 在
本 worktree 的 ``.planning/2026-12-17-global-market/us-opendata/``。不碰 crypto/futures。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

WORKTREE = Path(__file__).resolve().parents[1]
if str(WORKTREE) not in sys.path:
    sys.path.insert(0, str(WORKTREE))

from app.core.backtest.cross_market import (  # noqa: E402
    DEFAULT_THRESHOLDS,
    FROZEN_RULE,
    RULE_HASH,
    US_RESEARCH_FEE_SCHEDULE,
    assert_frozen_rule,
    assert_same_frozen_rule,
    build_a_definition,
    build_us_definition,
    cross_market_verdict,
    load_or_write_freeze,
    recompute_with_benchmark,
    summarize_payload,
    verify_frozen_payload,
)
from app.core.backtest.engine import replay_run, run_backtest  # noqa: E402

DEFAULT_PLANNING = WORKTREE / ".planning" / "2026-12-17-global-market"
DEFAULT_OUT = DEFAULT_PLANNING / "cross-market-results"
DEFAULT_US_OPENDATA = DEFAULT_PLANNING / "us-opendata"
DEFAULT_US_CACHE = DEFAULT_PLANNING / "cross-market-us-snapshot"
DEFAULT_A_SLICE = DEFAULT_PLANNING / "cross-market-a-snapshot" / "a_financial_annual_certified_2013_2021.parquet"
DEFAULT_A_STAGING = Path(
    r"D:\Mr.Q\掌控经济\value-dashboard\.agents\worktrees\audit-backtest-data-readiness"
    r"\.planning\2026-12-17-backtest-completion\backtest-staging"
)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_a_financial_slice(src: Path, out: Path) -> None:
    """只读 A 股 backtest-staging/financial.parquet → 年度认证子集（2013–2021，Dec-31）。"""
    import duckdb

    if not src.exists():
        raise FileNotFoundError(f"A staging financial not found: {src}")
    out.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    s = str(src).replace("\\", "/")
    o = str(out).replace("\\", "/")
    con.execute(f"""
        COPY (
          SELECT stock_code, statement, report_date, field_name, value, available_at, version_key,
                 announcement_id, revision_kind, certified, unit, period_end, version_order
          FROM read_parquet('{s}')
          WHERE certified AND month(report_date)=12 AND day(report_date)=31
            AND year(report_date) BETWEEN 2013 AND 2021
        ) TO '{o}' (FORMAT PARQUET, COMPRESSION ZSTD)
    """)
    con.close()


def _pf_definition(base_defn: dict[str, Any], name: str) -> dict[str, Any]:
    """由 research_ab definition 派生 portfolio 模式（共享 rule / execution / portfolio 参数）。"""
    d = json.loads(json.dumps(base_defn, default=str))
    d["mode"] = "portfolio"
    d["name"] = name
    d["research"] = {"run_ablation": False}
    d["walk_forward"] = None
    d["rule_selected_on"] = None
    return d


def _pf_summary(pf_run: dict[str, Any]) -> dict[str, Any]:
    payload = pf_run.get("payload", {})
    metrics = payload.get("metrics", {})
    return {
        "verdict": pf_run.get("verdict"),
        "reason_codes": pf_run.get("reason_codes"),
        "warnings": pf_run.get("warnings"),
        "run_id": pf_run.get("run_id"),
        "config_hash": pf_run.get("config_hash"),
        "snapshot_hash": pf_run.get("snapshot_hash"),
        "result_hash": pf_run.get("result_hash"),
        "start_date": payload.get("start_date"),
        "end_date": payload.get("end_date"),
        "benchmark_id": payload.get("benchmark_id"),
        "benchmark_basis": payload.get("benchmark_basis"),
        "initial_cash": payload.get("initial_cash"),
        "counts": payload.get("counts"),
        "unfilled_reasons": payload.get("unfilled_reasons"),
        "unsettled_delisting_positions": payload.get("unsettled_delisting_positions"),
        "long_term_claim_eligible": payload.get("long_term_claim_eligible"),
        "metrics": {
            k: metrics.get(k) for k in (
                "n_days", "years", "final_nav", "cumulative_return", "annualized_return",
                "annualized_volatility", "sharpe", "max_drawdown", "calmar",
                "benchmark_cumulative_return", "benchmark_annualized_return", "benchmark_max_drawdown",
                "excess_cumulative_return", "excess_annualized_return", "tracking_error",
                "information_ratio", "total_turnover_ratio", "total_turnover_notional",
                "total_cost", "cost_drag", "cost_drag_of_initial_cash", "annualized_cost_drag",
                "n_trades", "n_unfilled_orders", "n_settlements", "warnings",
            )
        },
        "policies": payload.get("policies"),
    }


# ── stage: freeze ─────────────────────────────────────────────────────
def stage_freeze(args: argparse.Namespace) -> dict[str, Any]:
    out = Path(args.out_dir)
    payload = load_or_write_freeze(out / "rule-freeze.json")
    if not verify_frozen_payload(payload):
        raise SystemExit("frozen rule file verification failed")
    a_defn = build_a_definition()
    us_defn = build_us_definition()
    assert_frozen_rule()
    assert_same_frozen_rule(a_defn, us_defn)
    defs = {
        "protocol": payload["protocol"],
        "rule_hash": RULE_HASH,
        "freeze_hash": payload["freeze_hash"],
        "a_definition": a_defn,
        "us_definition": us_defn,
        "a_config_hash": __import__("app.core.backtest.engine", fromlist=["definition_hash"]).definition_hash(a_defn),
        "us_config_hash": __import__("app.core.backtest.engine", fromlist=["definition_hash"]).definition_hash(us_defn),
        "rule_identical_across_markets": True,
        "market_specific_fields": {
            "a": {"benchmark": "000300", "require_limit_data": True, "lot_size": 100,
                  "fee_schedule": "default_research_schedule_v1", "walk_forward": True,
                  "taxonomy": "capco_association (industry observations not loaded; rule stock-only)"},
            "us": {"benchmark": "SPY (+ SPY_TR sensitivity)", "require_limit_data": False,
                   "lot_size": 1, "fee_schedule": US_RESEARCH_FEE_SCHEDULE,
                   "walk_forward": False, "taxonomy": "us_none_industry_absent"},
        },
    }
    _write_json(out / "definitions.json", defs)
    print("freeze_ok", payload["rule_hash"][:16], payload["freeze_hash"][:16])
    print("rule_identical_across_markets", True)
    print("a_config_hash", defs["a_config_hash"][:16], "us_config_hash", defs["us_config_hash"][:16])
    return payload


# ── stage: A ──────────────────────────────────────────────────────────
def stage_a(args: argparse.Namespace) -> dict[str, Any]:
    from app.core.backtest.staging import StagingData

    out = Path(args.out_dir)
    freeze = load_or_write_freeze(out / "rule-freeze.json")
    a_defn = build_a_definition()
    assert_frozen_rule(a_defn["rule"])
    assert_same_frozen_rule(a_defn, build_us_definition())
    a_root = Path(args.a_staging_root)
    slice_path = Path(args.a_slice)
    if not slice_path.exists() or args.rebuild_slice:
        print("building A financial slice (read-only source) ->", slice_path)
        _build_a_financial_slice(a_root / "financial.parquet", slice_path)
    t0 = time.time()
    data = StagingData(
        prices_path=a_root / "prices.parquet",
        securities_path=a_root / "securities.parquet",
        actions_path=a_root / "actions.parquet",
        terminals_path=a_root / "terminals.parquet",
        industry_path=None, shares_path=None,
        financial_path=slice_path,
        benchmark_path=a_root / "benchmark.parquet",
        benchmark_id="000300", benchmark_is_total_return=False,
        derive_limits=True, certify_industry=False,
        date_from="2016-04-01", date_to="2023-09-30",
        source_manifest={
            "a_staging_root": str(a_root), "financial_slice": str(slice_path),
            "layout": "A-share real staging read-only; date 2016-04-01..2023-09-30; annual certified financial 2013-2021; industry/shares omitted",
        },
    )
    load_seconds = round(time.time() - t0, 1)
    print("A data loaded", load_seconds, "s", data.snapshot_manifest()["counts"])
    _write_json(out / "a_share_data_manifest.json", {
        "load_seconds": load_seconds,
        "snapshot_manifest": data.snapshot_manifest(),
        "staging_manifest": data.staging_manifest(),
        "frozen_rule_hash": freeze["rule_hash"],
        "freeze_hash": freeze["freeze_hash"],
    })
    t0 = time.time()
    run = run_backtest(a_defn, data)
    run_seconds = round(time.time() - t0, 1)
    replay = replay_run(run, data)
    summary = summarize_payload(run["payload"])
    _write_json(out / "a_share_run.json", run)
    _write_json(out / "a_share_summary.json", {**summary, "run_seconds": run_seconds})
    _write_json(out / "a_share_replay.json", {**replay, "run_seconds": run_seconds})
    print("A run", run["run_id"], run["verdict"], "reasons", run["reason_codes"], "sec", run_seconds)
    print("A replay", replay["status"])
    print("A cohorts", [(c["formation_date"], c["sample_role"], c["verdict"],
                        c["counts"]["A"], c["counts"]["B"], c["counts"]["U"])
                       for c in run["payload"]["cohorts"]])
    print("A pooled", json.dumps({k: summary["all"]["pooled"][k] for k in (
        "A", "B", "density_A", "density_B", "lift_A_vs_base", "fisher_exact_one_sided_p",
        "median_return_A", "median_return_B")}, ensure_ascii=False, default=str))
    if args.portfolio:
        t0 = time.time()
        pf_defn = _pf_definition(a_defn, "cross_market__a_share_portfolio")
        pf_run = run_backtest(pf_defn, data)
        _write_json(out / "a_portfolio_run.json", pf_run)
        _write_json(out / "a_portfolio_summary.json", {**_pf_summary(pf_run), "run_seconds": round(time.time() - t0, 1)})
        print("A portfolio", pf_run["verdict"], pf_run["reason_codes"], "sec", round(time.time() - t0, 1),
              "metrics", {k: pf_run["payload"]["metrics"].get(k) for k in (
                  "cumulative_return", "annualized_return", "max_drawdown", "sharpe",
                  "benchmark_cumulative_return", "excess_cumulative_return")})
    return run


# ── stage: US ─────────────────────────────────────────────────────────
def stage_us(args: argparse.Namespace) -> dict[str, Any]:
    from app.core.backtest.us_staging import UsStagingData, build_us_frames_from_raw

    out = Path(args.out_dir)
    freeze = load_or_write_freeze(out / "rule-freeze.json")
    us_defn = build_us_definition()
    assert_frozen_rule(us_defn["rule"])
    assert_same_frozen_rule(build_a_definition(), us_defn)
    cache = Path(args.us_cache)
    frames: dict[str, Any]
    meta: dict[str, Any]
    warnings: list[str]
    if args.reuse_us_frames and (cache / "prices.parquet").exists() and (cache / "meta.json").exists():
        import pandas as pd

        frames = {k: pd.read_parquet(cache / f"{k}.parquet") for k in
                  ("prices", "securities", "actions", "terminals", "financial", "benchmark")}
        meta_obj = _read_json(cache / "meta.json")
        meta = meta_obj.get("meta", {})
        warnings = list(meta_obj.get("warnings", []))
        print("reused US frames from", cache)
    else:
        t0 = time.time()
        built = build_us_frames_from_raw(
            Path(args.us_opendata),
            date_from="2016-04-01", date_to="2023-09-30",
            require_annual_financials=True,
        )
        build_seconds = round(time.time() - t0, 1)
        frames, meta, warnings = built["frames"], built["meta"], list(built["warnings"])
        meta["build_seconds"] = build_seconds
        cache.mkdir(parents=True, exist_ok=True)
        for k, df in frames.items():
            df.to_parquet(cache / f"{k}.parquet", index=False)
        _write_json(cache / "meta.json", {"meta": meta, "warnings": warnings})
        print("US frames built", build_seconds, "s", json.dumps(meta, ensure_ascii=False, default=str))
    t0 = time.time()
    data = UsStagingData.from_frames(
        prices_df=frames["prices"], securities_df=frames["securities"],
        actions_df=frames["actions"], terminals_df=frames["terminals"],
        financial_df=frames["financial"], benchmark_df=frames["benchmark"],
        source_manifest={"root": str(args.us_opendata), "meta": meta},
        warnings=warnings,
    )
    data.us_meta = dict(meta)
    load_seconds = round(time.time() - t0, 1)
    print("US data loaded", load_seconds, "s", data.snapshot_manifest()["counts"])
    _write_json(out / "us_data_manifest.json", {
        "load_seconds": load_seconds,
        "snapshot_manifest": data.snapshot_manifest(),
        "staging_manifest": data.staging_manifest(),
        "meta": meta,
        "frozen_rule_hash": freeze["rule_hash"],
        "freeze_hash": freeze["freeze_hash"],
    })
    t0 = time.time()
    run = run_backtest(us_defn, data)
    run_seconds = round(time.time() - t0, 1)
    replay = replay_run(run, data)
    summary = summarize_payload(run["payload"])
    tr_sensitivity = recompute_with_benchmark(run["payload"], data, benchmark_id="SPY_TR")
    _write_json(out / "us_run.json", run)
    _write_json(out / "us_summary.json", {**summary, "run_seconds": run_seconds})
    _write_json(out / "us_spy_tr_summary.json", tr_sensitivity)
    _write_json(out / "us_replay.json", {**replay, "run_seconds": run_seconds})
    print("US run", run["run_id"], run["verdict"], "reasons", run["reason_codes"], "sec", run_seconds)
    print("US replay", replay["status"])
    print("US cohorts", [(c["formation_date"], c["verdict"], c["counts"]["A"], c["counts"]["B"],
                         c["counts"]["U"], c["counts"]["E"], round(c["u_ratio"], 3))
                        for c in run["payload"]["cohorts"]])
    print("US pooled", json.dumps({k: summary["all"]["pooled"][k] for k in (
        "A", "B", "density_A", "density_B", "lift_A_vs_base", "ab_density_ratio",
        "fisher_exact_one_sided_p", "median_return_A", "median_return_B")}, ensure_ascii=False, default=str))
    print("US SPY_TR sensitivity", json.dumps({k: tr_sensitivity["pooled"][k] for k in (
        "density_A", "density_B", "lift_A_vs_base", "fisher_exact_one_sided_p",
        "median_return_A", "median_return_B")}, ensure_ascii=False, default=str))
    if args.portfolio:
        t0 = time.time()
        us_pf_defn = _pf_definition(us_defn, "cross_market__us_portfolio")
        pf_run = run_backtest(us_pf_defn, data)
        _write_json(out / "us_portfolio_run.json", pf_run)
        _write_json(out / "us_portfolio_summary.json", {**_pf_summary(pf_run), "run_seconds": round(time.time() - t0, 1)})
        print("US portfolio", pf_run["verdict"], pf_run["reason_codes"], "sec", round(time.time() - t0, 1),
              "metrics", {k: pf_run["payload"]["metrics"].get(k) for k in (
                  "cumulative_return", "annualized_return", "max_drawdown", "sharpe",
                  "benchmark_cumulative_return", "excess_cumulative_return")})
    return run


# ── stage: verdict + report ───────────────────────────────────────────
def _fmt_pct(x: Any, digits: int = 2) -> str:
    if x is None:
        return "n/a"
    return f"{float(x) * 100:.{digits}f}%"


def _fmt_num(x: Any, digits: int = 4) -> str:
    if x is None:
        return "n/a"
    return f"{float(x):.{digits}f}"


def _report(verdict: dict[str, Any], defs: dict[str, Any], out: Path,
            a_pf: dict[str, Any] | None = None, us_pf: dict[str, Any] | None = None) -> str:
    lines: list[str] = []
    A = verdict["a_summary"]
    U = verdict["us_summary"]
    lines.append("# A→US 跨市场外部验证报告（task-25 / cross-market）")
    lines.append("")
    lines.append(f"- 协议：`{verdict['protocol']}`")
    lines.append(f"- 冻结规则：`{FROZEN_RULE['name']}`  rule_hash=`{verdict['rule_hash']}`")
    lines.append(f"- freeze_hash：`{verdict['freeze_hash']}`（`cross-market-results/rule-freeze.json`；改阈值/窗口即 hash 不符并拒绝运行）")
    lines.append("- 规则相同性：A/US definition 的 `rule_hash` 完全一致；市场参数（基准/涨跌停要求/整手/费用/walk_forward）分列见 `definitions.json`。")
    lines.append("")
    lines.append("## 冻结规则（A 股端定，US 原样套用）")
    lines.append("")
    lines.append("| 条件 | 阈值 | 来源/含义 |")
    lines.append("|---|---|---|")
    for c in FROZEN_RULE["conditions"]:
        lines.append(f"| `{c['field']}` {c['op']} | {c['value']} | " + {
            "stock.roe": "ROE（归母净利/平均归母权益）≥15%（原始材料基本面标尺）",
            "stock.ocf_to_net_profit": "经营现金流/净利润 ≥80%（利润含金量）",
            "stock.debt_ratio": "总负债/总资产 ≤60%（杠杆/排雷）",
            "stock.net_margin": "净利润/营业总收入 ≥10%（盈利质量）",
        }.get(c["field"], "") + " |")
    lines.append("")
    lines.append("**未纳入的维度（US 缺口，不硬造）**：行业（GICS/SIC/申万）、行业 ROIC 中位数/CR/HHI/龙头座次/估值分位、ROIC（US 年报 debt 标签覆盖仅约 1.8k–2.6k CIK，而净利润 3.6k–5.5k）、PE/PB（shares counted 语义未认证）。")
    lines.append("")
    lines.append("## 判定")
    lines.append("")
    lines.append(f"- **跨市场假设判定：`{verdict['verdict']}`**；reason_codes={verdict['reason_codes']}")
    lines.append(f"- US 数据认证（引擎 verdict）：`{U['overall_verdict']}`；reason_codes={U['reason_codes']}")
    lines.append(f"- US U/(A+B+U) 合并缺失占比：{_fmt_pct(verdict['us_data_certification']['pooled_u_ratio'])}（U={verdict['us_data_certification']['pooled_A_B_U']['U']}, eligible={verdict['us_data_certification']['pooled_A_B_U']['eligible']}, E={verdict['us_data_certification']['pooled_A_B_U']['E']}）")
    lines.append(f"- A 股数据认证（引擎 verdict）：`{A['overall_verdict']}`；reason_codes={A['reason_codes']}")
    ae = verdict.get("a_evidence") or {}
    if ae:
        lines.append(
            "- A 股端规则证据：in-sample 信号=" + ("通过" if ae.get("in_sample_signal_pass") else "未通过")
            + "；2019–2022 滚动 OOS 信号=" + ("通过" if ae.get("oos_signal_pass") else "未通过")
            + f"；OOS density_A={_fmt_pct(ae.get('a_oos_density_A'))} vs density_B={_fmt_pct(ae.get('a_oos_density_B'))}"
            + f"，OOS median_A={_fmt_pct(ae.get('a_oos_median_return_A'))} vs median_B={_fmt_pct(ae.get('a_oos_median_return_B'))}"
            + f"，OOS Fisher p={_fmt_num(ae.get('a_oos_fisher_p'), 6)}。"
        )
    lines.append("")
    lines.append("| 门槛（运行前冻结） | US 结果 | 过/不过 |")
    lines.append("|---|---|---|")
    g = verdict["gates"]
    spec = g["spec"]
    usg = g["us"]
    lines.append(f"| 样本：A/B return_valid 合并 ≥{DEFAULT_THRESHOLDS['min_A']}/{DEFAULT_THRESHOLDS['min_B']} | A={U['all']['pooled']['A']['return_valid_n']}, B={U['all']['pooled']['B']['return_valid_n']} | {usg['G_sufficient_sample']} |")
    lines.append(f"| 数据认证：引擎 overall_verdict=CERTIFIED | {U['overall_verdict']} | {usg['G_data_certified']} |")
    lines.append(f"| 密度方向：density_A > density_B | {_fmt_pct(U['all']['pooled']['density_A'])} vs {_fmt_pct(U['all']['pooled']['density_B'])} | {usg['G_density_direction']} |")
    lines.append(f"| Fisher 单侧 p ≤ {spec['fisher_alpha']}（A>B） | p={_fmt_num(U['all']['pooled']['fisher_exact_one_sided_p'], 6)} | {usg['G_density_significance']} |")
    lines.append(f"| lift_A_vs_base ≥ {spec['min_lift_A_vs_base']} | {_fmt_num(U['all']['pooled']['lift_A_vs_base'])} | {usg['G_lift_vs_base']} |")
    lines.append(f"| A/B density 比 ≥ {spec['min_ab_density_ratio']} | {_fmt_num(U['all']['pooled']['ab_density_ratio'])} | {usg['G_ab_density_ratio']} |")
    lines.append(f"| 合并中位数回报 A > B | {_fmt_pct(U['all']['pooled']['median_return_A'])} vs {_fmt_pct(U['all']['pooled']['median_return_B'])} | {usg['G_median_return_direction']} |")
    lines.append(f"| cohort 密度一致率 ≥ {spec['min_cohort_consistency']} | {_fmt_pct(U['all']['pooled']['cohort_density_consistency'],1)}（{U['all']['pooled']['windows_density_A_better']}/{U['all']['pooled']['windows_density_comparable']}） | {usg['G_cohort_consistency']} |")
    lines.append("")
    lines.append("**判定规则**：样本不足→`INSUFFICIENT_SAMPLE`；信号门槛全过且数据 CERTIFIED→`CROSS_MARKET_VALIDATED`；信号全过但数据非 CERTIFIED（如 U/不可证超默认阈值）→`POSITIVE_SIGNAL_DATA_PARTIAL`；样本足够但信号未过→`NOT_VALIDATED`。")
    lines.append("**门槛来源**：`GATE_SPEC` 在运行前写入并包含在 `freeze_hash` 中；lift / A-B 密度比 1.20 是预注册的宽松下限（远低于原始材料“2–3 倍”的理想值）；`engine verdict=CERTIFIED` 使用引擎默认阈值（U≤5%、不可证≤1%）。")
    lines.append("")
    lines.append("## US 外部验证（2017–2022 年度形成日，250 交易日持有；SPY 价格基准）")
    lines.append("")
    lines.append("| 形成日 | A | B | U | E | U占比 | 不可证A/B | verdict | density_A | density_B | lift | median_A | median_B |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|")
    for c in U["cohort_verdicts"]:
        m = next((x for x in U["all"]["cohorts"] if x["formation_date"] == c["formation_date"]), {})
        lines.append(
            f"| {c['formation_date']} | {c['counts']['A']} | {c['counts']['B']} | {c['counts']['U']} | {c['counts']['E']} "
            f"| {_fmt_pct(c.get('u_ratio'))} | {_fmt_pct(c.get('unprovable_ratio_ab'))} | {c['verdict']} "
            f"| {_fmt_pct(m.get('density_A'))} | {_fmt_pct(m.get('density_B'))} | {_fmt_num(m.get('lift_A_vs_base'))} "
            f"| {_fmt_pct(m.get('median_return_A'))} | {_fmt_pct(m.get('median_return_B'))} |"
        )
    lines.append("")
    up = U["all"]["pooled"]
    lines.append("**US 合并 A/B 池**：")
    lines.append(f"- A: n={up['A']['n']}, valid={up['A']['return_valid_n']}, 不可证={up['A']['return_unprovable_n']}, good_true={up['A']['good_true_n']}/{up['A']['good_evaluable_n']}, density={_fmt_pct(up['density_A'])}")
    lines.append(f"- B: n={up['B']['n']}, valid={up['B']['return_valid_n']}, 不可证={up['B']['return_unprovable_n']}, good_true={up['B']['good_true_n']}/{up['B']['good_evaluable_n']}, density={_fmt_pct(up['density_B'])}")
    lines.append(f"- lift_A_vs_base={_fmt_num(up['lift_A_vs_base'])}；A/B density 比={_fmt_num(up['ab_density_ratio'])}；Fisher 单侧 p={_fmt_num(up['fisher_exact_one_sided_p'],6)}；z 检验单侧 p={_fmt_num(up['two_proportion_z_one_sided_p'],6)}")
    lines.append(f"- 中位数回报：A={_fmt_pct(up['median_return_A'])}，B={_fmt_pct(up['median_return_B'])}，差={_fmt_pct(up['median_return_diff_A_minus_B'])}，bootstrap 95% CI=[{_fmt_pct(up['median_diff_bootstrap_95ci']['ci_low'])}, {_fmt_pct(up['median_diff_bootstrap_95ci']['ci_high'])}]")
    lines.append(f"- 均值回报：A={_fmt_pct(up['A']['mean_return'])}，B={_fmt_pct(up['B']['mean_return'])}；正收益比例 A={_fmt_pct(up['A']['positive_ratio'],1)} vs B={_fmt_pct(up['B']['positive_ratio'],1)}；腰斩比例 A={_fmt_pct(up['A']['halved_ratio'],1)} vs B={_fmt_pct(up['B']['halved_ratio'],1)}")
    lines.append(f"- 窗口：density_A>B {up['windows_density_A_better']}/{up['windows_density_comparable']}；median_A>B {up['windows_median_A_better']}/{up['windows_median_comparable']}")
    lines.append(f"- 不可证原因（A/B 合并）：{dict(up['A']['return_unprovable_reasons'])} / {dict(up['B']['return_unprovable_reasons'])}")
    tr = verdict.get("us_tr_sensitivity")
    if tr:
        tp = tr["pooled"]
        lines.append("")
        lines.append("**SPY_TR 敏感性（同一批 US 评估行；基准=SPY raw+分红自建总收益）**：")
        lines.append(f"- density_A={_fmt_pct(tp['density_A'])} vs density_B={_fmt_pct(tp['density_B'])}；lift={_fmt_num(tp['lift_A_vs_base'])}；Fisher p={_fmt_num(tp['fisher_exact_one_sided_p'],6)}；median_A={_fmt_pct(tp['median_return_A'])} vs median_B={_fmt_pct(tp['median_return_B'])}")
    lines.append("")
    lines.append("## A 股端（规则定义/评估；2016–2022 年度形成日，250 交易日持有；000300 价格基准）")
    lines.append("")
    lines.append("| 形成日 | 角色 | A | B | U | E | U占比 | 不可证A/B | verdict | density_A | density_B | lift | median_A | median_B |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|")
    for c in A["cohort_verdicts"]:
        m = next((x for x in A["all"]["cohorts"] if x["formation_date"] == c["formation_date"]), {})
        lines.append(
            f"| {c['formation_date']} | {c.get('sample_role')} | {c['counts']['A']} | {c['counts']['B']} | {c['counts']['U']} | {c['counts']['E']} "
            f"| {_fmt_pct(c.get('u_ratio'))} | {_fmt_pct(c.get('unprovable_ratio_ab'))} | {c['verdict']} "
            f"| {_fmt_pct(m.get('density_A'))} | {_fmt_pct(m.get('density_B'))} | {_fmt_num(m.get('lift_A_vs_base'))} "
            f"| {_fmt_pct(m.get('median_return_A'))} | {_fmt_pct(m.get('median_return_B'))} |"
        )
    lines.append("")
    for role, label in (("in_sample", "A in-sample（2016–2018 形成）"), ("oos", "A 滚动 OOS（2019–2022 形成）")):
        part = A["by_role"].get(role)
        if not part:
            continue
        p = part["pooled"]
        lines.append(f"**{label}**：A n={p['A']['n']} valid={p['A']['return_valid_n']}，B n={p['B']['n']} valid={p['B']['return_valid_n']}；density_A={_fmt_pct(p['density_A'])} vs density_B={_fmt_pct(p['density_B'])}；lift={_fmt_num(p['lift_A_vs_base'])}；Fisher p={_fmt_num(p['fisher_exact_one_sided_p'],6)}；median_A={_fmt_pct(p['median_return_A'])} vs median_B={_fmt_pct(p['median_return_B'])}；density_A>B {p['windows_density_A_better']}/{p['windows_density_comparable']}；median_A>B {p['windows_median_A_better']}/{p['windows_median_comparable']}。")
    lines.append("")
    ap = A["all"]["pooled"]
    lines.append(f"- A 合并 A/B：density_A={_fmt_pct(ap['density_A'])} vs B={_fmt_pct(ap['density_B'])}；lift={_fmt_num(ap['lift_A_vs_base'])}；Fisher p={_fmt_num(ap['fisher_exact_one_sided_p'],6)}；median_A={_fmt_pct(ap['median_return_A'])} vs B={_fmt_pct(ap['median_return_B'])}；不可证 A/B 原因={dict(ap['A']['return_unprovable_reasons'])} / {dict(ap['B']['return_unprovable_reasons'])}")
    lines.append(f"- A 规则信号门槛（同 US 门槛）：{ {k: v for k, v in g['a_all'].items() if k.startswith('G_')} }")
    lines.append(f"- A in-sample 门槛：{ {k: v for k, v in (g['a_in_sample'] or {}).items() if k.startswith('G_')} }")
    lines.append(f"- A OOS 门槛：{ {k: v for k, v in (g['a_oos'] or {}).items() if k.startswith('G_')} }")
    lines.append("")
    if a_pf or us_pf:
        lines.append("## 组合回测（补充；只做多等权、年度调仓、T+1 次日开盘成交、费用+5bps 滑点；非主要判定）")
        lines.append("")
        for label, pf in (("A 股组合（000300 价格基准）", a_pf), ("US 组合（SPY 价格基准）", us_pf)):
            if not pf:
                continue
            m = pf["metrics"]
            lines.append(f"**{label}**：verdict=`{pf['verdict']}`；reason_codes={pf['reason_codes']}；区间 {pf['start_date']}..{pf['end_date']}。")
            lines.append(f"- 累计收益={_fmt_pct(m.get('cumulative_return'))}；年化={_fmt_pct(m.get('annualized_return'))}；最大回撤={_fmt_pct(m.get('max_drawdown'))}；Sharpe={_fmt_num(m.get('sharpe'))}；波动={_fmt_pct(m.get('annualized_volatility'))}")
            lines.append(f"- 基准累计={_fmt_pct(m.get('benchmark_cumulative_return'))}；超额累计={_fmt_pct(m.get('excess_cumulative_return'))}；年化超额={_fmt_pct(m.get('excess_annualized_return'))}；成本拖累={_fmt_pct(m.get('cost_drag'))}；换手={_fmt_num(m.get('total_turnover_ratio'))}")
            lines.append(f"- 成交/未成交/结算={pf['counts'].get('trades')}/{pf['counts'].get('unfilled_orders')}/{pf['counts'].get('settlements')}；未成交原因={pf.get('unfilled_reasons')}；未结算退市持仓={len(pf.get('unsettled_delisting_positions') or [])}")
        lines.append("")
    lines.append("## 认证缺口、限制与不得过度解读之处")
    lines.append("")
    for c in verdict["caveats"]:
        lines.append(f"- {c}")
    lines.append("- A 股 000300 为价格指数（非全收益）；US 基准 SPY 亦价格指数；总收益敏感性仅对 US SPY_TR 单列（无 A 股全收益指数）。")
    lines.append("- 退市/并购结算：A 股 terminal 多为 `delist_settlement_missing`；US 全部 `delist_settlement_missing`；持有期退市回报 fail-closed 为 UNPROVABLE，不作末行强平，故不可证占比偏高时判定只能 PARTIAL/INSUFFICIENT。")
    lines.append("- US 仅 `2016–2026` 有 kline；2016 年前退市的普通股不在池内，存在幸存者偏差缺口；`delisting_date` 由 ciks to / 最后成交根推导。")
    lines.append("- US 财报：`available` = SEC acceptanceDateTime（UTC naive）；仅 FY 10-K/10-K/A/10-KT/20-F/40-F 与资产负债表 instant（span=I）；单位只取 USD；同一 (cik,item,end) 多版本按 available 排序，`financial_at` 取 cutoff 前最新；US 财年非 Dec 时映射到 end.year-12-31 日历槽。")
    lines.append("- US spin-off（`splits` 中 spin=True，43 个事件在 2016-04..2023-09 窗口）不可由普通拆股因子表达，按 unclassified partial fail-closed；反向拆股以 ratio<1（bonus 负）计入。")
    lines.append("- US 无 ST/涨跌停；`require_limit_data=False` 仅表示无该制度，不代表可成交性/市场冲击已建模；组合执行仅按开盘价+滑点+5% volume 参与上限近似。")
    lines.append("- 规则仅 stock-level；行业/ROIC/估值维度未跨市场验证；结论不得外推到 `quality_industry` 全规则。")
    lines.append("")
    rec = verdict.get("normalization_reconciliation") or {}
    if rec:
        lines.append("## 与 us-normalize 最终口径对账（task-24）")
        lines.append("")
        for s in rec.get("summary_lines", []):
            lines.append(f"- {s}")
        lines.append("")
    lines.append("## 复跑")
    lines.append("")
    lines.append("```powershell")
    lines.append(r'& "D:\Mr.Q\掌控经济\value-dashboard\.agents\worktrees\audit-backtest-data-readiness\.venv\Scripts\python.exe" scripts/run_cross_market_validation.py --stage freeze')
    lines.append(r'& "D:\Mr.Q\掌控经济\value-dashboard\.agents\worktrees\audit-backtest-data-readiness\.venv\Scripts\python.exe" scripts/run_cross_market_validation.py --stage us --portfolio')
    lines.append(r'& "D:\Mr.Q\掌控经济\value-dashboard\.agents\worktrees\audit-backtest-data-readiness\.venv\Scripts\python.exe" scripts/run_cross_market_validation.py --stage a --portfolio')
    lines.append(r'& "D:\Mr.Q\掌控经济\value-dashboard\.agents\worktrees\audit-backtest-data-readiness\.venv\Scripts\python.exe" scripts/run_cross_market_validation.py --stage verdict')
    lines.append("```")
    lines.append("")
    rh = verdict.get("run_hashes") or {}
    lines.append(f"结果哈希：A run_id=`{rh.get('a', {}).get('run_id')}`，US run_id=`{rh.get('us', {}).get('run_id')}`；config_hash/snapshot_hash/result_hash 见 `a_share_run.json` / `us_run.json`；`a_share_replay.json` / `us_replay.json` 为 REPLAY_OK/DATA_DRIFT 校验。")
    lines.append("")
    text = "\n".join(lines) + "\n"
    (out / "cross_market_report.md").write_text(text, encoding="utf-8")
    return text


def stage_verdict(args: argparse.Namespace) -> dict[str, Any]:
    out = Path(args.out_dir)
    a_run = _read_json(out / "a_share_run.json")
    us_run = _read_json(out / "us_run.json")
    tr = _read_json(out / "us_spy_tr_summary.json") if (out / "us_spy_tr_summary.json").exists() else None
    defs = _read_json(out / "definitions.json") if (out / "definitions.json").exists() else {}
    a_pf = _read_json(out / "a_portfolio_summary.json") if (out / "a_portfolio_summary.json").exists() else None
    us_pf = _read_json(out / "us_portfolio_summary.json") if (out / "us_portfolio_summary.json").exists() else None
    verdict = cross_market_verdict(a_run["payload"], us_run["payload"], us_tr_summary=tr)
    rec_path = out / "normalization_reconciliation.json"
    if rec_path.exists():
        verdict["normalization_reconciliation"] = _read_json(rec_path)
    verdict["run_hashes"] = {
        "a": {k: a_run.get(k) for k in ("run_id", "config_hash", "snapshot_hash", "result_hash", "verdict", "reason_codes", "generated_at", "engine_version")},
        "us": {k: us_run.get(k) for k in ("run_id", "config_hash", "snapshot_hash", "result_hash", "verdict", "reason_codes", "generated_at", "engine_version")},
    }
    verdict["portfolio"] = {"a": a_pf, "us": us_pf}
    _write_json(out / "cross_market_verdict.json", verdict)
    _report(verdict, defs, out, a_pf=a_pf, us_pf=us_pf)
    print("VERDICT", verdict["verdict"], "reasons", verdict["reason_codes"])
    print("US engine", verdict["us_data_certification"]["engine_overall_verdict"], "A engine", verdict["a_summary"]["overall_verdict"])
    print("gates US", json.dumps(verdict["gates"]["us"], ensure_ascii=False))
    print("report", out / "cross_market_report.md")
    return verdict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A→US cross-market external validation runner")
    parser.add_argument("--stage", choices=["freeze", "a", "us", "verdict", "all"], default="all")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    parser.add_argument("--a-staging-root", default=str(DEFAULT_A_STAGING))
    parser.add_argument("--a-slice", default=str(DEFAULT_A_SLICE))
    parser.add_argument("--rebuild-slice", action="store_true")
    parser.add_argument("--us-opendata", default=str(DEFAULT_US_OPENDATA))
    parser.add_argument("--us-cache", default=str(DEFAULT_US_CACHE))
    parser.add_argument("--reuse-us-frames", action="store_true")
    parser.add_argument("--portfolio", action="store_true", help="also run equal-weight portfolio (supplementary)")
    args = parser.parse_args(argv)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if args.stage in ("freeze", "all"):
        stage_freeze(args)
    if args.stage in ("us", "all"):
        stage_us(args)
    if args.stage in ("a", "all"):
        stage_a(args)
    if args.stage == "all":
        args.portfolio = args.portfolio or False
    if args.stage in ("verdict", "all"):
        stage_verdict(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
