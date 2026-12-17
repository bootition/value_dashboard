"""A→US 跨市场外部验证：规则冻结、A 股训练/滚动 OOS、US 外部 OOS、门槛与统计显著性。

用户/原始材料要求（`额外资料/Google Gemini.md`，第四步压力测试）：
1. 包含退市/破产（不做幸存者偏差）；2. 多周期滚动；3. **跨市场样本外**（规则先在 A 股定死，
   原封不动拿到 US）；4. 逐条件消融。

本模块只做“可复跑的协议 + 统计 + 判定”，不触及 A 股正式库；数据分别由 A 股 staging
（只读）与 `us_staging.UsStagingData` 提供。

**冻结规则（A 股端定，之后不得改）**：``quality_compounder_stock_v1``

- ROE ≥ 15%：原始材料“从基本面角度：未来 5 年平均 ROE > 15%，且无年度亏损”。
- OCF/净利润 ≥ 80%：利润含金量/自由现金流转化（原始材料“现金流转化率”）。
- 资产负债率 ≤ 60%：排雷/杠杆约束（原始材料“暴雷率/防御盾牌”）。
- 净利率 ≥ 10%：盈利质量（原始材料“高 ROIC/高毛利”的 stock-level 可比代理）。

**为什么不是 quality_industry，也没有 ROIC/行业集中度/估值分位**：AlphaPilot US opendata
没有行业（GICS/SIC/申万）字段，`industry_as_of` 无法在不造假的前提下构造；`debt` 标签只覆盖
约 1/3–1/2 的 SEC 年报披露者（US FY2014–2021 约 1.8k–2.6k CIK vs 净利润 3.6k–5.5k CIK），
ROIC 所需有息负债在 US 大面积缺失。因此冻结规则只用两市场都可从 SEC 年报稳定取得的
stock-level 指标；行业面板与 ROIC/估值维度列为**跨市场认证缺口**，不得伪称已验证。

**门槛（运行前冻结，不按收益挑）**
- 数据/样本：每 cohort A、B 的 return_valid ≥ 20 / 50；U ≤ 5%；A/B 不可证 ≤ 1%（引擎默认）；
  全 cohort 期末窗口完整、分区对账通过、无缺基准。
- 信号：US 合并 A/B 池 density_A > density_B 且单侧 Fisher p ≤ 0.05，且 lift vs base ≥ 1.2 且
  A/B density 比 ≥ 1.2；合并 median_return_A > median_return_B；≥60% 可评估 cohort 的
  density_A > density_B。
- 判定：全部门槛通过且数据认证 CERTIFIED → `CROSS_MARKET_VALIDATED`；信号门槛通过但引擎
  verdict 非 CERTIFIED（例如 U 占比/不可证回报超过默认阈值）→ `POSITIVE_SIGNAL_DATA_PARTIAL`；
  样本足够但信号门槛未过 → `NOT_VALIDATED`；样本不足 → `INSUFFICIENT_SAMPLE`。
- 显著性只在 A/B 可评估子集上检验；cohort 在时间上不重叠（annual+250 交易日），但同一股票
  跨年重复出现、A/B 并非独立同分布；p 值为探索性、未做多重检验校正。

注意：walk_forward/rule_selected_on 仅用于 A 股滚动角色划分。冻结规则来自原始材料的原则性阈值，
**没有根据任何收益结果调参**；因此 `rule_selected_on=None`，并以冻结文件 hash 验证不变。
"""
from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from app.core.backtest.contracts import (
    PolicyViolation,
    as_date,
    mean,
    median,
    stable_hash,
)
from app.core.backtest.data import BacktestData
from app.core.backtest.engine import DEFAULT_DEFINITION, normalize_definition
from app.core.backtest.event_study import _is_good, _normalize_good_outcome, benchmark_window
from app.core.backtest.rules import normalize_rule, rule_hash

CROSS_MARKET_PROTOCOL_VERSION = "cross_market_us_validation_v1"
FROZEN_RULE_NAME = "quality_compounder_stock_v1"

#: 冻结规则（A 股端定；US 原样套用；hash 校验，禁止事后改阈值）。
FROZEN_RULE: dict[str, Any] = {
    "name": FROZEN_RULE_NAME,
    "match": "all",
    "conditions": [
        {"field": "stock.roe", "op": ">=", "value": 0.15},
        {"field": "stock.ocf_to_net_profit", "op": ">=", "value": 0.80},
        {"field": "stock.debt_ratio", "op": "<=", "value": 0.60},
        {"field": "stock.net_margin", "op": ">=", "value": 0.10},
    ],
    "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1},
}

RULE_DESIGN_RATIONALE: dict[str, Any] = {
    "source": "额外资料/Google Gemini.md 第四步（四项压力测试）与第一步（ROE>15% 标尺）",
    "conditions": {
        "stock.roe>=0.15": "原始材料：未来5年平均 ROE>15% 且无年度亏损；PIT 用最近已披露年报 ROE。",
        "stock.ocf_to_net_profit>=0.80": "原始材料：现金流转化率/自由现金流含金量；经营现金流/净利润。",
        "stock.debt_ratio<=0.60": "原始材料：暴雷率/防御盾牌 → 杠杆上限（总负债/总资产）。",
        "stock.net_margin>=0.10": "原始材料：高质量盈利（ROIC/高毛利的 stock-level 可比代理，净利率）。",
    },
    "thresholds_origin": "原则性整数阈值（15%/80%/60%/10%），来自原始材料；未用任何回测收益调参。",
    "not_tuned_on_returns": True,
    "industry_omitted_because": "AlphaPilot US opendata 无 GICS/SIC/行业字段；不硬造行业。",
    "roic_omitted_because": "US 年报 debt 标签覆盖仅约 1.8k–2.6k CIK（vs 净利润 3.6k–5.5k），ROIC 所需有息负债大面积缺失；不把缺失当 0。",
    "valuation_omitted_because": "US shares/shares_classes.counted 语义未认证；不造 PE/PB 历史分位。",
    "a_training_window": "2016–2022 年度形成日（2016-05..2022-05，250 交易日持有）；in-sample 2016–2018，OOS 2019–2022",
    "us_external_window": "2017–2022 年度形成日（2017-05..2022-05，250 交易日持有）",
}

A_FORMATION = {"start": "2016-05-01", "end": "2022-12-31", "frequency": "annual", "holding_days": 250}
US_FORMATION = {"start": "2017-05-01", "end": "2022-12-31", "frequency": "annual", "holding_days": 250}
A_WALK_FORWARD = {
    "train_start": "2016-05-01", "train_end": "2018-12-31",
    "test_start": "2019-01-01", "test_end": "2022-12-31",
}
DEFAULT_THRESHOLDS: dict[str, float | int] = {
    "min_A": 20, "min_B": 50, "max_u_ratio": 0.05, "max_unprovable_ratio": 0.01,
}
GATE_SPEC: dict[str, Any] = {
    "fisher_alpha": 0.05,
    "min_lift_A_vs_base": 1.20,
    "min_ab_density_ratio": 1.20,
    "min_cohort_consistency": 0.60,
    "require_density_A_gt_B": True,
    "require_median_return_A_gt_B": True,
    "require_certified_for_full_validation": True,
}

#: US 研究费用表（非官方费率认证；仅研究假设）：佣金 2 bps、无最低佣金、卖出 SEC fee 0.00278%、
#: 无印花税/过户费。A 股用引擎默认研究表（佣金 2.5bps、最低 5 元、卖出印花 10/5bps、过户 0.1bps）。
US_RESEARCH_FEE_SCHEDULE: tuple[dict[str, Any], ...] = ({
    "effective_from": None, "effective_to": None,
    "commission_rate": 0.0002, "min_commission": 0.0,
    "stamp_duty_sell": 0.0000278, "transfer_fee_rate": 0.0,
},)

RULE_HASH = rule_hash(FROZEN_RULE)


# ── 冻结与校验 ────────────────────────────────────────────────────────
def freeze_payload() -> dict[str, Any]:
    """确定性规则冻结记录（不含时间戳；同一规则/理由/窗口 → 同一 freeze_hash）。"""
    norm = normalize_rule(FROZEN_RULE)
    body = {
        "protocol": CROSS_MARKET_PROTOCOL_VERSION,
        "rule": norm,
        "rule_hash": RULE_HASH,
        "rationale": RULE_DESIGN_RATIONALE,
        "a_formation": A_FORMATION,
        "a_walk_forward": A_WALK_FORWARD,
        "us_formation": US_FORMATION,
        "thresholds": DEFAULT_THRESHOLDS,
        "good_outcome": {"kind": "beat_benchmark", "benchmark_a": "000300", "benchmark_us": "SPY",
                         "benchmark_us_total_return_sensitivity": "SPY_TR"},
        "gate_spec": GATE_SPEC,
    }
    return {**body, "freeze_hash": stable_hash(body)}


def verify_frozen_payload(payload: Mapping[str, Any]) -> bool:
    """校验外部冻结文件未被篡改：rule_hash 与 freeze_hash 都要匹配。"""
    if not isinstance(payload, Mapping):
        return False
    rule = payload.get("rule")
    if rule is None or rule_hash(rule) != payload.get("rule_hash") or payload.get("rule_hash") != RULE_HASH:
        return False
    body = {k: v for k, v in payload.items() if k != "freeze_hash"}
    return stable_hash(body) == payload.get("freeze_hash")


def assert_frozen_rule(rule: Mapping[str, Any] | None = None) -> None:
    """运行前断言：US 使用的规则必须与冻结规则 hash 完全一致；改阈值立即抛 PolicyViolation。"""
    r = FROZEN_RULE if rule is None else rule
    if rule_hash(r) != RULE_HASH:
        raise PolicyViolation(
            "cross-market rule was modified after freeze: rule_hash "
            f"{rule_hash(r)} != frozen {RULE_HASH}"
        )


def load_or_write_freeze(path: str | Path) -> dict[str, Any]:
    """首次写入冻结文件；已存在则校验并拒绝被改过的文件。"""
    p = Path(path)
    payload = freeze_payload()
    if p.exists():
        import json

        stored = json.loads(p.read_text(encoding="utf-8"))
        if not verify_frozen_payload(stored):
            raise PolicyViolation(f"frozen rule file {p} failed hash verification; refusing to run")
        return stored
    p.parent.mkdir(parents=True, exist_ok=True)
    import json

    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


# ── 两市场 definition（只有市场参数不同，rule 相同）────────────────────
def build_a_definition(
    *,
    rule: Mapping[str, Any] | None = None,
    walk_forward: Mapping[str, Any] | None = None,
    run_ablation: bool = False,
) -> dict[str, Any]:
    """A 股规则评估：交易约束按 A 股制度；walk_forward 划分 A 股 in-sample/OOS。"""
    r = normalize_rule(FROZEN_RULE if rule is None else rule)
    definition = {
        **DEFAULT_DEFINITION,
        "mode": "research_ab",
        "name": "cross_market__a_share_rule_definition",
        "rule": r,
        "formation": dict(A_FORMATION),
        "benchmark_id": "000300",
        "good_outcome": {"kind": "beat_benchmark"},
        "walk_forward": dict(A_WALK_FORWARD) if walk_forward is None else dict(walk_forward),
        "rule_selected_on": None,
        "thresholds": dict(DEFAULT_THRESHOLDS),
        "execution": {
            "rights_policy": "decline",
            "entry_defer_days": 0,
            "require_limit_data": True,
        },
        "market": {
            "taxonomy": "capco_association", "level": "L1",
            "lookback_years": 5, "hurdle": 0.10, "hurdle_basis": "after_tax",
        },
        "portfolio": {
            **DEFAULT_DEFINITION["portfolio"],
            "initial_cash": 1_000_000.0, "lot_size": 100, "fee_schedule": None,
            "slippage_bps": 5.0, "max_participation_pct": 0.05,
            "risk_free_rate": 0.0, "start_date": "2016-05-01", "end_date": "2023-06-30",
        },
        "research": {"run_ablation": bool(run_ablation)},
        "panel": {"mode": "P", "as_of": None, "cutoff": None},
    }
    return normalize_definition(definition)


def build_us_definition(
    *,
    rule: Mapping[str, Any] | None = None,
    benchmark_id: str = "SPY",
    run_ablation: bool = False,
) -> dict[str, Any]:
    """US 外部验证：规则 hash 必须与冻结一致；市场制度按 US 适配（无涨跌停/无 ST/1 股整手/研究费用）。"""
    r = normalize_rule(FROZEN_RULE if rule is None else rule)
    assert_frozen_rule(r)
    definition = {
        **DEFAULT_DEFINITION,
        "mode": "research_ab",
        "name": "cross_market__us_external_validation",
        "rule": r,
        "formation": dict(US_FORMATION),
        "benchmark_id": benchmark_id,
        "good_outcome": {"kind": "beat_benchmark"},
        "walk_forward": None,
        "rule_selected_on": None,
        "thresholds": dict(DEFAULT_THRESHOLDS),
        "execution": {
            "rights_policy": "decline",
            "entry_defer_days": 0,
            "require_limit_data": False,  # US 无涨跌停/无逐日限价数据；不得用 A 股默认 True
        },
        "market": {
            "taxonomy": "us_none_industry_absent", "level": "L1",
            "lookback_years": 5, "hurdle": 0.10, "hurdle_basis": "after_tax",
        },
        "portfolio": {
            **DEFAULT_DEFINITION["portfolio"],
            "initial_cash": 1_000_000.0, "lot_size": 1,
            "fee_schedule": [dict(e) for e in US_RESEARCH_FEE_SCHEDULE],
            "slippage_bps": 5.0, "max_participation_pct": 0.05,
            "risk_free_rate": 0.0, "start_date": "2017-05-01", "end_date": "2023-06-30",
        },
        "research": {"run_ablation": bool(run_ablation)},
        "panel": {"mode": "P", "as_of": None, "cutoff": None},
    }
    return normalize_definition(definition)


def assert_same_frozen_rule(a_definition: Mapping[str, Any], us_definition: Mapping[str, Any]) -> bool:
    """两市场 definition 的 rule 必须完全相同（normalize 后 hash 相等）。"""
    ah = rule_hash(a_definition["rule"])
    uh = rule_hash(us_definition["rule"])
    if ah != RULE_HASH or uh != RULE_HASH or ah != uh:
        raise PolicyViolation(f"rule drift across markets: A={ah} US={uh} frozen={RULE_HASH}")
    return True


# ── 统计工具（无 scipy；确定性）─────────────────────────────────────────
def _log_hypergeom_pmf(k: int, N: int, K: int, n: int) -> float:
    """log P(X=k) for X ~ Hypergeom(N, K, n)."""
    if k < max(0, n + K - N) or k > min(n, K):
        return float("-inf")
    return (
        math.lgamma(K + 1) - math.lgamma(k + 1) - math.lgamma(K - k + 1)
        + math.lgamma(N - K + 1) - math.lgamma(n - k + 1) - math.lgamma(N - K - n + k + 1)
        - (math.lgamma(N + 1) - math.lgamma(n + 1) - math.lgamma(N - n + 1))
    )


def fisher_exact_one_sided(
    a_success: int, a_fail: int, b_success: int, b_fail: int
) -> float:
    """Fisher 精确检验单侧 p：A 的好结果密度高于 B（X= A successes ~ Hypergeom）。"""
    N = a_success + a_fail + b_success + b_fail
    K = a_success + b_success
    n = a_success + a_fail
    if N <= 0 or K <= 0 or n <= 0 or a_success < 0 or b_success < 0:
        return 1.0
    lo = max(a_success, n + K - N)
    hi = min(n, K)
    if lo > hi:
        return 0.0
    p = 0.0
    for k in range(int(lo), int(hi) + 1):
        lp = _log_hypergeom_pmf(k, N, K, n)
        if lp > -700:
            p += math.exp(lp)
    return min(1.0, p)


def two_proportion_z_one_sided(a_success: int, a_total: int, b_success: int, b_total: int) -> float:
    """两比例 z 检验单侧 p（A>B；正态近似，仅作 Fisher 的对照）。"""
    if a_total <= 0 or b_total <= 0:
        return 1.0
    p1, p2 = a_success / a_total, b_success / b_total
    pool = (a_success + b_success) / (a_total + b_total)
    se = math.sqrt(max(1e-18, pool * (1.0 - pool) * (1.0 / a_total + 1.0 / b_total)))
    z = (p1 - p2) / se
    return 0.5 * (1.0 - math.erf(z / math.sqrt(2.0)))


def bootstrap_diff_ci(
    a_values: list[float],
    b_values: list[float],
    *,
    stat: str = "median",
    n_boot: int = 2000,
    seed: int = 20261217,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """deterministic bootstrap CI for stat(A) - stat(B)（median 或 mean）。"""
    if not a_values or not b_values:
        return {"stat": stat, "diff": None, "ci_low": None, "ci_high": None, "n_boot": 0, "seed": seed}
    fn = median if stat == "median" else mean
    point = float(fn(a_values)) - float(fn(b_values))  # type: ignore[arg-type]
    rng = random.Random(int(seed))
    na, nb = len(a_values), len(b_values)
    diffs: list[float] = []
    for _ in range(int(n_boot)):
        sa = [a_values[rng.randrange(na)] for _ in range(na)]
        sb = [b_values[rng.randrange(nb)] for _ in range(nb)]
        diffs.append(float(fn(sa)) - float(fn(sb)))  # type: ignore[arg-type]
    diffs.sort()
    lo_idx = int(alpha / 2 * (len(diffs) - 1))
    hi_idx = int((1 - alpha / 2) * (len(diffs) - 1))
    return {
        "stat": stat, "diff": round(point, 6),
        "ci_low": round(diffs[lo_idx], 6), "ci_high": round(diffs[hi_idx], 6),
        "n_boot": int(n_boot), "seed": int(seed),
        "ci_includes_zero": bool(diffs[lo_idx] <= 0.0 <= diffs[hi_idx]),
    }


# ── 结果提取与汇总 ────────────────────────────────────────────────────
def extract_entries(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把各 cohort 的 A/B 评估行摊平成带 formation_date/sample_role/cohort_verdict 的列表。"""
    out: list[dict[str, Any]] = []
    for c in payload.get("cohorts", []):
        cf = c.get("formation_date")
        role = c.get("sample_role")
        verdict = c.get("verdict")
        for r in c.get("entries", []):
            e = dict(r)
            e["formation_date"] = cf
            e["sample_role"] = role
            e["cohort_verdict"] = verdict
            out.append(e)
    return out


def _group_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    valid = [r for r in rows if r.get("return_status") == "PROVABLE" and r.get("gross_return") is not None]
    rets = [float(r["gross_return"]) for r in valid]
    good_eval = [r for r in valid if r.get("good_outcome") is not None]
    good_true = sum(1 for r in good_eval if r["good_outcome"] is True)
    unprov = [r for r in rows if not (r.get("return_status") == "PROVABLE" and r.get("gross_return") is not None)]
    unprov_reasons = Counter(str(r.get("return_reason") or "unknown") for r in unprov)
    delisted = [r for r in rows if r.get("delisted_during_hold")]
    settled = [r for r in delisted if r.get("settled") is True]
    return {
        "n": total,
        "return_valid_n": len(valid),
        "return_unprovable_n": len(unprov),
        "return_unprovable_reasons": dict(sorted(unprov_reasons.items())),
        "good_evaluable_n": len(good_eval),
        "good_true_n": good_true,
        "density": (good_true / len(good_eval)) if good_eval else None,
        "median_return": median(rets),
        "mean_return": mean(rets),
        "positive_ratio": (sum(1 for x in rets if x > 0) / len(rets)) if rets else None,
        "halved_ratio": (sum(1 for x in rets if x <= -0.5) / len(rets)) if rets else None,
        "delisted_n": len(delisted),
        "delisted_settled_n": len(settled),
        "delisted_unsettled_n": len(delisted) - len(settled),
        "returns": rets,
    }


def summarize_entries(
    entries: Iterable[Mapping[str, Any]],
    *,
    min_A: int = 20,
    min_B: int = 50,
    n_boot: int = 2000,
    seed: int = 20261217,
    label: str | None = None,
) -> dict[str, Any]:
    """合并 A/B 池统计：密度/Lift/Fisher p/中位数/均值/bootstrap CI/cohort 一致性。"""
    rows = [dict(e) for e in entries]
    a_rows = [r for r in rows if r.get("group") == "A"]
    b_rows = [r for r in rows if r.get("group") == "B"]
    sa = _group_stats(a_rows)
    sb = _group_stats(b_rows)
    a_rets, b_rets = sa.pop("returns"), sb.pop("returns")
    good_a, good_b = sa["good_true_n"], sb["good_true_n"]
    n_good_eval = sa["good_evaluable_n"] + sb["good_evaluable_n"]
    base_density = (good_a + good_b) / n_good_eval if n_good_eval else None
    density_a, density_b = sa["density"], sb["density"]
    lift = (density_a / base_density) if density_a is not None and base_density not in (None, 0.0) else None
    ab_ratio = (density_a / density_b) if density_a is not None and density_b not in (None, 0.0) else None
    fisher_p = fisher_exact_one_sided(
        sa["good_true_n"], sa["good_evaluable_n"] - sa["good_true_n"],
        sb["good_true_n"], sb["good_evaluable_n"] - sb["good_true_n"],
    ) if n_good_eval else 1.0
    z_p = two_proportion_z_one_sided(
        sa["good_true_n"], sa["good_evaluable_n"], sb["good_true_n"], sb["good_evaluable_n"]
    ) if n_good_eval else 1.0
    # cohort consistency（按 formation_date）
    by_cohort: dict[str, dict[str, Any]] = defaultdict(lambda: {"A": [], "B": []})
    for r in rows:
        by_cohort[str(r.get("formation_date"))][r["group"]].append(r)
    cohort_metrics: list[dict[str, Any]] = []
    wins_density = comp_density = wins_median = comp_median = 0
    for cf in sorted(by_cohort):
        cr = by_cohort[cf]
        ca = _group_stats(cr["A"])
        cb = _group_stats(cr["B"])
        ca.pop("returns", None)
        cb.pop("returns", None)
        da, db = ca["density"], cb["density"]
        ma, mb = ca["median_return"], cb["median_return"]
        if da is not None and db is not None:
            comp_density += 1
            wins_density += int(da > db)
        if ma is not None and mb is not None:
            comp_median += 1
            wins_median += int(ma > mb)
        good_eval_sum = ca["good_evaluable_n"] + cb["good_evaluable_n"]
        cohort_base = ((ca["good_true_n"] + cb["good_true_n"]) / good_eval_sum) if good_eval_sum else None
        cohort_lift = (da / cohort_base) if da is not None and cohort_base not in (None, 0.0) else None
        cohort_metrics.append({
            "formation_date": cf,
            "A": {k: ca[k] for k in ("n", "return_valid_n", "return_unprovable_n", "good_evaluable_n", "good_true_n", "density", "median_return", "mean_return")},
            "B": {k: cb[k] for k in ("n", "return_valid_n", "return_unprovable_n", "good_evaluable_n", "good_true_n", "density", "median_return", "mean_return")},
            "density_A": da, "density_B": db, "median_return_A": ma, "median_return_B": mb,
            "density_A_gt_B": (da > db) if da is not None and db is not None else None,
            "lift_A_vs_base": cohort_lift,
        })
    sample_ok = sa["return_valid_n"] >= int(min_A) and sb["return_valid_n"] >= int(min_B)
    med_ci = bootstrap_diff_ci(a_rets, b_rets, stat="median", n_boot=n_boot, seed=seed)
    mean_ci = bootstrap_diff_ci(a_rets, b_rets, stat="mean", n_boot=n_boot, seed=seed + 1)
    return {
        "label": label,
        "n_entries_considered": len(rows),
        "pooled": {
            "A": sa, "B": sb,
            "density_A": density_a, "density_B": density_b,
            "base_density_A_plus_B": base_density,
            "lift_A_vs_base": lift,
            "ab_density_ratio": ab_ratio,
            "density_A_gt_B": (density_a > density_b) if density_a is not None and density_b is not None else None,
            "fisher_exact_one_sided_p": fisher_p,
            "two_proportion_z_one_sided_p": z_p,
            "median_return_A": sa["median_return"],
            "median_return_B": sb["median_return"],
            "median_return_diff_A_minus_B": (sa["median_return"] - sb["median_return"]) if sa["median_return"] is not None and sb["median_return"] is not None else None,
            "median_diff_bootstrap_95ci": med_ci,
            "mean_return_diff_A_minus_B": (sa["mean_return"] - sb["mean_return"]) if sa["mean_return"] is not None and sb["mean_return"] is not None else None,
            "mean_diff_bootstrap_95ci": mean_ci,
            "sample_ok": sample_ok,
            "min_A": int(min_A), "min_B": int(min_B),
            "n_cohorts": len(by_cohort),
            "windows_density_A_better": wins_density,
            "windows_density_comparable": comp_density,
            "windows_median_A_better": wins_median,
            "windows_median_comparable": comp_median,
            "cohort_density_consistency": (wins_density / comp_density) if comp_density else None,
        },
        "cohorts": cohort_metrics,
        "caveats": [
            "A/B 样本为可评估子集（U=缺指标，不进入 A/B）；U 占比另见 cohort counts。",
            "同一股票跨年重复出现，cohort 非独立同分布；p 值为探索性、未做多重检验校正。",
            "中位数/均值差用确定性 bootstrap（resample stocks），CI 为近似。",
            "density 为“跑赢基准”的好结果密度；基准为价格指数（A 000300）或 ETF（US SPY/SPY_TR）。",
        ],
    }


def summarize_payload(
    payload: Mapping[str, Any],
    *,
    min_A: int = 20,
    min_B: int = 50,
    n_boot: int = 2000,
    seed: int = 20261217,
) -> dict[str, Any]:
    """将 run payload 汇总为合并池 + 分 cohort + in-sample/OOS 分片。"""
    entries = extract_entries(payload)
    total = summarize_entries(entries, min_A=min_A, min_B=min_B, n_boot=n_boot, seed=seed, label="all")
    parts: dict[str, Any] = {}
    for role in ("in_sample", "oos"):
        sub = [e for e in entries if e.get("sample_role") == role]
        if sub:
            parts[role] = summarize_entries(sub, min_A=min_A, min_B=min_B, n_boot=n_boot, seed=seed, label=role)
    if not payload.get("walk_forward"):
        parts["external"] = {
            "note": "no walk_forward: all cohorts are external / not_split; US uses them as external OOS",
            "sample_roles": sorted({str(e.get("sample_role")) for e in entries}),
        }
    cohort_verdicts = [
        {"formation_date": c["formation_date"], "sample_role": c.get("sample_role"),
         "verdict": c["verdict"], "reason_codes": c["reason_codes"],
         "counts": c["counts"], "u_ratio": c.get("u_ratio"),
         "unprovable_ratio_ab": c.get("unprovable_ratio_ab"),
         "sample_ok": c.get("sample_ok"), "warnings": c.get("warnings")}
        for c in payload.get("cohorts", [])
    ]
    return {
        "overall_verdict": payload.get("overall_verdict"),
        "reason_codes": payload.get("reason_codes"),
        "warnings": payload.get("warnings"),
        "held_out": payload.get("held_out"),
        "walk_forward": payload.get("walk_forward"),
        "formation_dates": payload.get("formation_dates"),
        "rule_hash": rule_hash(payload.get("rule", FROZEN_RULE)),
        "cohort_verdicts": cohort_verdicts,
        "all": total,
        "by_role": parts,
        "aggregate": payload.get("aggregate"),
        "oos_summary": payload.get("oos_summary"),
    }


def recompute_with_benchmark(
    payload: Mapping[str, Any],
    data: BacktestData,
    *,
    benchmark_id: str,
    good_outcome: Mapping[str, Any] | None = None,
    n_boot: int = 2000,
    seed: int = 20261217,
) -> dict[str, Any]:
    """同一批评估行改用另一基准（如 SPY_TR）重算 good_outcome/density（不改 returns/分组）。"""
    spec = _normalize_good_outcome(good_outcome or {"kind": "beat_benchmark"})
    entries = extract_entries(payload)
    recomputed: list[dict[str, Any]] = []
    missing_bm = 0
    for e in entries:
        e2 = dict(e)
        if e.get("return_status") == "PROVABLE" and e.get("gross_return") is not None and e.get("entry_date") and e.get("exit_date"):
            entry_d = as_date(e["entry_date"])
            exit_d = as_date(e["exit_date"])
            bm = benchmark_window(data, benchmark_id, entry_d, exit_d)
            e2["benchmark_return_sensitivity"] = bm.get("return")
            e2["benchmark_basis_sensitivity"] = bm.get("basis")
            if bm.get("return") is None and spec["kind"] == "beat_benchmark":
                missing_bm += 1
                e2["good_outcome"] = None
            else:
                e2["good_outcome"] = _is_good(float(e["gross_return"]), bm.get("return"), int((exit_d - entry_d).days), spec)
        else:
            e2["good_outcome"] = None
        recomputed.append(e2)
    summary = summarize_entries(recomputed, n_boot=n_boot, seed=seed, label=f"benchmark={benchmark_id}")
    summary["benchmark_id"] = benchmark_id
    summary["good_outcome"] = spec
    summary["benchmark_missing_for_good_outcome"] = missing_bm
    return summary


# ── 判定 ──────────────────────────────────────────────────────────────
def _signal_gates(summary: Mapping[str, Any], gate: Mapping[str, Any] = GATE_SPEC) -> dict[str, Any]:
    pooled = summary["pooled"]
    da, db = pooled["density_A"], pooled["density_B"]
    p = pooled["fisher_exact_one_sided_p"]
    lift = pooled["lift_A_vs_base"]
    abr = pooled["ab_density_ratio"]
    med_a, med_b = pooled["median_return_A"], pooled["median_return_B"]
    cons = pooled["cohort_density_consistency"]
    g = {
        "G_density_direction": bool(da is not None and db is not None and da > db),
        "G_density_significance": bool(da is not None and db is not None and da > db and p is not None and p <= gate["fisher_alpha"]),
        "G_lift_vs_base": bool(lift is not None and lift >= gate["min_lift_A_vs_base"]),
        "G_ab_density_ratio": bool(abr is not None and abr >= gate["min_ab_density_ratio"]),
        "G_median_return_direction": bool(med_a is not None and med_b is not None and med_a > med_b),
        "G_cohort_consistency": bool(cons is not None and cons >= gate["min_cohort_consistency"]),
    }
    g["signal_pass"] = bool(
        g["G_density_significance"] and g["G_lift_vs_base"] and g["G_ab_density_ratio"]
        and g["G_median_return_direction"] and g["G_cohort_consistency"]
    )
    return g


def cross_market_verdict(
    a_payload: Mapping[str, Any],
    us_payload: Mapping[str, Any],
    *,
    us_tr_summary: Mapping[str, Any] | None = None,
    gate: Mapping[str, Any] = GATE_SPEC,
    n_boot: int = 2000,
    seed: int = 20261217,
) -> dict[str, Any]:
    """按冻结门槛判定跨市场结果；分开报告“数据认证”和“假设信号”。"""
    a_summary = summarize_payload(a_payload, n_boot=n_boot, seed=seed)
    us_summary = summarize_payload(us_payload, n_boot=n_boot, seed=seed)
    us_gates = _signal_gates(us_summary["all"], gate)
    a_gates_all = _signal_gates(a_summary["all"], gate)
    a_in = a_summary["by_role"].get("in_sample")
    a_oos = a_summary["by_role"].get("oos")
    a_in_gates = _signal_gates(a_in, gate) if a_in else None
    a_oos_gates = _signal_gates(a_oos, gate) if a_oos else None
    us_overall = us_payload.get("overall_verdict")
    us_certified = us_overall == "CERTIFIED"
    us_sample_ok = bool(us_summary["all"]["pooled"]["sample_ok"])
    us_gate = {
        "G_sufficient_sample": us_sample_ok,
        "G_data_certified": us_certified,
        "G_density_direction": us_gates["G_density_direction"],
        "G_density_significance": us_gates["G_density_significance"],
        "G_lift_vs_base": us_gates["G_lift_vs_base"],
        "G_ab_density_ratio": us_gates["G_ab_density_ratio"],
        "G_median_return_direction": us_gates["G_median_return_direction"],
        "G_cohort_consistency": us_gates["G_cohort_consistency"],
    }
    signal_pass = us_gates["signal_pass"]
    if not us_sample_ok:
        verdict = "INSUFFICIENT_SAMPLE"
        reasons = ["us_sample_below_min_A_min_B"]
    elif signal_pass and us_certified:
        verdict = "CROSS_MARKET_VALIDATED"
        reasons = []
    elif signal_pass and not us_certified:
        verdict = "POSITIVE_SIGNAL_DATA_PARTIAL"
        reasons = ["engine_verdict_not_CERTIFIED:" + str(us_overall)]
    else:
        verdict = "NOT_VALIDATED"
        reasons = [k for k, v in us_gates.items() if k.startswith("G_") and not v and k not in ("G_data_certified",)]
    us_counts = [c.get("counts", {}) for c in us_payload.get("cohorts", [])]
    total_u, total_elig, total_e = 0, 0, 0
    for c in us_counts:
        total_u += int(c.get("U", 0))
        total_elig += int(c.get("A", 0)) + int(c.get("B", 0)) + int(c.get("U", 0))
        total_e += int(c.get("E", 0))
    a_in_pass = bool(a_in_gates and a_in_gates.get("signal_pass"))
    a_oos_pass = bool(a_oos_gates and a_oos_gates.get("signal_pass"))
    a_oos_pooled = a_oos["pooled"] if a_oos else {}
    a_evidence = {
        "in_sample_signal_pass": a_in_pass,
        "oos_signal_pass": a_oos_pass,
        "a_oos_density_A": a_oos_pooled.get("density_A"),
        "a_oos_density_B": a_oos_pooled.get("density_B"),
        "a_oos_lift_A_vs_base": a_oos_pooled.get("lift_A_vs_base"),
        "a_oos_fisher_p": a_oos_pooled.get("fisher_exact_one_sided_p"),
        "a_oos_median_return_A": a_oos_pooled.get("median_return_A"),
        "a_oos_median_return_B": a_oos_pooled.get("median_return_B"),
        "interpretation": (
            "A-in-sample 信号通过" if a_in_pass else "A-in-sample 信号未通过"
        ) + "；" + (
            "A 滚动 OOS 信号通过" if a_oos_pass else "A 滚动 OOS 信号未通过"
        ) + "；跨市场结论以 US 外部门槛为准；A 股自身 OOS 不通过时不得宣称规则已在本土验证。",
    }
    dynamic_caveat = (
        "A 股自身：in-sample 信号=" + ("通过" if a_in_pass else "未通过")
        + "，2019–2022 滚动 OOS 信号=" + ("通过" if a_oos_pass else "未通过")
        + f"（OOS density_A={a_oos_pooled.get('density_A')}, density_B={a_oos_pooled.get('density_B')}, "
        + f"median_A={a_oos_pooled.get('median_return_A')}, median_B={a_oos_pooled.get('median_return_B')}）。"
        + "规则先在 A 股定；A 股自身 OOS 反向则不构成稳定规律，US 外部正向信号只能视为待复核的探索性结果。"
    )
    us_pooled = us_summary["all"]["pooled"]
    shape_caveat = (
        f"US 收益分布：median A={us_pooled['median_return_A']} vs B={us_pooled['median_return_B']}"
        + f"（bootstrap 95% CI [{us_pooled['median_diff_bootstrap_95ci']['ci_low']}, {us_pooled['median_diff_bootstrap_95ci']['ci_high']}]）；"
        + f"mean A={us_pooled['A']['mean_return']} vs B={us_pooled['B']['mean_return']}"
        + f"（95% CI [{us_pooled['mean_diff_bootstrap_95ci']['ci_low']}, {us_pooled['mean_diff_bootstrap_95ci']['ci_high']}]）；"
        + f"positive_ratio A={us_pooled['A']['positive_ratio']} vs B={us_pooled['B']['positive_ratio']}；"
        + f"halved_ratio A={us_pooled['A']['halved_ratio']} vs B={us_pooled['B']['halved_ratio']}。"
        + "A 组密度/中位数/左尾占优，但均值方向相反（B 右尾有更大赢家），不得只引用单一统计量。"
    )
    universe_caveat = (
        "US 适用域 = 有 ciks 映射 + profile 普通股名称分类 + 至少一份年度 SEC 年报（10-K/10-K/A/10-KT/20-F/40-F）"
        "且 2016-04..2023-09 有 kline 的普通股（3,845 个 symbol#cik；同一 CIK 多类别股票各计一个证券）；"
        "比 us-normalize strict common (10,513) 更窄（额外要求年度年报+kline）；ETF/权证/Units/优先股/票据/无年报工具/2016 前已退市者不在池内——不是随机全市场样本。"
    )
    return {
        "protocol": CROSS_MARKET_PROTOCOL_VERSION,
        "rule_hash": RULE_HASH,
        "freeze_hash": freeze_payload()["freeze_hash"],
        "verdict": verdict,
        "reason_codes": reasons,
        "signal_pass": signal_pass,
        "us_data_certification": {
            "engine_overall_verdict": us_overall,
            "engine_reason_codes": us_payload.get("reason_codes"),
            "cohort_verdicts": us_summary["cohort_verdicts"],
            "pooled_u_ratio": (total_u / total_elig) if total_elig else None,
            "pooled_A_B_U": {"U": total_u, "eligible": total_elig, "E": total_e},
        },
        "a_evidence": a_evidence,
        "gates": {
            "spec": dict(gate),
            "us": us_gate,
            "a_all": a_gates_all,
            "a_in_sample": a_in_gates,
            "a_oos": a_oos_gates,
        },
        "a_summary": a_summary,
        "us_summary": us_summary,
        "us_tr_sensitivity": us_tr_summary,
        "caveats": [
            dynamic_caveat,
            shape_caveat,
            universe_caveat,
            "规则为 stock-level 质量代理；行业（GICS/申万）、ROIC、估值分位维度在 US 无数据，未验证。",
            "US 基准 SPY 为 ETF 价格指数（官方 index/1d/us 缺失）；SPY_TR 用 SPY 分红自建做敏感性。"
            + (" SPY_TR 也已重算。" if us_tr_summary else ""),
            "US 仅 2016–2026 可交易普通股；2016 年前退市、无 2016+ kline 的普通股不在池内（幸存者偏差缺口）。",
            "US 终端定义：我们在 [2016-04, 2023-09] 窗口内以“ciks 映射结束 / 最后成交根早于窗口末”推导 104 个终局代码并统一 terminal=delist_settlement_missing；其可能含真实退市、被并购、代码更名或停更，未逐一区分（us-normalize 最终证券表对同一 3,845 池标 0 vendor-delisted、12 stale、3,833 在 2026 仍活跃）。持有期内终局/尾部缺价一律 UNPROVABLE、不做末行强平；故 `delist_settlement_missing=39` 是保守不可证计数，不是已核实退市数。",
            "US 财年按 end.year 映射到 12-31 日历槽，非 Dec 财年最多滞后约 11 个月；available_at 为 SEC acceptance 时刻。",
            "US 上市日由 ciks from（覆盖起点）近似，非真实 IPO 日；min_listing_years=1 仅排除 2016 后新股。",
            "A 股 staging 财务认证自 2014 年报起；2016 形成日依赖 2015/2014 年报；前一年缺失 → U，不补 0。",
            "引擎默认阈值 U≤5%/不可证≤1% 在真实全市场缺失率下大概率触发 PARTIAL；据此分数据认证 vs 假设信号两层报告。",
            "p 值为探索性、未多重检验校正；A/B 非独立同分布；bootstrap 仅重抽样股票。",
            "US 交易 T+0 当日可卖、T+1 结算（2024-05 起）；组合引擎对两市场统一用 lot 锁（买入当日不可卖，仅影响当日往返；年度调仓不发生当日往返）且现金即时记账（未建模结算占用），故 T+0/T+1 对年度结果无实质影响；这是保守近似，未改共享引擎。",
            "US 组合未建模订单路由/暗池/做空/融资/融券；假设次日开盘市价成交 + 5bps 滑点 + 5% 当日 volume 参与上限；A 股组合用引擎默认研究费率表（非官方认证），US 用研究费用表（佣金 2bps 无最低、卖出 SEC fee 0.00278%、无印花）——两市场费用假设不同且均为研究近似。",
            "财报时点认证：US available 采用 AlphaPilot financials/us 的 SEC acceptanceDateTime（naive UTC；task-24 小样核对与 EDGAR acceptance 逐秒一致），本分支未独立全量逐 accn 复验；filingDate 常晚于 acceptance（UTC 跨日），PIT 取 acceptance 更保守。A 股 staging 财务认证自 2014 年报起，2013 及以前无 certified → 2005–2014 长周期滚动 cohort 不可做，只有 2016–2022 七个年度形成日。",
            "与 us-normalize 最终口径（task-24，commit 5269fe5/61a670a）对账：本分支 US 数据由 raw opendata 独立构建，未直接消费 us-normalized；对同一 3,845 池，我们 raw 财务键为归一 financial_observation 的严格子集（ours_only=0）；归一修正的 form_effective/SEC acceptance 时区/版本对 6 个形成日仅 3 个代码改变规则组，不影响判定。对账细节见报告“与 us-normalize 最终口径对账”一节及 `normalization_reconciliation.json`。",
            "口径注意：us-normalize 的 FY 过滤若照字面只用 `is_annual_period=True` 会丢掉资产负债表时点项（`span='I'` 时 `is_annual_period=False`、`is_annual_report_form=True`）；必须显式保留 `span='I'` 的 10-K 行，否则 equity/assets/liabilities 缺失→全员 U。本适配器已按 `span` 处理。",
            "US 无 ST/涨跌停；`require_limit_data=False` 仅表示无该制度，不代表可成交性/市场冲击已建模；组合执行仅按开盘价+滑点+5% volume 参与上限近似。",
        ],
    }


__all__ = [
    "CROSS_MARKET_PROTOCOL_VERSION", "FROZEN_RULE_NAME", "FROZEN_RULE", "RULE_DESIGN_RATIONALE",
    "A_FORMATION", "US_FORMATION", "A_WALK_FORWARD", "DEFAULT_THRESHOLDS", "GATE_SPEC",
    "US_RESEARCH_FEE_SCHEDULE", "RULE_HASH", "freeze_payload", "verify_frozen_payload",
    "assert_frozen_rule", "load_or_write_freeze", "build_a_definition", "build_us_definition",
    "assert_same_frozen_rule", "fisher_exact_one_sided", "two_proportion_z_one_sided",
    "bootstrap_diff_ci", "extract_entries", "summarize_entries", "summarize_payload",
    "recompute_with_benchmark", "cross_market_verdict",
]
