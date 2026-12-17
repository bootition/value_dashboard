"""回测规则合同：只允许 PIT 可回放的行业面板/股票字段，拒绝当前快照类字段。

规则 JSON::

    {
      "name": "quality_industry",
      "match": "all",                       # all=AND / any=OR
      "conditions": [
        {"field": "industry.roic_nopat_median_5y", "op": ">=", "value": 0.10},
        {"field": "stock.roic_nopat", "op": ">=", "value": 0.12}
      ],
      "eligible": {"include_st": false, "include_suspended": false, "min_listing_years": 1}
    }

未来函数防线：任何带 ``current / latest_restated / snapshot / csrc_l1 / sw_level1 / is_st``
等当前态字样的字段在 ``validate_rule`` 阶段直接拒绝；不在白名单的字段同样拒绝。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from app.core.backtest.contracts import RuleError, stable_hash
from app.core.backtest.fundamentals import METRIC_NAMES

OPS = (">=", ">", "<=", "<", "==", "!=")

#: 行业面板条件可引用字段（与 industry_panel 输出的 metrics key 一致）。
INDUSTRY_CONDITION_FIELDS: tuple[str, ...] = (
    "roic_nopat_median",
    "roic_nopat_median_5y",
    "roic_operating_median_5y",
    "roic_hurdle_share",
    "profit_growth_volatility",
    "profit_loss_year_count",
    "cr3",
    "cr5",
    "hhi",
    "leader_top3_stability",
    "capex_to_ocf",
    "fcf_to_net_profit",
    "pe_median",
    "pb_median",
    "pe_percentile",
    "pb_percentile",
)
STOCK_CONDITION_FIELDS: tuple[str, ...] = tuple(METRIC_NAMES)

#: 明确禁止的当前态/快照字段词根（即便未来有人把它加入白名单也必须先过这关）。
FORBIDDEN_CURRENT_TOKENS: tuple[str, ...] = (
    "current",
    "latest_restated",
    "snapshot",
    "indicator_snapshot",
    "csrc_l1",
    "csrc_l2",
    "sw_level1",
    "sw_level2",
    "is_st",
    "is_suspended",
    "is_listed",
    "today",
)


def _as_float(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise RuleError(f"{label} must be numeric: {value!r}") from exc
    if not math.isfinite(out):
        raise RuleError(f"{label} must be finite: {value!r}")
    return out


def _validate_condition(cond: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(cond, Mapping):
        raise RuleError("condition must be an object")
    field = str(cond.get("field", "")).strip()
    if not field:
        raise RuleError("condition.field is required")
    low = field.lower()
    for token in FORBIDDEN_CURRENT_TOKENS:
        if token in low:
            raise RuleError(
                f"field {field!r} is a current/snapshot field and cannot be replayed as-of; "
                "use PIT panel or PIT stock metrics instead"
            )
    if field.startswith("industry."):
        metric = field.split(".", 1)[1]
        if metric not in INDUSTRY_CONDITION_FIELDS:
            raise RuleError(f"unknown industry condition field: {field!r}")
        scope = "industry"
        metric_name = metric
    elif field.startswith("stock."):
        metric = field.split(".", 1)[1]
        if metric not in STOCK_CONDITION_FIELDS:
            raise RuleError(f"unknown stock condition field: {field!r}")
        scope = "stock"
        metric_name = metric
    else:
        raise RuleError(
            f"condition field must be 'industry.<metric>' or 'stock.<metric>': {field!r}"
        )
    op = str(cond.get("op", "")).strip()
    if op not in OPS:
        raise RuleError(f"unsupported operator {op!r}; allowed {OPS}")
    value = _as_float(cond.get("value"), f"{field} threshold")
    return {"scope": scope, "metric": metric_name, "field": field, "op": op, "value": value}


def normalize_rule(rule: Mapping[str, Any] | None, *, allow_empty: bool = False) -> dict[str, Any]:
    if rule is None:
        rule = {}
    if not isinstance(rule, Mapping):
        raise RuleError("rule must be an object")
    match = str(rule.get("match", "all")).strip().lower()
    if match not in ("all", "any"):
        raise RuleError(f"rule.match must be 'all' or 'any', got {match!r}")
    raw_conditions = rule.get("conditions") or []
    if not isinstance(raw_conditions, (list, tuple)):
        raise RuleError("rule.conditions must be a list")
    conditions = [_validate_condition(c) for c in raw_conditions]
    if not conditions and not allow_empty:
        raise RuleError("rule.conditions must not be empty (use an explicit eligibility-only rule)")
    eligible_in = rule.get("eligible") or {}
    if not isinstance(eligible_in, Mapping):
        raise RuleError("rule.eligible must be an object")
    eligible = {
        "include_st": bool(eligible_in.get("include_st", False)),
        "include_suspended": bool(eligible_in.get("include_suspended", False)),
        "min_listing_years": int(eligible_in.get("min_listing_years", 1)),
    }
    if eligible["min_listing_years"] < 0:
        raise RuleError("eligible.min_listing_years must be >= 0")
    return {
        "name": str(rule.get("name", "unnamed")),
        "match": match,
        "conditions": conditions,
        "eligible": eligible,
    }


def rule_hash(rule: Mapping[str, Any]) -> str:
    return stable_hash(normalize_rule(rule))


def evaluate_conditions(
    conditions: list[dict[str, Any]],
    match: str,
    industry_metrics: Mapping[str, Any] | None,
    stock_metrics: Mapping[str, Any] | None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """三值求值：返回 (A|B|U, 明细, U 原因)。

    - 任一参与条件值缺失/None/非有限 → 该条件 unevaluable。
    - AND：任一 false ⇒ B（逻辑上必然假）；否则任一 unevaluable ⇒ U；否则 A。
    - OR：任一 true ⇒ A；否则任一 unevaluable ⇒ U；否则 B。
    缺失不会被默认为 False，也不会被静默排除：它进入 U 并带原因。
    """
    results: list[dict[str, Any]] = []
    unevaluable: list[str] = []
    any_true = False
    any_false = False
    for cond in conditions:
        scope = cond["scope"]
        metric = cond["metric"]
        source = industry_metrics if scope == "industry" else stock_metrics
        raw = source.get(metric) if source is not None else None
        if raw is None or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            results.append({
                "field": cond["field"], "op": cond["op"], "threshold": cond["value"],
                "actual": None, "result": "unevaluable", "reason": f"missing_or_unavailable:{scope}.{metric}",
            })
            unevaluable.append(f"{cond['field']}:missing_or_unavailable")
            continue
        actual = float(raw)
        left, right = actual, cond["value"]
        op = cond["op"]
        ok = {
            ">=": left >= right, ">": left > right, "<=": left <= right,
            "<": left < right, "==": math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12),
            "!=": not math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12),
        }[op]
        results.append({
            "field": cond["field"], "op": op, "threshold": right,
            "actual": actual, "result": "true" if ok else "false",
        })
        any_true = any_true or ok
        any_false = any_false or (not ok)
    if match == "all":
        if any_false:
            return "B", results, []
        if unevaluable:
            return "U", results, unevaluable
        return "A", results, []
    if match == "any":
        if any_true:
            return "A", results, []
        if unevaluable:
            return "U", results, unevaluable
        return "B", results, []
    raise RuleError(f"unsupported match: {match!r}")
