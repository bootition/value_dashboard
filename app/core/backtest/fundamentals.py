"""PIT 年度基本面指标 + 区间总回报（调用 app.core.total_return）。

- 所有财务值都经 ``data.financial_at(code, report_date, cutoff, certified_only=...)`` 读取；
  P 模式强制 cutoff + certified_only；L 模式显式 ``allow_latest=True`` 并标 backtest_eligible=False。
- 指标以公司公告年报表述；平均投入资本用期初/期末均值；缺上一年不得用期末代替。
- 配股政策映射：decline→total_return.subscription="lapse"；subscribe→"exercise"。
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any

from app.core.backtest.contracts import (
    LATEST_ONLY_DERIVED_SOURCE,
    RETURN_FORMULA_VERSION,
    BacktestError,
    CorporateActionEvent,
    FinancialObservation,
    FutureDataError,
    as_date,
    as_datetime,
)
from app.core.backtest.data import BacktestData
from app.core.total_return import compute_total_return_series, event_return_factor

#: 参与 PIT 年度指标计算的规范字段（与正式库/ staging 的规范列对齐；别名见 _val）。
STOCK_FIELDS: tuple[str, ...] = (
    "revenue",
    "total_operating_revenue",
    "operating_profit",
    "total_profit",
    "income_tax",
    "net_profit",
    "parent_net_profit",
    "total_equity",
    "total_equity_parent",
    "total_assets",
    "total_liabilities",
    "short_term_loans",
    "long_term_loans",
    "bonds_payable",
    "interest_bearing_debt",
    "cf_from_operating",
    "ocf",
    "capex",
)

METRIC_NAMES: tuple[str, ...] = (    "revenue",
    "parent_net_profit",
    "net_profit",
    "operating_profit",
    "total_profit",
    "income_tax",
    "total_equity",
    "total_equity_parent",
    "total_assets",
    "total_liabilities",
    "invested_capital_end",
    "invested_capital_avg",
    "debt",
    "ocf",
    "capex",
    "fcf",
    "revenue_growth",
    "net_profit_growth",
    "roe",
    "roic_operating",
    "roic_nopat",
    "effective_tax_rate",
    "debt_ratio",
    "ocf_to_net_profit",
    "capex_to_ocf",
    "net_margin",
)

# Baostock-original-report derived supplement: only fills a missing metric,
# never overwrites an Alpha value.  Definitions validated against 30 stocks
# with complete original Alpha data (alignment-evidence.json): roe/debt exact;
# ocf/np exact when parent NP > 0; net_margin 29/30 <5% rel diff (max 5.93%).
SUPPLEMENT_METRIC_KEYS = ("roe", "ocf_to_net_profit", "debt_ratio", "net_margin")


def _val(obs: dict[str, Any], *names: str) -> float | None:
    for name in names:
        o = obs.get(name)
        if o is not None and o.value is not None and math.isfinite(o.value):
            return float(o.value)
    return None


def _revenue(obs: dict[str, Any]) -> float | None:
    return _val(obs, "revenue", "total_operating_revenue")


def _operating_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "operating_profit")


def _total_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_profit")


def _income_tax(obs: dict[str, Any]) -> float | None:
    return _val(obs, "income_tax")


def _net_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "net_profit", "parent_net_profit")


def _parent_net_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "parent_net_profit", "net_profit")


def _total_equity(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_equity")


def _parent_equity(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_equity_parent", "total_equity")


def _total_assets(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_assets")


def _total_liabilities(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_liabilities")


def _debt(obs: dict[str, Any]) -> float | None:
    """有息负债 = 短借+长借+应付债券（可显式 interest_bearing_debt 覆盖）。"""
    direct = _val(obs, "interest_bearing_debt")
    if direct is not None:
        return direct
    parts = [_val(obs, n) for n in ("short_term_loans", "long_term_loans", "bonds_payable")]
    present = [p for p in parts if p is not None]
    if not present:
        return None
    return float(sum(present))


def _ocf(obs: dict[str, Any]) -> float | None:
    return _val(obs, "cf_from_operating", "ocf")


def _capex(obs: dict[str, Any]) -> float | None:
    return _val(obs, "capex")


def invested_capital(obs: dict[str, Any]) -> float | None:
    eq = _total_equity(obs)
    debt = _debt(obs)
    if eq is None or debt is None:
        return None
    return eq + debt


def effective_tax_rate(obs: dict[str, Any]) -> tuple[float | None, str | None]:
    """有效税率 = 所得税费用/利润总额；只接受 (0, 1] 且两者为正的有效值。"""
    profit = _total_profit(obs)
    tax = _income_tax(obs)
    if profit is None or tax is None:
        return None, "tax_fields_missing"
    if profit <= 0:
        return None, "nonpositive_pretax_profit"
    rate = tax / profit
    if rate < 0 or rate > 1:
        return None, "tax_rate_out_of_range"
    return rate, None


@dataclass
class YearMetrics:
    year: int
    available: bool
    metrics: dict[str, float | None] = field(default_factory=dict)
    null_reasons: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "available": self.available,
            "metrics": dict(self.metrics),
            "null_reasons": dict(self.null_reasons),
        }


# ── 年度期末口径（annual period eligibility）────────────────────────────
#: 年末 period_end 年度指标可纳入的 observation_kind（不含 express_report/forecast/中期季报）。
ANNUAL_PERIOD_OBSERVATION_KINDS: tuple[str, ...] = ("annual_report", "quarterly_report")
#: 年度值来源类别（保持 first_disclosure/revision/kind 原义，不把后续比较数改标 original）。
ANNUAL_VALUE_SOURCE_CLASSES: tuple[str, ...] = ("original_annual", "later_comparative", "revision")
#: P 模式版本优先级：cutoff 可知的年度报表重述/更正 > 原始年报 > 后续比较/后续年度值兜底。
ANNUAL_METRIC_VALUE_POLICY = "asof_revision_then_original_annual_then_later_comparative"
_ORIGINAL_ANNUAL_REVISION_KINDS: tuple[str, ...] = ("first_observed", "original")
_REVISION_KINDS: tuple[str, ...] = ("restatement", "correction", "restated")


def annual_period_eligible(
    obs: FinancialObservation, *, allow_latest_only_derived: bool = False
) -> bool:
    """年度期末值资格：仅年末 period_end，annual_report 或年末 quarterly_report（非 express/中期/歧义/隔离）。

    - 只检查观测自身时可纳入年度指标；是否 available<=cutoff、certified 由调用方过滤。
    - ``pit_candidate_usable`` 已排除 ambiguous/quarantine/not usable/review 非候选；不放松。
    - 保留 observation_kind / first_disclosure_status / revision_kind 原值，不改写、不冒充 original。
    """
    if obs.observation_kind not in ANNUAL_PERIOD_OBSERVATION_KINDS:
        return False
    rd = as_date(obs.report_date)
    pe = as_date(obs.period_end) if obs.period_end is not None else rd
    if rd is None or pe is None:
        return False
    if (rd.month, rd.day) != (12, 31) or (pe.month, pe.day) != (12, 31):
        return False
    if allow_latest_only_derived:
        # Explicit L-only branch for the separate not_mapped derived ledger;
        # shape checks above still apply. Never reachable from PIT reads.
        return bool(
            obs.source == LATEST_ONLY_DERIVED_SOURCE
            and obs.review_status == "not_mapped"
            and obs.observation_kind == "annual_report"
        )
    return bool(obs.pit_candidate_usable)


def annual_observation_source_class(obs: FinancialObservation) -> str:
    """来源类别：original_annual / later_comparative / revision（由原始 flag 派生，不修改 flag）。"""
    kind = obs.observation_kind
    fds = str(obs.first_disclosure_status or "").strip().lower()
    rk = str(obs.revision_kind or "").strip().lower()
    if rk in _REVISION_KINDS or fds == "later_revision":
        return "revision"
    if kind == "annual_report" and fds == "original_confirmed" and rk in _ORIGINAL_ANNUAL_REVISION_KINDS:
        return "original_annual"
    return "later_comparative"


def _annual_source_meta(obs: FinancialObservation) -> dict[str, Any]:
    pe = as_date(obs.period_end) if obs.period_end is not None else as_date(obs.report_date)
    return {
        "source_class": annual_observation_source_class(obs),
        "observation_kind": obs.observation_kind,
        "first_disclosure_status": obs.first_disclosure_status,
        "revision_kind": obs.revision_kind,
        "report_date": as_date(obs.report_date).isoformat() if obs.report_date else None,
        "period_end": pe.isoformat() if pe else None,
        "is_year_end_quarterly": bool(obs.observation_kind == "quarterly_report"),
        "available_at": obs.available_at.isoformat(),
        "version_key": obs.version_key,
        "version_order": int(obs.version_order),
        "source": obs.source,
        "usable_pit_candidate": bool(obs.usable_pit_candidate),
    }


def _pick_annual_field(rows: list[FinancialObservation], *, allow_latest: bool) -> FinancialObservation:
    """同 (stock, period_end, field) 多条可用年度期末观测的选择规则。

    - L/allow_latest：按 (available_at, version_order, version_key) 取最新（保留 latest_restated 描述语义）。
    - P/as-of：
      1) 有 *年度报表* revision/restatement（observation_kind=annual_report 且 revision 类）→ 取 cutoff 可知的最新重述；
      2) 否则有原始年报（annual_report + original_confirmed + revision_kind first_observed/original）→ 取最新原始年报；
      3) 否则取 cutoff 可知的最新后续比较/年末季报值（兜底；不覆盖原始年报）。
    """
    def latest(rs: list[FinancialObservation]) -> FinancialObservation:
        return max(rs, key=lambda o: o.rank_key())
    if allow_latest:
        return latest(rows)
    annual_revisions = [
        o for o in rows
        if annual_observation_source_class(o) == "revision" and o.observation_kind == "annual_report"
    ]
    if annual_revisions:
        return latest(annual_revisions)
    originals = [o for o in rows if annual_observation_source_class(o) == "original_annual"]
    if originals:
        return latest(originals)
    return latest(rows)


def annual_period_financial_at(
    data: BacktestData,
    stock_code: str,
    report_date: dt.date,
    cutoff: dt.datetime | None,
    *,
    fields: tuple[str, ...] | list[str] | None = None,
    certified_only: bool = True,
    allow_latest: bool = False,
) -> tuple[dict[str, FinancialObservation], dict[str, dict[str, Any]]]:
    """年度期末 PIT 读取（唯一选择实现；build_stock_metrics 与面板估值共用）。

    返回 ``(field→obs, field→provenance)``。只纳入 ``annual_period_eligible`` 观测；cutoff 可知；
    ``certified`` 列在 task-39 后不再作为 P 门槛（由 ``pit_candidate_usable`` 唯一承担，与
    ``data.financial_at`` 同一语义；``certified_only`` 参数仅为旧签名兼容保留）。先按字段分组
    再用 ``_pick_annual_field``。
    """
    if cutoff is None and not allow_latest:
        raise FutureDataError("annual_period_financial_at needs cutoff; latest values require allow_latest=True")
    rd = as_date(report_date)
    wanted = set(fields) if fields is not None else None
    cutoff_dt = None if cutoff is None else as_datetime(cutoff)
    rows: list[FinancialObservation] = []
    source_rows = list(data.financial_observations(stock_code, rd))
    if allow_latest:
        # L latest-restated descriptive only: merge the separate non-PIT
        # not_mapped derived ledger (never included in PIT snapshot/reads).
        source_rows = source_rows + list(data.latest_only_derived_observations(stock_code, rd))
    for obs in source_rows:
        if wanted is not None and obs.field_name not in wanted:
            continue
        if not annual_period_eligible(
            obs,
            allow_latest_only_derived=(
                allow_latest and obs.source == LATEST_ONLY_DERIVED_SOURCE
            ),
        ):
            continue
        if cutoff_dt is not None and obs.available_at > cutoff_dt:
            continue
        rows.append(obs)
    grouped: dict[str, list[FinancialObservation]] = {}
    for obs in rows:
        grouped.setdefault(obs.field_name, []).append(obs)
    selected: dict[str, FinancialObservation] = {}
    provenance: dict[str, dict[str, Any]] = {}
    for field_name, group in grouped.items():
        pick = _pick_annual_field(group, allow_latest=allow_latest)
        selected[field_name] = pick
        provenance[field_name] = _annual_source_meta(pick)
    return selected, provenance


def compute_year_metrics(obs: dict[str, Any], prev_obs: dict[str, Any] | None) -> YearMetrics:
    """由同一年报观测与上一年报观测计算年度指标；缺失只置 None + 原因，不补 0。"""
    year = as_datetime(next(iter(obs.values())).available_at).year if obs else 0
    # year 由调用方覆盖；此处返回占位、由 build_stock_metrics 设正确年份。
    metrics: dict[str, float | None] = {name: None for name in METRIC_NAMES}
    reasons: dict[str, str] = {}
    rev = _revenue(obs)
    op = _operating_profit(obs)
    tp = _total_profit(obs)
    tax = _income_tax(obs)
    np_ = _net_profit(obs)
    pnp = _parent_net_profit(obs)
    eq = _total_equity(obs)
    peq = _parent_equity(obs)
    ta = _total_assets(obs)
    tl = _total_liabilities(obs)
    debt = _debt(obs)
    ic_end = invested_capital(obs)
    ocf = _ocf(obs)
    capex = _capex(obs)
    prev = prev_obs or {}
    prev_ic = invested_capital(prev) if prev else None
    prev_peq = _parent_equity(prev) if prev else None
    prev_rev = _revenue(prev) if prev else None
    prev_np = _net_profit(prev) if prev else None

    metrics.update(
        revenue=rev, parent_net_profit=pnp, net_profit=np_, operating_profit=op,
        total_profit=tp, income_tax=tax, total_equity=eq, total_equity_parent=peq,
        total_assets=ta, total_liabilities=tl, invested_capital_end=ic_end,
        debt=debt, ocf=ocf, capex=capex,
    )
    if ic_end is not None:
        metrics["invested_capital_avg"] = (
            (ic_end + prev_ic) / 2.0 if prev_ic is not None else None
        )
        if prev_ic is None:
            reasons["invested_capital_avg"] = "missing_prior_capital"
    # ROIC（营业利润口径；不是 NOPAT）：营业利润 / 平均投入资本
    avg_ic = metrics["invested_capital_avg"]
    if op is not None and avg_ic is not None:
        if avg_ic > 0:
            metrics["roic_operating"] = op / avg_ic
        else:
            reasons["roic_operating"] = "nonpositive_invested_capital"
    else:
        reasons["roic_operating"] = (
            "missing_operating_profit" if op is None else "missing_prior_capital"
        )
    # NOPAT ROIC：EBIT 取营业利润，乘 (1 - 有效税率)；税率无效时不冒充
    rate, rate_reason = effective_tax_rate(obs)
    metrics["effective_tax_rate"] = rate
    if rate is None:
        reasons["roic_nopat"] = rate_reason or "tax_rate_unavailable_or_invalid"
    elif op is None:
        reasons["roic_nopat"] = "missing_operating_profit"
    elif avg_ic is None:
        reasons["roic_nopat"] = "missing_prior_capital"
    elif avg_ic <= 0:
        reasons["roic_nopat"] = "nonpositive_invested_capital"
    else:
        metrics["roic_nopat"] = op * (1.0 - rate) / avg_ic
    # ROE（归母净利润/平均归母权益）
    if pnp is not None and peq is not None and prev_peq is not None:
        avg_eq = (peq + prev_peq) / 2.0
        if avg_eq > 0:
            metrics["roe"] = pnp / avg_eq
        else:
            reasons["roe"] = "nonpositive_equity"
    else:
        missing = []
        if pnp is None:
            missing.append("missing_parent_net_profit")
        if peq is None or prev_peq is None:
            missing.append("missing_prior_equity")
        reasons["roe"] = ";".join(missing) or "insufficient_equity"
    # 增长率：仅上年基数 >0 时计算
    if rev is not None and prev_rev is not None:
        if prev_rev > 0:
            metrics["revenue_growth"] = rev / prev_rev - 1.0
        else:
            reasons["revenue_growth"] = "nonpositive_prior_revenue"
    else:
        reasons["revenue_growth"] = "missing_revenue" if rev is None else "missing_prior_revenue"
    if np_ is not None and prev_np is not None:
        if prev_np > 0:
            metrics["net_profit_growth"] = np_ / prev_np - 1.0
        else:
            reasons["net_profit_growth"] = "nonpositive_prior_profit"
    else:
        reasons["net_profit_growth"] = "missing_net_profit" if np_ is None else "missing_prior_profit"
    # 比率类四问：分母 <=0 / 缺失均标原因，不截断、不置 0
    if tl is not None and ta is not None and ta > 0:
        metrics["debt_ratio"] = tl / ta
    else:
        reasons["debt_ratio"] = "invalid_assets_denominator"
    if ocf is not None and capex is not None:
        metrics["fcf"] = ocf - capex
    else:
        reasons["fcf"] = "missing_ocf_or_capex"
    if ocf is not None and np_ is not None:
        if np_ > 0:
            metrics["ocf_to_net_profit"] = ocf / np_
        else:
            reasons["ocf_to_net_profit"] = "INVALID_DENOMINATOR"
    else:
        reasons["ocf_to_net_profit"] = "missing_ocf_or_net_profit"
    if ocf is not None and capex is not None:
        if ocf > 0:
            metrics["capex_to_ocf"] = capex / ocf
        else:
            reasons["capex_to_ocf"] = "INVALID_DENOMINATOR"
    else:
        reasons["capex_to_ocf"] = "missing_ocf_or_capex"
    if np_ is not None and rev is not None:
        if rev > 0:
            metrics["net_margin"] = np_ / rev
        else:
            reasons["net_margin"] = "nonpositive_revenue"
    else:
        reasons["net_margin"] = "missing_net_profit_or_revenue"
    return YearMetrics(year=year, available=bool(obs), metrics=metrics, null_reasons=reasons)


def build_stock_metrics(
    data: BacktestData,
    stock_code: str,
    cutoff: dt.datetime | None,
    *,
    target_year: int,
    lookback_years: int = 5,
    certified_only: bool = True,
    allow_latest: bool = False,
) -> dict[str, Any]:
    """读取 [target_year-lookback .. target_year] 年报并计算逐年/最新指标（PIT）。"""
    if cutoff is None and not allow_latest:
        raise FutureDataError("build_stock_metrics needs cutoff; latest values require allow_latest=True")
    start_year = target_year - lookback_years
    years: dict[str, YearMetrics] = {}
    annual_obs: dict[int, dict[str, Any]] = {}
    annual_sources: dict[int, dict[str, dict[str, Any]]] = {}
    for y in range(start_year, target_year + 1):
        obs, prov = annual_period_financial_at(
            data,
            stock_code,
            dt.date(y, 12, 31),
            cutoff,
            fields=STOCK_FIELDS,
            certified_only=certified_only,
            allow_latest=allow_latest,
        )
        # 只有至少一个核心字段才算该年年度期末观测“存在/可用”；全空不等于 0
        core = any(
            obs.get(f) is not None
            for f in ("revenue", "total_operating_revenue", "operating_profit", "total_assets", "total_equity")
        )
        annual_obs[y] = obs if core else {}
        annual_sources[y] = prov if core else {}
    latest_only_derived_inputs: dict[str, list[str]] = {}
    for y in range(start_year, target_year + 1):
        fs = sorted(
            f for f, meta in annual_sources.get(y, {}).items()
            if meta.get("source") == LATEST_ONLY_DERIVED_SOURCE
        )
        if fs:
            latest_only_derived_inputs[str(y)] = fs
    for y in range(start_year, target_year + 1):
        obs = annual_obs.get(y) or {}
        prev = annual_obs.get(y - 1) or {}
        if not obs:
            ym = YearMetrics(year=y, available=False, metrics={n: None for n in METRIC_NAMES},
                             null_reasons={n: "missing_annual_period_observation" for n in METRIC_NAMES})
        else:
            ym = compute_year_metrics(obs, prev if prev else None)
            ym.year = y
        years[str(y)] = ym
    # Opt-in derived supplement: only target years with explicit rows in the
    # loaded staging; fills ONLY metrics still missing after Alpha selection.
    supplement_used: dict[str, list[str]] = {}
    # Contract: fill ONLY the target year.  Lookback-year metrics stay exactly
    # as Alpha computes them; supplement rows for other years are ignored here.
    for y in (target_year,):
        ym = years[str(y)]
        rows = data.annual_metric_supplement_for(stock_code, y, cutoff)
        if not rows:
            continue
        rec = rows[-1]  # all rows are <= cutoff; latest original publication
        used: list[str] = []
        for metric in SUPPLEMENT_METRIC_KEYS:
            val = rec.get(metric)
            if ym.metrics.get(metric) is not None:
                continue  # never overwrite Alpha-derived metric
            try:
                num = float(val) if val is not None else None
            except (TypeError, ValueError):
                num = None
            if num is None or not math.isfinite(num):
                continue
            ym.metrics[metric] = num
            ym.null_reasons.pop(metric, None)
            ym.available = True
            annual_sources.setdefault(y, {})[metric] = {
                "source_class": "baostock_original_derived",
                "observation_kind": "baostock_annual_derived",
                "first_disclosure_status": "original_baostock_annual",
                "revision_kind": "derived_from_original_report",
                "report_date": f"{y:04d}-12-31",
                "period_end": f"{y:04d}-12-31",
                "available_at": str(rec.get("available_at") or ""),
                "pub_date": rec.get("pub_date"),
                "version_key": f"baostock:{stock_code}:{y}:{metric}",
                "version_order": 0,
                "derivation_version": rec.get("derivation_version"),
                "source": rec.get("source") or "baostock_original_derived_v1",
                "parent_np_est": rec.get("parent_np_est"),
                "ocf_est": rec.get("ocf_est"),
                "revenue_est": rec.get("revenue_est"),
            }
            used.append(metric)
        if used:
            supplement_used[str(y)] = sorted(used)
            years[str(y)] = ym
    target = years[str(target_year)]
    available_years = [
        y for y in range(start_year, target_year + 1)
        if annual_obs.get(y) or str(y) in supplement_used
    ]
    target_sources = annual_sources.get(target_year, {})
    target_source_counts: dict[str, int] = {}
    for meta in target_sources.values():
        cls = str(meta.get("source_class") or "unknown")
        target_source_counts[cls] = target_source_counts.get(cls, 0) + 1
    return {
        "stock_code": stock_code,
        "target_year": target_year,
        "lookback_years": lookback_years,
        "available_years": available_years,
        "years": {k: v.to_dict() for k, v in years.items()},
        "metrics": dict(target.metrics),
        "null_reasons": dict(target.null_reasons),
        "target_year_available": target.available,
        "annual_obs": annual_obs,  # 内部使用（panel 的集中度/ROE 可直接取原始值）
        "annual_metric_value_policy": ANNUAL_METRIC_VALUE_POLICY,
        "annual_period_eligible": True,
        "annual_metric_value_source": {
            str(y): annual_sources.get(y, {}) for y in range(start_year, target_year + 1)
        },
        "annual_metric_value_source_classes": {
            str(y): {f: m["source_class"] for f, m in annual_sources.get(y, {}).items()}
            for y in range(start_year, target_year + 1)
        },
        "target_year_source_counts": dict(sorted(target_source_counts.items())),
        "supplement_metrics_used": supplement_used,
        "annual_metric_supplement_policy": (
            "baostock_original_derived_v1" if supplement_used else None
        ),
        "latest_only_derived_inputs": latest_only_derived_inputs,
        "latest_only_derived_policy": (
            "L latest-restated descriptive only; not_mapped derived inputs; NOT PIT; NOT backtest eligible"
            if latest_only_derived_inputs else None
        ),
    }


# ── 公司行动统一政策（total_return 同源；组合/事件研究共用）────────────
def is_ignorable_decline_rights_price(flags: Any, rights_policy: str) -> bool:
    """decline（不认购）不依赖配股价：仅 rights_price_missing 不改变收益，可忽略。"""
    # Must be exactly the known ignorable flag; empty flags with partial=True
    # (e.g. event applied on a suspended bar) must never be treated as ignorable.
    return rights_policy == "decline" and set(flags or ()) == {"rights_price_missing"}


def corporate_action_policy(
    event: CorporateActionEvent,
    *,
    rights_policy: str = "decline",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
) -> dict[str, Any]:
    """用 ``total_return.event_return_factor`` 对单事件做统一分类（不重复实现口径）。

    返回：``apply``（是否可入账）、``partial``、``unresolved``、``flags``、有效
    ``cash/bonus/transfer/rights_ratio/rights_price/exercised`` 与 ``reason``。
    - partial/unresolved → apply=False（组合跳过整条事件；不静默入 NAV）。
    - decline + 仅 rights_price_missing → 可 apply（与 interval_total_return 一致）。
    - quarantined → apply=False。
    """
    row = event.ledger_row()
    factor = event_return_factor(
        row,
        1.0,
        1.0,
        subscription="lapse" if rights_policy == "decline" else "exercise",
        share_event_policy=share_event_policy,
        conflict_policy=conflict_policy,
    )
    flags = tuple(sorted(set(factor.flags)))
    ignorable = bool(factor.partial) and is_ignorable_decline_rights_price(flags, rights_policy) and not factor.unresolved
    partial = bool(factor.partial) and not ignorable and not factor.unresolved
    unresolved = bool(factor.unresolved)
    apply = (not unresolved) and (not partial) and factor.factor is not None and str(event.status) != "quarantined"
    reason: str | None = None
    if str(event.status) == "quarantined":
        reason = "event_quarantined"
    elif unresolved:
        reason = "action_unresolved"
    elif partial:
        reason = "action_partial_or_conflicting"
    return {
        "apply": bool(apply),
        "partial": bool(partial),
        "unresolved": bool(unresolved),
        "ignorable_decline_rights_price": bool(ignorable),
        "flags": flags,
        "reason": reason,
        "status": str(event.status),
        "cash": float(factor.cash),
        "bonus": float(factor.bonus),
        "transfer": float(factor.transfer),
        "rights_ratio": float(factor.rights_ratio),
        "rights_price": float(factor.rights_price),
        "has_rights": bool(event.rights_ratio is not None and event.rights_ratio > 0),
        "event_rights_ratio": float(event.rights_ratio or 0.0),
        "exercised": bool(factor.exercised),
        "excluded_share_units": float(factor.excluded_share_units),
    }


# ── 区间总回报（open→close，含公司行动；调用 total_return）─────────────
def interval_total_return(
    data: BacktestData,
    stock_code: str,
    entry_date: dt.date,
    exit_date: dt.date,
    *,
    rights_policy: str = "decline",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
    unresolved_policy: str = "stop",
    suspension_action_policy: str = "fail_closed",
    bridge_suspended_day_events: bool = False,
) -> dict[str, Any]:
    """从 entry_date 开盘到 exit_date 收盘的区间总回报（含公司行动、退市结算）。

    约定：
    - 只在 (entry, exit] 应用公司行动：entry 日开盘买入者不享有 entry 日除权事件；
      持有到 exit 日收盘者享有 exit 日除权事件。
    - 除权日收盘价由原始价提供；收益 = (期末财富/期初开盘价) - 1。
    - 退市：若 delisting_date<=exit 或尾部缺价且有 terminal；terminal 未核实→UNPROVABLE；
      已核实→用 realized_nav。不退市但尾部缺价（非退市）→UNPROVABLE(price_tail_missing)。
    - total_return 报 partial（未分类送转/冲突等）→ UNPROVABLE(action_events_partial)，不静默采用。
    """
    if rights_policy not in ("decline", "subscribe"):
        raise BacktestError(f"unknown rights_policy: {rights_policy!r}")
    if suspension_action_policy not in ("fail_closed", "bridge_to_next_tradable_bar"):
        raise BacktestError(
            f"unknown suspension_action_policy: {suspension_action_policy!r}"
        )
    subscription = "lapse" if rights_policy == "decline" else "exercise"
    code = str(stock_code)
    sec = data.security(code)
    bars = data.price_bars(code, start=entry_date, end=exit_date)
    if not bars:
        return {
            "status": "UNPROVABLE", "reason": "missing_entry_bar",
            "stock_code": code, "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(), "gross_return": None,
            "formula_version": RETURN_FORMULA_VERSION,
        }
    entry_bar = bars[0]
    if entry_bar.trade_date != entry_date:
        return {
            "status": "UNPROVABLE", "reason": "missing_entry_bar",
            "stock_code": code, "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(), "gross_return": None,
            "formula_version": RETURN_FORMULA_VERSION,
        }
    last_bar = bars[-1]
    delisting_date = sec.delisting_date if sec is not None else None
    terminal = data.terminal(code)
    # delisted DURING the holding period only if the actual delisting date is
    # at/before exit.  A terminal record for a stock that is delisted YEARS
    # after exit (e.g. 000046 out_date 2024-02-07, exit 2018-02-23) must not
    # turn a suspension at exit into a delist settlement: that is a missing
    # exit price (price_tail_missing), eligible for the opt-in exit deferral.
    # If the delisting date is unknown but a terminal exists and the tail is
    # missing, stay conservative and treat it as delisted (fail-closed).
    delisted_during = bool(
        (delisting_date is not None and delisting_date <= exit_date)
        or (
            last_bar.trade_date < exit_date
            and terminal is not None
            and delisting_date is None
        )
    )
    tail_missing = last_bar.trade_date < exit_date
    if tail_missing and not delisted_during:
        return {
            "status": "UNPROVABLE", "reason": "price_tail_missing",
            "stock_code": code, "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(), "last_bar_date": last_bar.trade_date.isoformat(),
            "gross_return": None, "delisted_during_hold": False,
            "formula_version": RETURN_FORMULA_VERSION,
        }
    # 事件：严格在 (entry, exit] 内
    events = [
        ev for ev in data.corporate_actions(code)
        if entry_date < ev.event_date <= exit_date
    ]
    # 公告日晚于除权日：事件在除权时不可知 → 不得使用（判 UNPROVABLE，不静默按 ex-date 入账）
    late_ann = [
        ev for ev in events
        if ev.announcement_date is not None and ev.announcement_date > ev.event_date
    ]
    if late_ann:
        return {
            "status": "UNPROVABLE",
            "reason": "announcement_after_event",
            "stock_code": code,
            "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(),
            "gross_return": None,
            "delisted_during_hold": delisted_during,
            "late_announcement_events": [
                {"event_date": ev.event_date.isoformat(), "announcement_date": ev.announcement_date.isoformat()}
                for ev in late_ann
            ],
            "formula_version": RETURN_FORMULA_VERSION,
        }
    # Optional opt-in bridge: a COMPLETE event whose ex-date has no price bar
    # (typically suspended over the ex-date) is applied on the next TRADABLE
    # bar, using the prior bar close and that resumption close with the same
    # event factor.  This is fail-closed: no next tradable bar in the window,
    # multiple events mapping to one bar, or an existing event on the target
    # bar all leave the original events unresolved; announcements/late checks
    # use the original ex-date.
    bridge_enabled = suspension_action_policy == "bridge_to_next_tradable_bar"
    bridged_events: list[dict[str, Any]] = []
    bridge_targets: dict[int, dt.date] = {}
    bridged_orig_dates: set[dt.date] = set()
    if bridge_enabled:
        bar_dates = {b.trade_date for b in bars}
        bar_by_date = {b.trade_date: b for b in bars}
        original_event_dates = {ev.event_date for ev in events}
        # Contract: ONLY fully verified ("complete") cash/bonus/transfer events
        # (no rights issue) may be bridged.  Provisional/quarantined/unresolved
        # events and rights events stay fail-closed at their original ex-date
        # even if a later tradable bar exists.  (All 150 bridges in the current
        # real run were confirmed halt dates and had rights_ratio=None.)
        pending = [
            ev for ev in events
            if (
                ev.event_date not in bar_dates
                or (
                    bridge_suspended_day_events
                    and ev.event_date in bar_by_date
                    and not bar_by_date[ev.event_date].tradable
                )
            )
            and str(ev.status or "").strip().lower() == "complete"
            and (ev.rights_ratio is None or float(ev.rights_ratio) == 0.0)
        ]
        target_map: dict[dt.date, list[Any]] = {}
        for ev in pending:
            target = next(
                (b.trade_date for b in bars if b.trade_date > ev.event_date and b.tradable),
                None,
            )
            if target is None:
                continue
            target_map.setdefault(target, []).append(ev)
        for target, group in target_map.items():
            if len(group) != 1 or target in original_event_dates:
                continue
            ev = group[0]
            bridged_orig_dates.add(ev.event_date)
            bridge_targets[id(ev)] = target
            bridged_events.append({
                "original_event_date": ev.event_date.isoformat(),
                "applied_on_bar_date": target.isoformat(),
                "cash_per_share": ev.cash_per_share,
                "bonus_per_share": ev.bonus_per_share,
                "transfer_per_share": ev.transfer_per_share,
                "share_event_class": ev.share_event_class,
                "status": ev.status,
                "bridged_from": (
                    "suspended_bar"
                    if ev.event_date in bar_by_date and not bar_by_date[ev.event_date].tradable
                    else "missing_bar"
                ),
                "reason": "complete_event_ex_date_without_price_bar_bridged_to_next_tradable_bar",
            })
    ledger: list[dict[str, Any]] = []
    for ev in events:
        row = ev.ledger_row()
        if id(ev) in bridge_targets:
            row["event_date"] = bridge_targets[id(ev)]
        ledger.append(row)
    raw_prices = [b.raw_return_row() for b in bars]
    total_res = compute_total_return_series(
        raw_prices,
        ledger,
        stock_code=code,
        subscription=subscription,
        share_event_policy=share_event_policy,
        conflict_policy=conflict_policy,
        unresolved_policy=unresolved_policy,
        terminal=terminal.terminal_row() if (delisted_during and terminal is not None) else None,
    )
    close_entry = entry_bar.close
    open_entry = entry_bar.open
    base = close_entry / open_entry
    common = {
        "stock_code": code,
        "entry_date": entry_date.isoformat(),
        "exit_date": exit_date.isoformat(),
        "entry_price": open_entry,
        "last_close": close_entry,
        "bars": len(bars),
        "events_in_window": len(events),
        "events_applied": int(total_res.frame["event_applied"].sum()) if len(total_res.frame) else 0,
        "completion_status": total_res.completion_status,
        "partial": bool(total_res.partial),
        "flags": list(total_res.flags),
        "rights_policy": rights_policy,
        "suspension_action_policy": suspension_action_policy,
        "bridge_suspended_day_events": bool(bridge_suspended_day_events),
        "corporate_action_bridges": bridged_events,
        "formula_version": RETURN_FORMULA_VERSION,
    }
    if total_res.unresolved_events or total_res.skipped_events:
        return {
            **common,
            "status": "UNPROVABLE",
            "reason": "action_events_unresolved_or_skipped",
            "gross_return": None,
            "delisted_during_hold": delisted_during,
            "unresolved_events": total_res.unresolved_events,
            "skipped_events": total_res.skipped_events,
        }
    partial_ok = False
    if total_res.partial:
        # decline 政策下不认购、不依赖配股价：仅 rights_price_missing 不改变收益，
        # 可按 lapse 因子正常计算（其余 partial 原因仍 fail-closed）。
        ignorable_decline_flag = is_ignorable_decline_rights_price(total_res.flags, rights_policy) and not total_res.unresolved_events
        if not ignorable_decline_flag:
            return {
                **common,
                "status": "UNPROVABLE",
                "reason": "action_events_partial",
                "gross_return": None,
                "delisted_during_hold": delisted_during,
                "excluded_events": total_res.excluded_events,
                "provisional_events": total_res.provisional_events,
            }
        partial_ok = True
    if delisted_during:
        if total_res.settled and total_res.total_return is not None and total_res.realized_nav is not None:
            gross = total_res.realized_nav * base - 1.0
            return {
                **common,
                "status": "PROVABLE",
                "gross_return": gross,
                "delisted_during_hold": True,
                "settled": True,
                "exit_price": last_bar.close,
                "terminal": total_res.terminal,
                "mark_return": (total_res.mark_nav * base - 1.0) if total_res.mark_nav is not None else None,
                "realized_nav_from_open": total_res.realized_nav * base,
                "action_coverage": "complete",
            }
        return {
            **common,
            "status": "UNPROVABLE",
            "reason": "delist_settlement_missing",
            "gross_return": None,
            "delisted_during_hold": True,
            "settled": False,
            "mark_return": (total_res.mark_nav * base - 1.0) if total_res.mark_nav is not None else None,
            "terminal": total_res.terminal,
            "action_coverage": "unsettled",
        }
    # 未退市：期末按 exit 日原始收盘价盯市；mark_nav 相对 entry 日收盘，换算到开盘
    if total_res.mark_nav is None or (total_res.completion_status != "complete" and not partial_ok):
        return {
            **common,
            "status": "UNPROVABLE",
            "reason": "total_return_incomplete",
            "gross_return": None,
            "delisted_during_hold": False,
        }
    gross = total_res.mark_nav * base - 1.0
    return {
        **common,
        "status": "PROVABLE",
        "gross_return": gross,
        "delisted_during_hold": False,
        "settled": False,
        "exit_price": last_bar.close,
        "mark_return": gross,
        "action_coverage": "complete" if not partial_ok else "partial_decline_rights_price_not_required",
        "policy_notes": (["rights_price_missing_ignored_under_decline"] if partial_ok else []),
    }
