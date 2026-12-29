"""A/B/U/E 事件研究：形成日分组 → 未来周期总回报 → 密度/Lift/中位数/正收益/腰斩/退市；
多形成日滚动、独立 OOS 角色、逐条件消融。

关键口径（可复跑、防未来函数）：
- 形成日 T：信息截止 = T 当日 15:00 收盘（可显式传 cutoff）。只用 available_at<=cutoff 且
  certified 的 PIT 财务/行业与 as-of 状态；当前快照/latest_restated 字段在规则层拒绝。
- T+1（下一交易日）开盘为买入时点；entry_defer_days 默认 0（严格下一交易日；若停牌/涨停
  封板/缺涨跌停数据→UNPROVABLE，不偷偷延期）。可配置 1..5 的延期并如实记录 delay。
- 退出：entry 起第 holding_days 个交易日收盘（holding_days>=1）。不足未来数据 → 该 cohort
  horizon_incomplete，FAIL，不截断充数。
- 收益：app.core.total_return（open→close，含公司行动；配股默认 decline=lapse；退市未核实→
  UNPROVABLE；partial 事件→UNPROVABLE）。U 组不进入 A/B 统计；E 组是资格排除。
- 好结果标尺在运行前冻结：默认 beat_benchmark（持有期总回报 > 同期基准收益）；可选 positive /
  annualized_above。好结果只用于事后检验，不参与分组。
"""

from __future__ import annotations

import datetime as dt
import math
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from app.core.backtest.contracts import (
    EVENT_STUDY_FORMULA_VERSION,
    GOOD_OUTCOME_KINDS,
    BacktestError,
    FutureDataError,
    PolicyViolation,
    as_date,
    mean,
    median,
)
from app.core.backtest.data import BacktestData
from app.core.backtest.fundamentals import (
    ANNUAL_METRIC_VALUE_POLICY,
    build_stock_metrics,
    interval_total_return,
)
from app.core.backtest.industry_panel import compute_industry_panel
from app.core.backtest.preregistration import verify_rule_selection_evidence
from app.core.backtest.rules import evaluate_conditions, normalize_rule, rule_hash


# ── 小工具 ────────────────────────────────────────────────────────────
def _subtract_years(day: dt.date, years: int) -> dt.date:
    try:
        return dt.date(day.year - years, day.month, day.day)
    except ValueError:
        return dt.date(day.year - years, day.month, 28)


def _closed_cutoff(day: dt.date, cutoff: dt.datetime | str | None) -> dt.datetime:
    if cutoff is None:
        return dt.datetime.combine(day, dt.time(15, 0))
    return cutoff if isinstance(cutoff, dt.datetime) else dt.datetime.fromisoformat(str(cutoff))


def buy_block_reason(bar: Any, *, require_limit_data: bool = True) -> str | None:
    """T+1 开盘可买性：停牌、涨停封板、缺涨跌停数据 → 不可买。"""
    if bar is None:
        return "missing_bar"
    if not bar.tradable:
        return "suspended"
    if require_limit_data and bar.up_limit is None:
        return "limit_data_missing"
    if bar.up_limit is not None and bar.low >= bar.up_limit - 1e-9:
        return "limit_up_sealed"
    return None


def sell_block_reason(bar: Any, *, require_limit_data: bool = True) -> str | None:
    """可卖性：停牌、跌停封板、缺涨跌停数据 → 不可卖。"""
    if bar is None:
        return "missing_bar"
    if not bar.tradable:
        return "suspended"
    if require_limit_data and bar.down_limit is None:
        return "limit_data_missing"
    if bar.down_limit is not None and bar.high <= bar.down_limit + 1e-9:
        return "limit_down_sealed"
    return None


def find_deferred_exit(
    data: BacktestData,
    stock_code: str,
    exit_day: dt.date,
    calendar: Any,
    *, max_defer_days: int = 250, max_exit_date: dt.date | None = None,
) -> tuple[dt.date | None, int]:
    """Opt-in exit deferral: first TRADABLE bar strictly after exit_day within bound.

    Only called when the fixed exit already returned price_tail_missing; a
    candidate must be <= max_exit_date (the walk-forward role boundary) so the
    cohort's role cannot change.  No candidate -> (None, 0): fail-closed.
    """
    try:
        idx = calendar.index(exit_day)
    except BacktestError:
        return None, 0
    for offset in range(1, max(0, int(max_defer_days)) + 1):
        j = idx + offset
        if j >= len(calendar.dates):
            break
        cand = calendar.dates[j]
        if max_exit_date is not None and cand > max_exit_date:
            break
        bar = data.price_bar(stock_code, cand)
        if bar is not None and bar.tradable:
            return cand, offset
    return None, 0


def find_suspended_through_delisting_settlement(
    data: BacktestData,
    stock_code: str,
    exit_day: dt.date,
    calendar: Any,
    *,
    max_exit_date: dt.date | None = None,
) -> dt.date | None:
    """Narrow opt-in candidate for a suspension that runs through delisting.

    Only when: the fixed exit already has no tradable price tail; the security's
    delisting_date is strictly after exit (future delisting); no TRADABLE bar
    exists from after exit through the delisting date; the terminal is a
    SETTLED swap_merger with positive ratio/successor_price and no cash
    component (cash option for dissenters is not added); and the delisting date
    is within the frozen WF role boundary.  Returns the delisting date as the
    extension/terminal settlement date, else None (fail-closed: no-cash/missing
    terminal, cash_offer, a tradable bar after exit, out_date<=exit, or role
    boundary exceeded are all rejected).
    """
    sec = data.security(stock_code)
    term = data.terminal(stock_code)
    if sec is None or term is None:
        return None
    out_date = sec.delisting_date
    if out_date is None or out_date <= exit_day:
        return None
    if max_exit_date is not None and out_date > max_exit_date:
        return None
    if str(term.settlement_status or "").strip().lower() != "settled":
        return None
    if str(term.settlement_type or "").strip().lower() != "swap_merger":
        return None
    ratio = term.swap_ratio
    succ = term.successor_price
    cash = term.cash_per_old_share
    if ratio is None or float(ratio) <= 0 or succ is None or float(succ) <= 0:
        return None
    if cash is not None and float(cash) != 0.0:
        return None
    # Suspended through delisting: no TRADABLE bar strictly after exit through out_date.
    for day in calendar.dates:
        if day <= exit_day:
            continue
        if day > out_date:
            break
        bar = data.price_bar(stock_code, day)
        if bar is not None and bar.tradable:
            return None
    return out_date


def find_entry(
    data: BacktestData,
    stock_code: str,
    formation_date: dt.date,
    calendar: Any,
    *,
    max_defer_days: int = 0,
    require_limit_data: bool = True,
    suspension_defer_days: int = 0,
) -> tuple[dt.date | None, int | None, str | None]:
    """从 T 的下一交易日起找第一个可买的开盘日；返回 (entry_date, delay, block_reason)。

    ``max_defer_days`` 控制涨停/涨跌停数据缺失的延期；``suspension_defer_days``
    (opt-in, default 0) 额外允许越过 T+1 的停牌/缺bar等待下一可买日。默认
    (0) 保持历史语义：offset 0 缺bar仍会看 offset 1..max_defer_days，但
    offset>0 缺bar即停。
    """
    try:
        first = calendar.strictly_after(formation_date)
    except BacktestError:
        return None, None, "no_trading_day_after_formation"
    idx = calendar.index(first)
    last_reason: str | None = None
    max_scan = max(int(max_defer_days), int(suspension_defer_days))
    for offset in range(max(0, max_scan) + 1):
        if idx + offset >= len(calendar.dates):
            break
        day = calendar.dates[idx + offset]
        bar = data.price_bar(stock_code, day)
        reason = buy_block_reason(bar, require_limit_data=require_limit_data)
        if reason is None:
            return day, offset, None
        last_reason = reason
        if reason in ("missing_bar", "suspended"):
            if suspension_defer_days <= 0:
                # legacy default: T+1 missing may still look at later bars
                # (until a later missing bar); do not change old behaviour.
                if bar is None and offset > 0:
                    break
            elif offset >= int(suspension_defer_days):
                break
        else:
            if offset >= int(max_defer_days):
                break
    return None, None, last_reason or "entry_not_found"


def benchmark_window(
    data: BacktestData, benchmark_id: str, entry_date: dt.date, exit_date: dt.date
) -> dict[str, Any]:
    """基准同期收益：entry 开盘→exit 收盘；价格指数必须显式标 price_index。"""
    pts = data.benchmark_points(benchmark_id, start=entry_date, end=exit_date)
    by_day = {p.trade_date: p for p in pts}
    first = by_day.get(entry_date)
    last = by_day.get(exit_date)
    if first is None or last is None:
        return {
            "benchmark_id": benchmark_id,
            "status": "MISSING",
            "return": None,
            "reason": "benchmark_date_missing",
            "is_total_return": None,
            "basis": None,
        }
    open_px = first.open if first.open is not None else first.close
    ret = last.close / open_px - 1.0
    return {
        "benchmark_id": benchmark_id,
        "status": "OK",
        "return": ret,
        "is_total_return": bool(last.is_total_return),
        "basis": "total_return_index" if last.is_total_return else "price_index",
        "warning": None if last.is_total_return else "PRICE_INDEX_ONLY",
        "missing_days": 0,
        "entry_open": open_px,
        "exit_close": last.close,
    }


def _normalize_good_outcome(spec: Mapping[str, Any] | None) -> dict[str, Any]:
    spec = dict(spec or {"kind": "beat_benchmark"})
    kind = str(spec.get("kind", "beat_benchmark")).strip()
    if kind not in GOOD_OUTCOME_KINDS:
        raise BacktestError(f"unknown good_outcome kind: {kind!r}; allowed {GOOD_OUTCOME_KINDS}")
    threshold = spec.get("threshold")
    if kind == "annualized_above":
        if threshold is None:
            raise BacktestError("good_outcome annualized_above requires threshold")
        threshold = float(threshold)
    elif threshold is not None:
        threshold = float(threshold)
    return {"kind": kind, "threshold": threshold, "frozen_before_run": True}


def _is_good(
    gross: float | None, benchmark_return: float | None, holding_days: int, spec: Mapping[str, Any]
) -> bool | None:
    if gross is None:
        return None
    kind = spec["kind"]
    if kind == "positive":
        return gross > 0.0
    if kind == "beat_benchmark":
        if benchmark_return is None:
            return None
        return gross > benchmark_return
    if kind == "annualized_above":
        ann = -1.0 if 1.0 + gross <= 0.0 else (1.0 + gross) ** (252.0 / max(1, holding_days)) - 1.0
        return ann > float(spec["threshold"])
    raise BacktestError(f"unknown good_outcome kind: {kind!r}")


TRANSACTION_COSTS_MODEL_VERSION = "event_study_transaction_costs_v1"
UNCERTIFIED_INDUSTRY_SCOPE_MODE = "asof_uncertified_research"
UNCERTIFIED_INDUSTRY_WARNING = "UNCERTIFIED_INDUSTRY_MEMBERSHIP_RESEARCH_ONLY"
UNCERTIFIED_INDUSTRY_REASON = "uncertified_industry_panel_research_only"


def _as_rate(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise BacktestError(f"{label} must be numeric: {value!r}") from exc
    if not math.isfinite(out) or out < 0.0:
        raise BacktestError(f"{label} must be finite and >= 0: {value!r}")
    return out


def normalize_transaction_costs(spec: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Normalize the opt-in event-study transaction-cost model.

    None / an empty mapping means costs are OFF (legacy payload unchanged).
    An explicit mapping must carry commission_rate, transfer_fee_rate and
    slippage_bps plus either stamp_duty_sell (flat) or
    stamp_duty_sell_schedule ([{effective_from, rate}, ...]).  Per-trade
    minimum commission is deliberately not modelled (see min_commission_note).
    """
    if spec is None:
        return None
    if not isinstance(spec, Mapping):
        raise BacktestError("transaction_costs must be an object or null")
    if not spec:
        return None
    for key in ("commission_rate", "transfer_fee_rate", "slippage_bps"):
        if key not in spec:
            raise BacktestError(
                f"transaction_costs.{key} is required (explicit opt-in cost model)"
            )
    commission = _as_rate(spec["commission_rate"], "transaction_costs.commission_rate")
    transfer = _as_rate(spec["transfer_fee_rate"], "transaction_costs.transfer_fee_rate")
    slippage_bps = _as_rate(spec["slippage_bps"], "transaction_costs.slippage_bps")
    if commission >= 1.0 or transfer >= 1.0 or slippage_bps >= 10000.0:
        raise BacktestError("transaction_costs rates must be < 1 (slippage < 10000 bps)")
    schedule_raw = spec.get("stamp_duty_sell_schedule")
    if isinstance(schedule_raw, (list, tuple)) and len(schedule_raw) == 0:
        schedule_raw = None
    flat_raw = spec.get("stamp_duty_sell")
    if schedule_raw is not None and flat_raw is not None:
        raise BacktestError(
            "transaction_costs: give either stamp_duty_sell or "
            "stamp_duty_sell_schedule, not both"
        )
    schedule: list[dict[str, Any]] = []
    flat: float | None = None
    if schedule_raw is not None:
        if not isinstance(schedule_raw, (list, tuple)):
            raise BacktestError("transaction_costs.stamp_duty_sell_schedule must be a list")
        seen_days: set[dt.date] = set()
        for idx, entry in enumerate(schedule_raw):
            if not isinstance(entry, Mapping):
                raise BacktestError(f"stamp_duty_sell_schedule[{idx}] must be an object")
            eff = as_date(entry.get("effective_from"))
            if eff is None:
                raise BacktestError(
                    f"stamp_duty_sell_schedule[{idx}].effective_from is required"
                )
            if eff in seen_days:
                raise BacktestError(
                    f"stamp_duty_sell_schedule has duplicate effective_from {eff}"
                )
            seen_days.add(eff)
            rate = _as_rate(entry.get("rate"), f"stamp_duty_sell_schedule[{idx}].rate")
            if rate >= 1.0:
                raise BacktestError(f"stamp_duty_sell_schedule[{idx}].rate must be < 1")
            schedule.append({"effective_from": eff.isoformat(), "rate": rate})
        schedule.sort(key=lambda r: r["effective_from"])
    elif flat_raw is not None:
        flat = _as_rate(flat_raw, "transaction_costs.stamp_duty_sell")
        if flat >= 1.0:
            raise BacktestError("transaction_costs.stamp_duty_sell must be < 1")
    else:
        raise BacktestError(
            "transaction_costs requires stamp_duty_sell or stamp_duty_sell_schedule"
        )
    slippage_rate = slippage_bps / 10000.0
    buy_rate = commission + transfer + slippage_rate
    return {
        "enabled": True,
        "model_version": TRANSACTION_COSTS_MODEL_VERSION,
        "commission_rate": commission,
        "transfer_fee_rate": transfer,
        "slippage_bps": slippage_bps,
        "slippage_rate": slippage_rate,
        "stamp_duty_sell": flat,
        "stamp_duty_sell_schedule": schedule,
        "buy_rate": buy_rate,
        "min_commission_modeled": False,
        "min_commission_note": "not modelled; per-trade minimum commission (e.g. CNY 5) ignored",
        "benchmark_cost_adjustment": "none; benchmark stays gross total return (conservative comparison)",
        "good_outcome_basis": "net_return",
        "gross_fields_unchanged": True,
        "formula": "net_return=(1+gross_return)*(1-buy_rate)*(1-sell_rate)-1",
    }


def _stamp_duty_sell_rate(costs: Mapping[str, Any], sell_day: dt.date) -> float:
    """Sell-side stamp duty effective on sell_day (schedule or flat; fail-closed)."""
    schedule = costs.get("stamp_duty_sell_schedule") or []
    if schedule:
        applicable = [
            r for r in schedule
            if dt.date.fromisoformat(str(r["effective_from"])) <= sell_day
        ]
        if not applicable:
            raise BacktestError(
                f"transaction_costs stamp_duty_sell_schedule has no entry effective on {sell_day}; "
                "refusing to default stamp duty to 0"
            )
        return float(applicable[-1]["rate"])
    flat = costs.get("stamp_duty_sell")
    if flat is None:
        raise BacktestError("transaction_costs stamp duty rate missing")
    return float(flat)


def transaction_cost_rates(costs: Mapping[str, Any], sell_day: dt.date) -> dict[str, float]:
    """Buy (entry open) / sell (exit close) cost rates for one A/B entry."""
    buy_rate = float(costs["buy_rate"])
    stamp = _stamp_duty_sell_rate(costs, sell_day)
    sell_rate = buy_rate + stamp
    return {
        "buy_rate": buy_rate,
        "sell_rate": sell_rate,
        "commission_rate": float(costs["commission_rate"]),
        "transfer_fee_rate": float(costs["transfer_fee_rate"]),
        "slippage_rate": float(costs["slippage_rate"]),
        "slippage_bps": float(costs["slippage_bps"]),
        "stamp_duty_sell_rate": stamp,
        "buy_stamp_duty_rate": 0.0,
    }


def net_return_after_costs(gross_return: float, rates: Mapping[str, float]) -> float:
    return float(
        (1.0 + float(gross_return)) * (1.0 - float(rates["buy_rate"]))
        * (1.0 - float(rates["sell_rate"])) - 1.0
    )


def _transaction_costs_label(costs: Mapping[str, Any]) -> str:
    schedule = costs.get("stamp_duty_sell_schedule") or []
    stamp_txt = (
        ",".join(f"{r['effective_from']}:{r['rate']}" for r in schedule)
        if schedule else f"flat:{costs.get('stamp_duty_sell')}"
    )
    return (
        f"commission={costs['commission_rate']};transfer={costs['transfer_fee_rate']};"
        f"slippage_bps={costs['slippage_bps']};stamp_duty_sell={stamp_txt}"
    )


def _counts(counter: Counter[str]) -> dict[str, int]:
    return {k: int(v) for k, v in sorted(counter.items())}


# ── 形成日分组（A/B/U/E）────────────────────────────────────────────
def classify_universe(
    data: BacktestData,
    formation_date: dt.date | str,
    *,
    rule: Mapping[str, Any],
    taxonomy: str = "capco_association",
    level: str = "L1",
    cutoff: dt.datetime | str | None = None,
    lookback_years: int = 5,
    hurdle: float = 0.10,
    hurdle_basis: str = "after_tax",
    panel: dict[str, Any] | None = None,
    allow_uncertified_industry_scope: bool = False,
) -> dict[str, Any]:
    """在形成日按 PIT 数据把上市股票全集分为 A/B/U/E（并披露未上市/已退市等池外项）。

    ``allow_uncertified_industry_scope`` is an explicit research-only opt-in:
    when True and the rule references ``industry.*``, classification uses the
    mode "A" as-of uncertified panel and ``industry_as_of(certified_only=False)``.
    Default (False) keeps the strict PIT fail-closed P-panel path unchanged.
    """
    T = as_date(formation_date)
    if T is None:
        raise BacktestError("formation_date required")
    if not isinstance(allow_uncertified_industry_scope, bool):
        raise BacktestError("allow_uncertified_industry_scope must be boolean")
    calendar = data.calendar()
    if not calendar.has(T):
        raise BacktestError(f"formation_date {T} is not a trading day in the data calendar")
    eff_cutoff = _closed_cutoff(T, cutoff)
    norm = normalize_rule(rule)
    has_industry_conditions = any(c["scope"] == "industry" for c in norm["conditions"])
    relaxed_industry_scope = bool(
        allow_uncertified_industry_scope and has_industry_conditions
    )
    supp_present = bool(data.annual_metric_supplement_manifest().get("present"))
    annual_policy = ANNUAL_METRIC_VALUE_POLICY + (
        "; +baostock_original_derived_fill_missing_target_year_only" if supp_present else ""
    )
    if panel is None:
        panel = compute_industry_panel(
            data, T, mode=("A" if relaxed_industry_scope else "P"),
            taxonomy=taxonomy, level=level, cutoff=eff_cutoff,
            lookback_years=lookback_years, hurdle=hurdle, hurdle_basis=hurdle_basis,
        )
    if relaxed_industry_scope:
        if panel.get("mode") != "A" or panel.get("backtest_eligible"):
            raise FutureDataError(
                "uncertified-industry research scope requires an as-of mode A panel "
                "(backtest_eligible=false); PIT P or latest-restated L panel is not accepted"
            )
    elif panel.get("mode") != "P" or not panel.get("backtest_eligible"):
        raise FutureDataError("A/B classification requires PIT (P) panel; L/latest_restated is not replayable")
    panel_values: dict[tuple[str, str], dict[str, Any]] = {}
    for row in panel["rows"]:
        panel_values[(row["taxonomy_version"], row["industry_code"])] = {
            name: m["value"] for name, m in row["metrics"].items()
        }
    eligible_cfg = norm["eligible"]
    min_years = eligible_cfg["min_listing_years"]
    age_threshold = _subtract_years(T, min_years) if min_years > 0 else None
    target_year = T.year - 1
    st_available = bool(getattr(data, "st_status_available", True))
    suspend_available = bool(getattr(data, "suspend_status_available", True))
    st_known_codes: set[str] | None = getattr(data, "st_known_codes", None)
    suspend_known_codes: set[str] | None = getattr(data, "suspend_known_codes", None)

    def _stock_status_gaps(code: str) -> list[str]:
        """逐股状态可用性；独立于 include_st/include_suspended（数据缺失≠允许 ST/停牌交易）。"""
        gaps: list[str] = []
        st_ok = (code in st_known_codes) if st_known_codes is not None else st_available
        susp_ok = (code in suspend_known_codes) if suspend_known_codes is not None else suspend_available
        if not st_ok:
            gaps.append("st_status_unavailable")
        if not susp_ok:
            gaps.append("suspend_status_unavailable")
        return gaps

    status_gaps_seen: Counter[str] = Counter()

    entries: list[dict[str, Any]] = []
    outside = Counter()
    excluded = Counter()
    u_reasons = Counter()
    n_listed = 0
    for sec in data.securities():
        code = sec.stock_code
        if not sec.is_listed_as_of(T):
            if sec.listing_date is None:
                outside["unresolved_identity"] += 1
            elif sec.listing_date > T:
                outside["not_yet_listed"] += 1
            else:
                outside["delisted_before_or_on"] += 1
            continue
        n_listed += 1
        # 资格（E）：全部按 as-of 状态，不读当前 ST/停牌/上市
        if sec.listing_date is None:
            excluded["unresolved_identity"] += 1
            entries.append({"stock_code": code, "group": "E", "exclusion_reason": "unresolved_identity", "reasons": ["unresolved_identity"]})
            continue
        if age_threshold is not None and sec.listing_date > age_threshold:
            excluded["listing_age"] += 1
            entries.append({"stock_code": code, "group": "E", "exclusion_reason": "listing_age", "reasons": ["listing_age"]})
            continue
        stock_gaps = _stock_status_gaps(code)
        if stock_gaps:
            # 该股在所需数据窗口内状态未知：不能把"未知"当成"非 ST / 非停牌"；fail-closed 进 U。
            for gap in stock_gaps:
                u_reasons[gap] += 1
                status_gaps_seen[gap] += 1
            entries.append({
                "stock_code": code, "group": "U", "reasons": list(stock_gaps),
                "status_gaps": list(stock_gaps),
            })
            continue
        if not eligible_cfg["include_st"] and sec.is_st_as_of(T):
            excluded["st"] += 1
            entries.append({"stock_code": code, "group": "E", "exclusion_reason": "st", "reasons": ["st"]})
            continue
        bar = data.price_bar(code, T)
        if bar is None:
            excluded["no_price_at_formation"] += 1
            entries.append({"stock_code": code, "group": "E", "exclusion_reason": "no_price_at_formation", "reasons": ["no_price_at_formation"]})
            continue
        if not eligible_cfg["include_suspended"] and not bar.tradable:
            excluded["suspended"] += 1
            entries.append({"stock_code": code, "group": "E", "exclusion_reason": "suspended", "reasons": ["suspended"]})
            continue
        # 规则求值：行业面板 + PIT 股票年度指标
        ind = data.industry_as_of(
            code, eff_cutoff, taxonomy=taxonomy, level=level,
            certified_only=not relaxed_industry_scope,
        )
        industry_metrics: dict[str, Any] = {}
        ind_code = ind_version = None
        industry_missing = True
        if ind is not None:
            ind_code, _ = ind.code_for(level)
            if ind_code:
                ind_version = ind.taxonomy_version
                industry_metrics = panel_values.get((ind_version, str(ind_code)), {})
                industry_missing = not bool(industry_metrics)
        sm = build_stock_metrics(
            data, code, eff_cutoff, target_year=target_year, lookback_years=lookback_years,
            certified_only=True, allow_latest=False,
        )
        stock_metrics = sm["metrics"]
        annual_source_classes = dict(
            sm.get("annual_metric_value_source_classes", {}).get(str(target_year), {})
        )
        group, details, u_reason_list = evaluate_conditions(
            norm["conditions"], norm["match"], industry_metrics, stock_metrics
        )
        record: dict[str, Any] = {
            "stock_code": code,
            "group": group,
            "industry_code": str(ind_code) if ind_code else None,
            "industry_version": ind_version,
            "industry_missing": industry_missing,
            "matched_conditions": details,
            "annual_metric_value_sources": annual_source_classes,
            "reasons": list(u_reason_list),
        }
        if group == "U":
            reason = ";".join(u_reason_list) or "unevaluable"
            if industry_missing and any(c["scope"] == "industry" for c in norm["conditions"]):
                reason = f"{reason};missing_or_uncertified_industry"
            record["reasons"] = [reason]
            for part in str(reason).split(";"):
                if part:
                    u_reasons[part] += 1
        entries.append(record)

    counts = Counter(e["group"] for e in entries)
    value_source_counts: dict[str, dict[str, int]] = {}
    for e in entries:
        for fld, cls in (e.get("annual_metric_value_sources") or {}).items():
            bucket = value_source_counts.setdefault(str(fld), {})
            bucket[str(cls)] = bucket.get(str(cls), 0) + 1
    result: dict[str, Any] = {
        "formation_date": T.isoformat(),
        "cutoff": eff_cutoff.isoformat(),
        "rule_name": norm["name"],
        "annual_metric_value_policy": annual_policy,
        "annual_period_eligible": True,
        "annual_metric_value_source_counts": value_source_counts,
        "counts": {
            "universe_listed_asof": n_listed,
            "eligible": counts.get("A", 0) + counts.get("B", 0) + counts.get("U", 0),
            "A": counts.get("A", 0),
            "B": counts.get("B", 0),
            "U": counts.get("U", 0),
            "E": counts.get("E", 0),
            "excluded_by_reason": _counts(excluded),
            "u_reasons": _counts(u_reasons),
            "outside_universe": _counts(outside),
        },
        "outside_universe": _counts(outside),
        "status_gaps": sorted(status_gaps_seen),
        "status_gap_counts": _counts(status_gaps_seen),
        "status_availability": {"st": st_available, "suspended": suspend_available},
        "partition_ok": len(entries) == n_listed and sum(counts.values()) == n_listed,
        "entries": entries,
        "panel_summary": {
            "mode": panel["mode"],
            "backtest_eligible": panel["backtest_eligible"],
            "n_industry_unknown": panel.get("n_industry_unknown", 0),
            "n_rows": len(panel.get("rows", [])),
            "formula_version": panel.get("formula_version"),
            "warnings": panel.get("warnings", []),
        },
    }
    if relaxed_industry_scope:
        result["industry_scope_mode"] = UNCERTIFIED_INDUSTRY_SCOPE_MODE
        result["uncertified_industry_research_only"] = True
    return result


# ── 形成日生成 ────────────────────────────────────────────────────────
def generate_formation_dates(
    calendar: Any, start: dt.date | str, end: dt.date | str, frequency: str = "annual"
) -> list[dt.date]:
    s, e = as_date(start), as_date(end)
    if s is None or e is None:
        raise BacktestError("formation schedule requires start/end")
    days = calendar.between(s, e)
    if frequency not in ("monthly", "quarterly", "annual"):
        raise BacktestError(f"unknown formation frequency: {frequency!r}")
    seen: dict[tuple[int, int], bool] = {}
    out: list[dt.date] = []
    for day in days:
        if frequency == "monthly":
            key = (day.year, day.month)
            ok = True
        elif frequency == "quarterly":
            key = (day.year, (day.month - 1) // 3)
            # 季报/年报披露季后：2/5/8/11 月首个交易日（5 月=年报季；不是 1 月“猜年报”）
            ok = day.month in (2, 5, 8, 11)
        else:
            key = (day.year, 0)
            # 年报披露季之后：每年 5 月首个交易日（与原始材料“5 月 1 日”示例一致）
            ok = day.month == 5
        if ok and key not in seen:
            seen[key] = True
            out.append(day)
    return out


# ── 事件研究主函数 ───────────────────────────────────────────────────
def run_event_study(
    data: BacktestData,
    *,
    rule: Mapping[str, Any],
    formation_dates: Iterable[dt.date | str] | None = None,
    formation: Mapping[str, Any] | None = None,
    holding_days: int | None = None,
    benchmark_id: str = "000300",
    good_outcome: Mapping[str, Any] | None = None,
    lookback_years: int = 5,
    hurdle: float = 0.10,
    hurdle_basis: str = "after_tax",
    taxonomy: str = "capco_association",
    level: str = "L1",
    rights_policy: str = "decline",
    entry_defer_days: int = 0,
    require_limit_data: bool = True,
    suspension_action_policy: str = "fail_closed",
    exit_policy: str = "fixed",
    exit_defer_max_days: int = 250,
    entry_suspension_defer_days: int = 0,
    bridge_suspended_day_events: bool = False,
    settle_suspended_through_delisting: bool = False,
    min_A: int = 20,
    min_B: int = 50,
    max_u_ratio: float = 0.05,
    max_unprovable_ratio: float = 0.01,
    walk_forward: Mapping[str, Any] | None = None,
    rule_selected_on: dt.date | str | None = None,
    rule_selection: Mapping[str, Any] | None = None,
    run_ablation: bool = False,
    include_entries: bool = True,
    transaction_costs: Mapping[str, Any] | None = None,
    allow_uncertified_industry_scope: bool = False,
) -> dict[str, Any]:
    """运行 A/B/U/E 事件研究（一个或多个形成日）；返回可 JSON 序列化的 payload。"""
    if rights_policy not in ("decline", "subscribe"):
        raise BacktestError(f"unknown rights_policy: {rights_policy!r}")
    if suspension_action_policy not in ("fail_closed", "bridge_to_next_tradable_bar"):
        raise BacktestError(
            f"unknown suspension_action_policy: {suspension_action_policy!r}"
        )
    if exit_policy not in ("fixed", "next_tradable_on_suspension"):
        raise BacktestError(f"unknown exit_policy: {exit_policy!r}")
    if not (0 <= int(exit_defer_max_days) <= 500):
        raise BacktestError("exit_defer_max_days must be within 0..500")
    if not (0 <= int(entry_suspension_defer_days) <= 500):
        raise BacktestError("entry_suspension_defer_days must be within 0..500")
    if not isinstance(bridge_suspended_day_events, bool):
        raise BacktestError("bridge_suspended_day_events must be boolean")
    if not isinstance(settle_suspended_through_delisting, bool):
        raise BacktestError("settle_suspended_through_delisting must be boolean")
    costs = normalize_transaction_costs(transaction_costs)
    if not isinstance(allow_uncertified_industry_scope, bool):
        raise BacktestError("allow_uncertified_industry_scope must be boolean")
    norm = normalize_rule(rule)
    industry_scope_relaxed = bool(
        allow_uncertified_industry_scope
        and any(c["scope"] == "industry" for c in norm["conditions"])
    )
    costs_warning = (
        f"TRANSACTION_COSTS_APPLIED:{_transaction_costs_label(costs)}"
        if costs is not None else None
    )
    supp_manifest = data.annual_metric_supplement_manifest()
    supp_present = bool(supp_manifest.get("present"))
    annual_policy = ANNUAL_METRIC_VALUE_POLICY + (
        "; +baostock_original_derived_fill_missing_target_year_only" if supp_present else ""
    )
    good_spec = _normalize_good_outcome(good_outcome)
    calendar = data.calendar()
    fcfg = dict(formation or {})
    if holding_days is None:
        holding_days = int(fcfg.get("holding_days", 250))
    if holding_days < 1:
        raise BacktestError("holding_days must be >= 1")
    if formation_dates is not None:
        dates = [as_date(d) for d in formation_dates]
    elif fcfg.get("dates"):
        dates = [as_date(d) for d in fcfg["dates"]]
    else:
        dates = generate_formation_dates(
            calendar, fcfg.get("start"), fcfg.get("end"), str(fcfg.get("frequency", "annual"))
        )
    dates = sorted({d for d in dates if d is not None})
    if not dates:
        raise BacktestError("no formation dates produced")
    for d in dates:
        if not calendar.has(d):
            raise BacktestError(f"formation date {d} is not a trading day in calendar")

    current_rule_hash = rule_hash(norm)
    effective_selected_on = as_date(rule_selected_on) if rule_selected_on is not None else None
    declared_selection: dict[str, Any] | None = dict(rule_selection) if rule_selection is not None else None
    if declared_selection is not None:
        sel_hash = str(declared_selection.get("rule_hash") or "").strip()
        rs_on = as_date(declared_selection.get("selected_on"))
        # 当前运行规则与该证据声称选中的规则 hash 不一致 → 严格拒绝（规则选后被改/旧证据不可继承）
        if sel_hash and sel_hash != current_rule_hash:
            raise PolicyViolation(
                "rule hash changed after selection: current rule "
                f"{current_rule_hash[:16]} != selected {sel_hash[:16]}; cannot inherit old rule_selected_on "
                "or claim OOS (pre-register/version the rule before OOS)"
            )
        if effective_selected_on is not None and rs_on is not None and effective_selected_on != rs_on:
            raise PolicyViolation(
                f"rule_selected_on {effective_selected_on} disagrees with rule_selection.selected_on {rs_on}"
            )
        if effective_selected_on is None and rs_on is not None:
            effective_selected_on = rs_on

    wf: dict[str, Any] | None = None
    if walk_forward is not None:
        wf = dict(walk_forward)
        wf["train_start"] = as_date(wf.get("train_start")) if wf.get("train_start") else None
        wf["train_end"] = as_date(wf.get("train_end")) if wf.get("train_end") else None
        wf["test_start"] = as_date(wf.get("test_start"))
        wf["test_end"] = as_date(wf.get("test_end")) if wf.get("test_end") else None
        if wf["test_start"] is None:
            raise BacktestError("walk_forward.test_start is required")
        if wf["train_end"] is not None and wf["train_end"] >= wf["test_start"]:
            raise PolicyViolation(
                f"walk_forward train_end {wf['train_end']} overlaps/after test_start {wf['test_start']}; "
                "in-sample tuning must end before OOS starts"
            )

    # R2：外部冻结 JSON 证据重算核验（存在/可解析/freeze_hash/rule_hash/candidates/selected_on<=train_end/source_commit）
    rule_evidence = verify_rule_selection_evidence(
        declared_selection, current_rule=norm, walk_forward=wf,
    )
    selection_verified = bool(rule_evidence["verified"])
    selection_evidence_reasons = list(rule_evidence["reasons"])

    def evaluate_window(day: dt.date, exit_days: list[dt.date]) -> tuple[str, list[str]]:
        """按 formation 与 **exit** 双边界判角色；跨界不得算 in_sample/oos。"""
        if wf is None:
            return "not_split", []
        ts, te = wf["test_start"], wf.get("test_end")
        tre, trs = wf.get("train_end"), wf.get("train_start")
        exits = [x for x in exit_days if x is not None]
        if day >= ts and (te is None or day <= te):
            reasons: list[str] = []
            if te is None:
                reasons.append("oos_test_end_missing")
            elif any(x > te for x in exits):
                reasons.append("oos_exit_after_test_end")
            if reasons:
                return "straddling", reasons
            return "oos", []
        if tre is not None and day <= tre and (trs is None or day >= trs):
            if any(x >= ts for x in exits):
                return "straddling", ["in_sample_exit_crosses_test_start"]
            return "in_sample", []
        if tre is not None and day > tre and day < ts:
            return "unassigned", ["formation_between_train_and_test"]
        return "unassigned", ["formation_outside_walk_forward_windows"]

    def exit_role_bound(day: dt.date) -> dt.date | None:
        """Latest allowed deferred exit date that keeps the same WF role."""
        if wf is None:
            return None
        ts, te, tre = wf["test_start"], wf.get("test_end"), wf.get("train_end")
        if day >= ts:
            return te
        if tre is not None and day <= tre:
            return ts - dt.timedelta(days=1)
        return None

    def within_role_bound(day: dt.date, exit_day: dt.date | None) -> bool:
        if wf is None:
            return True
        if exit_day is None:
            return False
        bound = exit_role_bound(day)
        if day >= wf["test_start"]:
            return bound is not None and exit_day <= bound
        if wf.get("train_end") is not None and day <= wf["train_end"]:
            return exit_day < wf["test_start"]
        return True

    cohorts: list[dict[str, Any]] = []
    for T in dates:
        cls = classify_universe(
            data, T, rule=norm, taxonomy=taxonomy, level=level,
            lookback_years=lookback_years, hurdle=hurdle, hurdle_basis=hurdle_basis,
            allow_uncertified_industry_scope=allow_uncertified_industry_scope,
        )
        status_gaps = list(cls.get("status_gaps", []))
        counts = cls["counts"]
        nA, nB, nU = counts["A"], counts["B"], counts["U"]
        eligible = nA + nB + nU
        u_ratio = nU / eligible if eligible else 0.0
        cohort: dict[str, Any] = {
            "formation_date": T.isoformat(),
            "cutoff": cls["cutoff"],
            "sample_role": None,
            "partition_ok": cls["partition_ok"],
            "counts": counts,
            "outside_universe": cls["outside_universe"],
            "u_ratio": u_ratio,
            "status_gaps": status_gaps,
            "annual_metric_value_policy": annual_policy,
            "annual_metric_value_source_counts": cls.get("annual_metric_value_source_counts", {}),
            "sample_role_note": None,
            "entries": [],
        }
        A_entries = [e for e in cls["entries"] if e["group"] == "A"]
        B_entries = [e for e in cls["entries"] if e["group"] == "B"]
        U_entries = [e for e in cls["entries"] if e["group"] == "U"]
        E_entries = [e for e in cls["entries"] if e["group"] == "E"]
        # 未来窗口是否足够
        try:
            first_entry_day = calendar.strictly_after(T)
        except BacktestError:
            first_entry_day = None
        horizon_complete = first_entry_day is not None
        evaluated: list[dict[str, Any]] = []
        for group_name, group_entries in (("A", A_entries), ("B", B_entries)):
            for e in group_entries:
                code = e["stock_code"]
                entry_day, delay, block = find_entry(
                    data, code, T, calendar,
                    max_defer_days=entry_defer_days, require_limit_data=require_limit_data,
                    suspension_defer_days=entry_suspension_defer_days,
                )
                if (
                    entry_suspension_defer_days > 0
                    and entry_day is not None
                    and delay
                    and not within_role_bound(T, calendar.shift(entry_day, holding_days - 1))
                ):
                    # Deferral would move exit across the frozen WF boundary
                    # (would change role); fall back to strict no-deferral.
                    _, _, base_block = find_entry(
                        data, code, T, calendar,
                        max_defer_days=0, require_limit_data=require_limit_data,
                        suspension_defer_days=0,
                    )
                    entry_day, delay, block = None, None, base_block or "entry_not_tradable"
                rec: dict[str, Any] = {
                    "stock_code": code,
                    "group": group_name,
                    "industry_code": e.get("industry_code"),
                    "industry_version": e.get("industry_version"),
                    "matched_conditions": e.get("matched_conditions", []),
                    "annual_metric_value_sources": e.get("annual_metric_value_sources", {}),
                    "annual_metric_value_policy": annual_policy,
                    "entry_date": entry_day.isoformat() if entry_day else None,
                    "entry_delay_days": delay,
                    "exit_date": None,
                    "exit_date_original": None,
                    "exit_defer_days": 0,
                    "exit_terminal_settlement": False,
                    "exit_terminal_settlement_type": None,
                    "terminal_extension_holding_days": None,
                    "entry_price": None,
                    "gross_return": None,
                    "benchmark_return": None,
                    "good_outcome": None,
                    "return_status": "UNPROVABLE",
                    "return_reason": block or "entry_not_tradable",
                    "corporate_action_bridge_count": 0,
                    "delisted_during_hold": False,
                    "settled": None,
                    "rights_policy": rights_policy,
                    "benchmark_basis": None,
                }
                if costs is not None:
                    rec["net_return"] = None
                    rec["cost_rates"] = None
                if entry_day is not None:
                    exit_day = calendar.shift(entry_day, holding_days - 1)
                    if exit_day is None:
                        horizon_complete = False
                        rec["return_reason"] = "incomplete_future_window"
                        rec["return_status"] = "UNPROVABLE"
                    else:
                        rec["exit_date"] = exit_day.isoformat()
                        tr = interval_total_return(
                            data, code, entry_day, exit_day, rights_policy=rights_policy,
                            suspension_action_policy=suspension_action_policy,
                            bridge_suspended_day_events=bridge_suspended_day_events,
                        )
                        if (
                            exit_policy == "next_tradable_on_suspension"
                            and tr.get("status") == "UNPROVABLE"
                            and tr.get("reason") == "price_tail_missing"
                        ):
                            deferred, offset = find_deferred_exit(
                                data, code, exit_day, calendar,
                                max_defer_days=exit_defer_max_days,
                                max_exit_date=exit_role_bound(T),
                            )
                            if deferred is not None:
                                tr2 = interval_total_return(
                                    data, code, entry_day, deferred,
                                    rights_policy=rights_policy,
                                    suspension_action_policy=suspension_action_policy,
                                    bridge_suspended_day_events=bridge_suspended_day_events,
                                )
                                # Accept only a fully provable deferred return; else
                                # keep the original fail-closed price_tail_missing.
                                if tr2.get("status") == "PROVABLE" and tr2.get("gross_return") is not None:
                                    rec["exit_date_original"] = exit_day.isoformat()
                                    exit_day = deferred
                                    rec["exit_date"] = exit_day.isoformat()
                                    rec["exit_defer_days"] = offset
                                    tr = tr2
                        if (
                            settle_suspended_through_delisting
                            and tr.get("status") == "UNPROVABLE"
                            and tr.get("reason") == "price_tail_missing"
                        ):
                            out_date = find_suspended_through_delisting_settlement(
                                data, code, exit_day, calendar,
                                max_exit_date=exit_role_bound(T),
                            )
                            if out_date is not None:
                                tr2 = interval_total_return(
                                    data, code, entry_day, out_date,
                                    rights_policy=rights_policy,
                                    suspension_action_policy=suspension_action_policy,
                                    bridge_suspended_day_events=bridge_suspended_day_events,
                                )
                                # Accept only a fully provable terminal-settled
                                # extension; otherwise keep the price_tail_missing.
                                if tr2.get("status") == "PROVABLE" and tr2.get("gross_return") is not None:
                                    rec["exit_date_original"] = exit_day.isoformat()
                                    rec["exit_terminal_settlement"] = True
                                    rec["exit_terminal_settlement_type"] = "swap_merger"
                                    rec["terminal_extension_holding_days"] = (
                                        calendar.index(out_date) - calendar.index(entry_day) + 1
                                    )
                                    exit_day = out_date
                                    rec["exit_date"] = exit_day.isoformat()
                                    tr = tr2
                        rec["corporate_action_bridge_count"] = len(
                            tr.get("corporate_action_bridges") or []
                        )
                        rec["suspended_day_bridge_count"] = sum(
                            1 for b in (tr.get("corporate_action_bridges") or [])
                            if b.get("bridged_from") == "suspended_bar"
                        )
                        rec["entry_price"] = tr.get("entry_price")
                        rec["delisted_during_hold"] = bool(tr.get("delisted_during_hold"))
                        rec["settled"] = tr.get("settled")
                        rec["return_reason"] = tr.get("reason")
                        if tr.get("status") == "PROVABLE" and tr.get("gross_return") is not None:
                            rec["return_status"] = "PROVABLE"
                            rec["gross_return"] = float(tr["gross_return"])
                            bm = benchmark_window(data, benchmark_id, entry_day, exit_day)
                            rec["benchmark_return"] = bm.get("return")
                            rec["benchmark_basis"] = bm.get("basis")
                            rec["benchmark_status"] = bm.get("status")
                            outcome_return = rec["gross_return"]
                            if costs is not None:
                                rates = transaction_cost_rates(costs, exit_day)
                                net = net_return_after_costs(rec["gross_return"], rates)
                                rec["net_return"] = net
                                rec["cost_rates"] = rates
                                outcome_return = net
                            rec["good_outcome"] = None
                            if good_spec["kind"] == "beat_benchmark" and bm.get("basis") != "total_return_index":
                                rec["benchmark_not_total_return_for_good_outcome"] = True
                            else:
                                effective_holding_days = (
                                    calendar.index(exit_day) - calendar.index(entry_day) + 1
                                    if (rec.get("exit_defer_days") or rec.get("exit_terminal_settlement"))
                                    else holding_days
                                )
                                rec["good_outcome"] = _is_good(
                                    outcome_return, rec["benchmark_return"],
                                    effective_holding_days, good_spec,
                                )
                        else:
                            rec["return_status"] = "UNPROVABLE"
                            rec["return_reason"] = tr.get("reason") or "unprovable"
                evaluated.append(rec)
        exit_days = [
            dt.date.fromisoformat(r["exit_date"])
            for r in evaluated
            if r.get("exit_date")
        ]
        role, window_reasons = evaluate_window(T, exit_days)
        cohort["sample_role"] = role
        cohort["sample_role_note"] = (
            "no walk_forward split provided" if wf is None
            else None if role in ("in_sample", "oos")
            else ";".join(window_reasons)
        )
        status_gaps = cohort["status_gaps"]
        price_index_only = any(r.get("benchmark_basis") == "price_index" for r in evaluated)
        limit_not_required = not require_limit_data
        # 汇总 A/B
        def _group_stats(group: str, rows: list[dict[str, Any]] = evaluated) -> dict[str, Any]:
            ge = [r for r in rows if r["group"] == group]
            total = len(ge)
            valid = [r for r in ge if r["return_status"] == "PROVABLE" and r["gross_return"] is not None]
            rets = [float(r["gross_return"]) for r in valid]
            good_eval = [r for r in valid if r["good_outcome"] is not None]
            good_true = sum(1 for r in good_eval if r["good_outcome"] is True)
            unprov = [r for r in ge if r["return_status"] != "PROVABLE"]
            unprov_reasons = Counter(str(r.get("return_reason") or "unknown") for r in unprov)
            delisted = [r for r in ge if r["delisted_during_hold"]]
            delisted_settled = [r for r in delisted if r.get("settled") is True]
            out: dict[str, Any] = {
                "n": total,
                "return_valid_n": len(valid),
                "return_unprovable_n": len(unprov),
                "return_unprovable_reasons": _counts(unprov_reasons),
                "good_evaluable_n": len(good_eval),
                "good_true_n": good_true,
                "density": (good_true / len(good_eval)) if good_eval else None,
                "median_return": median(rets),
                "mean_return": mean(rets),
                "positive_ratio": (sum(1 for x in rets if x > 0) / len(rets)) if rets else None,
                "halved_ratio": (sum(1 for x in rets if x <= -0.5) / len(rets)) if rets else None,
                "delisted_n": len(delisted),
                "delisted_settled_n": len(delisted_settled),
                "delisted_unsettled_n": len(delisted) - len(delisted_settled),
                "delisted_ratio": (len(delisted) / total) if total else None,
                "left_tail": min(rets) if rets else None,
                "right_tail": max(rets) if rets else None,
                "returns": rets,
            }
            if costs is not None:
                net_rets = [
                    float(r["net_return"]) for r in valid if r.get("net_return") is not None
                ]
                out.update({
                    "median_return_net": median(net_rets),
                    "mean_return_net": mean(net_rets),
                    "positive_ratio_net": (
                        (sum(1 for x in net_rets if x > 0) / len(net_rets))
                        if net_rets else None
                    ),
                    "halved_ratio_net": (
                        (sum(1 for x in net_rets if x <= -0.5) / len(net_rets))
                        if net_rets else None
                    ),
                    "left_tail_net": min(net_rets) if net_rets else None,
                    "right_tail_net": max(net_rets) if net_rets else None,
                    "returns_net": net_rets,
                })
            return out

        sa = _group_stats("A")
        sb = _group_stats("B")
        good_a, good_b = sa["good_true_n"], sb["good_true_n"]
        denom_good = sa["good_evaluable_n"] + sb["good_evaluable_n"]
        base_density = (good_a + good_b) / denom_good if denom_good else None
        density_a, density_b = sa["density"], sb["density"]
        lift = (
            density_a / base_density
            if density_a is not None and base_density not in (None, 0.0) else None
        )
        ab_ratio = (
            density_a / density_b
            if density_a is not None and density_b not in (None, 0.0) else None
        )
        valid_a, valid_b = sa["return_valid_n"], sb["return_valid_n"]
        unprov_ab = sa["return_unprovable_n"] + sb["return_unprovable_n"]
        unprov_ratio = (unprov_ab / (nA + nB)) if (nA + nB) else 0.0
        unprov_a = (sa["return_unprovable_n"] / nA) if nA else 0.0
        unprov_b = (sb["return_unprovable_n"] / nB) if nB else 0.0
        unprov_max_group = max(unprov_a, unprov_b)
        good_none = (valid_a - sa["good_evaluable_n"]) + (valid_b - sb["good_evaluable_n"])
        sample_ok = valid_a >= min_A and valid_b >= min_B
        reason_codes: list[str] = []
        if not cls["partition_ok"]:
            reason_codes.append("partition_mismatch")
        if not horizon_complete:
            reason_codes.append("horizon_incomplete")
        if first_entry_day is None:
            reason_codes.append("no_next_trading_day")
        for gap in status_gaps:
            if gap not in reason_codes:
                reason_codes.append(str(gap))
        for wr in window_reasons:
            if wr not in reason_codes:
                reason_codes.append(wr)
        if price_index_only:
            reason_codes.append("price_index_only_benchmark")
        if limit_not_required:
            reason_codes.append("limit_data_not_required")
        if good_none > 0:
            if any(r.get("benchmark_not_total_return_for_good_outcome") for r in evaluated):
                reason_codes.append("benchmark_not_total_return_for_good_outcome")
            else:
                reason_codes.append("benchmark_missing_for_good_outcome")
        if not sample_ok:
            reason_codes.append("insufficient_sample")
        if u_ratio > max_u_ratio:
            reason_codes.append("u_ratio_above_threshold")
        # Spec gate is per group: both A and B must each have unprovable return ratio
        # <= max_unprovable_ratio. Pooled A+B (legacy unprov_ratio) is kept for reporting
        # but must not let a group with >1% unprovable pass (review-ab-v4 F11).
        if unprov_max_group > max_unprovable_ratio:
            reason_codes.append("return_unprovable_ratio_above_threshold")
        if wf is None:
            reason_codes.append("no_walk_forward_split")
        if nA + nB == 0:
            reason_codes.append("no_evaluable_a_b")
        window_blocked = role in ("straddling", "unassigned")
        # cohort verdict
        if not cls["partition_ok"] or not horizon_complete or first_entry_day is None or (nA + nB == 0):
            verdict = "FAIL"
        elif window_blocked or good_none > 0:
            verdict = "PARTIAL"
        elif not sample_ok:
            verdict = "INSUFFICIENT_SAMPLE"
        elif wf is None or (
            u_ratio > max_u_ratio
            or unprov_max_group > max_unprovable_ratio
            or price_index_only
            or limit_not_required
        ):
            verdict = "PARTIAL"
        else:
            verdict = "CERTIFIED"

        metrics_out: dict[str, Any] = {
            "density_A": density_a,
            "density_B": density_b,
            "base_density_A_plus_B": base_density,
            "lift_A_vs_base": lift,
            "ab_density_ratio": ab_ratio,
            "median_return_A": sa["median_return"],
            "median_return_B": sb["median_return"],
            "mean_return_A": sa["mean_return"],
            "mean_return_B": sb["mean_return"],
            "positive_ratio_A": sa["positive_ratio"],
            "positive_ratio_B": sb["positive_ratio"],
            "halved_ratio_A": sa["halved_ratio"],
            "halved_ratio_B": sb["halved_ratio"],
            "delisted_ratio_A": sa["delisted_ratio"],
            "delisted_ratio_B": sb["delisted_ratio"],
            "return_valid_coverage_A": (valid_a / nA) if nA else None,
            "return_valid_coverage_B": (valid_b / nB) if nB else None,
            "u_ratio": u_ratio,
            "return_unprovable_ratio_AB": unprov_ratio,
        }
        if costs is not None:
            metrics_out.update({
                "median_return_A_net": sa.get("median_return_net"),
                "median_return_B_net": sb.get("median_return_net"),
                "mean_return_A_net": sa.get("mean_return_net"),
                "mean_return_B_net": sb.get("mean_return_net"),
                "positive_ratio_A_net": sa.get("positive_ratio_net"),
                "positive_ratio_B_net": sb.get("positive_ratio_net"),
                "halved_ratio_A_net": sa.get("halved_ratio_net"),
                "halved_ratio_B_net": sb.get("halved_ratio_net"),
            })
        if industry_scope_relaxed:
            if UNCERTIFIED_INDUSTRY_REASON not in reason_codes:
                reason_codes.append(UNCERTIFIED_INDUSTRY_REASON)
            # Research approximation: never CERTIFIED, even if every other gate passed.
            if verdict == "CERTIFIED":
                verdict = "PARTIAL"

        cohort.update({
            "horizon_complete": horizon_complete,
            "unprovable_ratio_ab": unprov_ratio,
            "unprovable_ratio_A": unprov_a,
            "unprovable_ratio_B": unprov_b,
            "unprovable_ratio_max_group": unprov_max_group,
            "sample_ok": sample_ok,
            "sample_thresholds": {"min_A": min_A, "min_B": min_B, "max_u_ratio": max_u_ratio, "max_unprovable_ratio": max_unprovable_ratio},
            "A": {k: v for k, v in sa.items() if k not in ("returns", "returns_net")},
            "B": {k: v for k, v in sb.items() if k not in ("returns", "returns_net")},
            "metrics": metrics_out,
            "verdict": verdict,
            "reason_codes": reason_codes,
            "window_issues": window_reasons,
            "limit_data_required": bool(require_limit_data),
            "price_index_only_benchmark": bool(price_index_only),
            "warnings": (
                (["PRICE_INDEX_ONLY_BENCHMARK", "NOT_TOTAL_RETURN_COMPARABLE"] if price_index_only else [])
                + (["LIMIT_DATA_NOT_REQUIRED"] if limit_not_required else [])
                + ([str(g) for g in status_gaps] if status_gaps else [])
                + ([costs_warning] if costs_warning else [])
                + ([UNCERTIFIED_INDUSTRY_WARNING] if industry_scope_relaxed else [])
            ),
            "U": [
                {"stock_code": e["stock_code"], "reasons": e.get("reasons", [])}
                for e in U_entries
            ],
            "E": [
                {"stock_code": e["stock_code"], "reasons": e.get("reasons", [])}
                for e in E_entries
            ],
        })
        if industry_scope_relaxed:
            cohort["industry_scope_mode"] = UNCERTIFIED_INDUSTRY_SCOPE_MODE
        if include_entries:
            cohort["entries"] = evaluated
        cohorts.append(cohort)

    def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
        lifts = [c["metrics"]["lift_A_vs_base"] for c in rows if c["metrics"]["lift_A_vs_base"] is not None]
        abrs = [c["metrics"]["ab_density_ratio"] for c in rows if c["metrics"]["ab_density_ratio"] is not None]
        dens_a = [c["metrics"]["density_A"] for c in rows if c["metrics"]["density_A"] is not None]
        dens_b = [c["metrics"]["density_B"] for c in rows if c["metrics"]["density_B"] is not None]
        med_a = [c["metrics"]["median_return_A"] for c in rows if c["metrics"]["median_return_A"] is not None]
        med_b = [c["metrics"]["median_return_B"] for c in rows if c["metrics"]["median_return_B"] is not None]
        win_density = sum(1 for c in rows if c["metrics"]["density_A"] is not None and c["metrics"]["density_B"] is not None and c["metrics"]["density_A"] > c["metrics"]["density_B"])
        comp_density = sum(1 for c in rows if c["metrics"]["density_A"] is not None and c["metrics"]["density_B"] is not None)
        win_median = sum(1 for c in rows if c["metrics"]["median_return_A"] is not None and c["metrics"]["median_return_B"] is not None and c["metrics"]["median_return_A"] > c["metrics"]["median_return_B"])
        comp_median = sum(1 for c in rows if c["metrics"]["median_return_A"] is not None and c["metrics"]["median_return_B"] is not None)
        verdicts = Counter(c["verdict"] for c in rows)
        out: dict[str, Any] = {
            "n_cohorts": len(rows),
            "verdict_counts": _counts(verdicts),
            "lift_median": median(lifts),
            "ab_density_ratio_median": median(abrs),
            "density_A_median": median(dens_a),
            "density_B_median": median(dens_b),
            "median_return_A_median": median(med_a),
            "median_return_B_median": median(med_b),
            "windows_A_density_better": win_density,
            "windows_A_density_comparable": comp_density,
            "windows_A_median_better": win_median,
            "windows_A_median_comparable": comp_median,
            "cohort_overlap_warning": "cohorts may overlap when holding_days spans multiple formation dates; do not treat as iid",
            "verdicts": [c["verdict"] for c in rows],
        }
        if costs is not None:
            med_a_net = [
                c["metrics"].get("median_return_A_net") for c in rows
                if c["metrics"].get("median_return_A_net") is not None
            ]
            med_b_net = [
                c["metrics"].get("median_return_B_net") for c in rows
                if c["metrics"].get("median_return_B_net") is not None
            ]
            mean_a_net = [
                c["metrics"].get("mean_return_A_net") for c in rows
                if c["metrics"].get("mean_return_A_net") is not None
            ]
            mean_b_net = [
                c["metrics"].get("mean_return_B_net") for c in rows
                if c["metrics"].get("mean_return_B_net") is not None
            ]
            pos_a_net = [
                c["metrics"].get("positive_ratio_A_net") for c in rows
                if c["metrics"].get("positive_ratio_A_net") is not None
            ]
            pos_b_net = [
                c["metrics"].get("positive_ratio_B_net") for c in rows
                if c["metrics"].get("positive_ratio_B_net") is not None
            ]
            halv_a_net = [
                c["metrics"].get("halved_ratio_A_net") for c in rows
                if c["metrics"].get("halved_ratio_A_net") is not None
            ]
            halv_b_net = [
                c["metrics"].get("halved_ratio_B_net") for c in rows
                if c["metrics"].get("halved_ratio_B_net") is not None
            ]
            win_median_net = sum(
                1 for c in rows
                if c["metrics"].get("median_return_A_net") is not None
                and c["metrics"].get("median_return_B_net") is not None
                and c["metrics"]["median_return_A_net"] > c["metrics"]["median_return_B_net"]
            )
            comp_median_net = sum(
                1 for c in rows
                if c["metrics"].get("median_return_A_net") is not None
                and c["metrics"].get("median_return_B_net") is not None
            )
            out.update({
                "median_return_A_net_median": median(med_a_net),
                "median_return_B_net_median": median(med_b_net),
                "mean_return_A_net_median": median(mean_a_net),
                "mean_return_B_net_median": median(mean_b_net),
                "positive_ratio_A_net_median": median(pos_a_net),
                "positive_ratio_B_net_median": median(pos_b_net),
                "halved_ratio_A_net_median": median(halv_a_net),
                "halved_ratio_B_net_median": median(halv_b_net),
                "windows_A_median_net_better": win_median_net,
                "windows_A_median_net_comparable": comp_median_net,
            })
        return out

    aggregate = _aggregate(cohorts)
    aggregate["scope"] = "all_cohorts_exploratory_including_in_sample_and_straddling"
    oos_rows = [c for c in cohorts if c["sample_role"] == "oos"]
    in_rows = [c for c in cohorts if c["sample_role"] == "in_sample"]
    straddling_rows = [c for c in cohorts if c["sample_role"] == "straddling"]
    unassigned_rows = [c for c in cohorts if c["sample_role"] == "unassigned"]
    all_certified = bool(cohorts) and all(c["verdict"] == "CERTIFIED" for c in cohorts)
    can_claim_oos = bool(
        wf is not None
        and all_certified
        and not industry_scope_relaxed
        and selection_verified
        and oos_rows
        and not straddling_rows
        and not unassigned_rows
    )
    oos_summary = {
        "available": can_claim_oos,
        "has_oos_cohorts": bool(oos_rows),
        "claimable": can_claim_oos,
        "n_cohorts": len(oos_rows),
        "aggregate": _aggregate(oos_rows) if oos_rows else None,
        "in_sample_n_cohorts": len(in_rows),
        "straddling_n_cohorts": len(straddling_rows),
        "unassigned_n_cohorts": len(unassigned_rows),
    }
    in_sample_summary = {
        "available": bool(in_rows),
        "n_cohorts": len(in_rows),
        "aggregate": _aggregate(in_rows) if in_rows else None,
    }
    overall_reasons: list[str] = []
    if industry_scope_relaxed:
        overall_reasons.append(UNCERTIFIED_INDUSTRY_REASON)
    if wf is None:
        overall_reasons.append("no_walk_forward_split")
    else:
        if not selection_verified:
            overall_reasons.append("rule_selection_unverified")
            for er in selection_evidence_reasons:
                if er not in overall_reasons:
                    overall_reasons.append(er)
        if not oos_rows:
            overall_reasons.append("no_oos_cohorts")
        if straddling_rows:
            overall_reasons.append("cohort_window_straddling")
        if unassigned_rows:
            overall_reasons.append("formations_outside_walk_forward_windows")
    verdict_counts = aggregate["verdict_counts"]
    if can_claim_oos:
        overall_verdict = "CERTIFIED"
    elif cohorts and (
        verdict_counts.get("CERTIFIED", 0) + verdict_counts.get("PARTIAL", 0) + verdict_counts.get("INSUFFICIENT_SAMPLE", 0) > 0
    ):
        overall_verdict = "PARTIAL"
    else:
        overall_verdict = "FAIL"
    if industry_scope_relaxed and overall_verdict == "CERTIFIED":
        overall_verdict = "PARTIAL"
    seen: set[str] = set()
    for r in list(overall_reasons):
        if r not in seen:
            seen.add(r)
    for c in cohorts:
        for r in c["reason_codes"]:
            if r not in seen:
                seen.add(r)
                overall_reasons.append(r)
    warnings: list[str] = []
    for c in cohorts:
        for w in c["warnings"]:
            if w not in warnings:
                warnings.append(w)
    if wf is None:
        warnings.append("NO_WALK_FORWARD_SPLIT")
    if wf is not None and not selection_verified:
        warnings.append("RULE_SELECTION_UNVERIFIED")
        warnings.append("RULE_SELECTION_EVIDENCE_INVALID")
    if selection_verified and rule_evidence.get("uncommitted_evidence"):
        warnings.append("RULE_SELECTION_UNCOMMITTED_EVIDENCE")
    if costs_warning and costs_warning not in warnings:
        warnings.append(costs_warning)
    if industry_scope_relaxed and UNCERTIFIED_INDUSTRY_WARNING not in warnings:
        warnings.append(UNCERTIFIED_INDUSTRY_WARNING)
    if entry_defer_days > 0:
        warnings.append(f"ENTRY_DEFERRED_UP_TO_{entry_defer_days}_DAYS")
    if entry_suspension_defer_days > 0:
        warnings.append(
            f"ENTRY_SUSPENSION_DEFERRED_UP_TO_{entry_suspension_defer_days}_DAYS"
        )
    corporate_action_bridge_total = sum(
        int(e.get("corporate_action_bridge_count") or 0)
        for c in cohorts for e in c.get("entries", [])
    )
    if corporate_action_bridge_total > 0:
        warnings.append("SUSPENSION_ACTION_BRIDGED_EVENTS")
    suspended_day_bridged_total = sum(
        int(e.get("suspended_day_bridge_count") or 0)
        for c in cohorts for e in c.get("entries", [])
    )
    if suspended_day_bridged_total > 0:
        warnings.append("SUSPENDED_DAY_COMPLETE_EVENTS_BRIDGED")
    exit_deferred_total = sum(
        1 for c in cohorts for e in c.get("entries", [])
        if int(e.get("exit_defer_days") or 0) > 0
    )
    max_exit_defer_days_observed = max(
        [int(e.get("exit_defer_days") or 0) for c in cohorts for e in c.get("entries", [])]
        or [0]
    )
    if exit_deferred_total > 0:
        warnings.append("EXIT_DEFERRED_ON_SUSPENSION")
    delisted_entries = sum(
        1 for c in cohorts for e in c.get("entries", [])
        if e.get("delisted_during_hold") is True
    )
    delist_unresolved_entries = sum(
        1 for c in cohorts for e in c.get("entries", [])
        if e.get("return_reason") == "delist_settlement_missing"
    )
    if delist_unresolved_entries > 0:
        warnings.append("DELIST_SETTLEMENT_UNRESOLVED_ENTRIES")
    if any(c["metrics"]["return_unprovable_ratio_AB"] > 0 for c in cohorts):
        warnings.append("SOME_RETURNS_UNPROVABLE")
    if supp_present:
        warnings.append("ANNUAL_METRIC_SUPPLEMENT_DERIVED_BAOSTOCK")
    staging_sources = getattr(data, "staging_sources", {}) or {}
    action_overlay = staging_sources.get("actions_official_overlay")
    if action_overlay:
        warnings.append("OFFICIAL_CNINFO_DIVIDEND_ACTION_OVERLAY")
    terminal_overlay = staging_sources.get("terminal_settlements")
    if terminal_overlay:
        warnings.append("TERMINAL_SETTLEMENT_OVERLAY")
    delisted_settled_entries = sum(
        1 for c in cohorts for e in c.get("entries", [])
        if e.get("delisted_during_hold") is True and e.get("settled") is True
    )
    terminal_extended_entries = [
        e for c in cohorts for e in c.get("entries", [])
        if e.get("exit_terminal_settlement") is True
    ]
    terminal_extended_total = len(terminal_extended_entries)
    fixed_exit_delisted_entries = sum(
        1 for c in cohorts for e in c.get("entries", [])
        if e.get("delisted_during_hold") is True and e.get("exit_terminal_settlement") is not True
    )
    fixed_exit_delisted_settled_entries = sum(
        1 for c in cohorts for e in c.get("entries", [])
        if e.get("delisted_during_hold") is True and e.get("settled") is True
        and e.get("exit_terminal_settlement") is not True
    )
    fixed_exit_delist_unresolved_entries = sum(
        1 for c in cohorts for e in c.get("entries", [])
        if e.get("return_reason") == "delist_settlement_missing"
        and e.get("exit_terminal_settlement") is not True
    )
    max_terminal_extension_holding_days = max(
        [int(e.get("terminal_extension_holding_days") or 0) for e in terminal_extended_entries]
        or [0]
    )
    if terminal_extended_total > 0:
        warnings.append("SUSPENDED_THROUGH_DELISTING_TERMINAL_SETTLEMENT")

    # Per-run provenance totals (aggregated from the per-stock entry sources).
    annual_source_totals: dict[str, int] = {}
    for c in cohorts:
        for classes in (c.get("annual_metric_value_source_counts") or {}).values():
            for cls, count in (classes or {}).items():
                annual_source_totals[str(cls)] = annual_source_totals.get(str(cls), 0) + int(count)

    wf_report = {
        "train_start": wf.get("train_start").isoformat() if wf and wf.get("train_start") else None,
        "train_end": wf.get("train_end").isoformat() if wf and wf.get("train_end") else None,
        "test_start": wf["test_start"].isoformat() if wf else None,
        "test_end": wf.get("test_end").isoformat() if wf and wf.get("test_end") else None,
        "rule_hash": current_rule_hash,
        "rule_selected_on": effective_selected_on.isoformat() if effective_selected_on else None,
        "rule_selection_evidence": rule_evidence,
        "rule_selection_declared": declared_selection,
        "selection_verified": selection_verified,
        "selection_evidence_reasons": selection_evidence_reasons,
        "oos_claimable": can_claim_oos,
        "role_rule": "in_sample: formation<=train_end AND all exit<test_start; oos: test_start<=formation<=test_end AND all exit<=test_end; else straddling/unassigned",
        "roles": {c["formation_date"]: c["sample_role"] for c in cohorts},
        "straddling_cohorts": [c["formation_date"] for c in straddling_rows],
    }
    payload: dict[str, Any] = {
        "mode": "research_ab",
        "formula_version": EVENT_STUDY_FORMULA_VERSION,
        "held_out": bool(wf is not None),
        "formation_dates": [d.isoformat() for d in dates],
        "holding_days": holding_days,
        "benchmark_id": benchmark_id,
        "good_outcome": good_spec,
        "rule": norm,
        "rule_hash": current_rule_hash,
        "rule_selected_on": effective_selected_on.isoformat() if effective_selected_on else None,
        "rule_selection": rule_evidence,
        "rule_selection_declared": declared_selection,
        "selection_verified": selection_verified,
        "selection_evidence_reasons": selection_evidence_reasons,
        "thresholds": {
            "min_A": min_A, "min_B": min_B, "max_u_ratio": max_u_ratio,
            "max_unprovable_ratio": max_unprovable_ratio,
            "hurdle": hurdle, "hurdle_basis": hurdle_basis,
        },
        "walk_forward": (
            {k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in wf.items()}
            if wf is not None else None
        ),
        "walk_forward_report": wf_report,
        "cohorts": cohorts,
        "aggregate": aggregate,
        "in_sample_summary": in_sample_summary,
        "oos_summary": oos_summary,
        "overall_verdict": overall_verdict,
        "reason_codes": overall_reasons,
        "warnings": warnings,
        "audit": {
            "lookahead_guard": True,
            "pit_only": True,
            # Legacy key: it only says "mode != L"; it is NOT a claim that no
            # cutoff-known revision / later year-end comparative was used.
            "latest_restated_used": False,
            "latest_restated_used_legacy_semantics": (
                "only distinguishes L mode; annual metrics may use cutoff-known "
                "revision and later year-end comparative fallback; see below"
            ),
            "annual_metric_value_policy": annual_policy,
            "annual_metric_value_source_totals": annual_source_totals,
            **({"annual_metric_supplement": supp_manifest} if supp_present else {}),
            **({"actions_official_overlay": action_overlay} if action_overlay else {}),
            "asof_cutoff": "formation_date 15:00 close",
            "entry_policy": (
                f"next_tradable_open_within_{entry_defer_days + 1}_day(s); "
                f"if T+1 suspended/missing -> next tradable open within "
                f"{entry_suspension_defer_days} trading days, capped by WF role boundary"
                if entry_suspension_defer_days > 0
                else f"next_tradable_open_within_{entry_defer_days + 1}_day(s)"
            ),
            "entry_suspension_defer_days": int(entry_suspension_defer_days),
            "exit_policy": (
                f"close_of_trading_day_{holding_days}_after_entry"
                if exit_policy == "fixed"
                else (
                    f"close_of_trading_day_{holding_days}_after_entry; "
                    f"if price_tail_missing -> next_tradable_bar within "
                    f"{exit_defer_max_days} trading days and role boundary; "
                    f"accept only if PROVABLE"
                )
            ),
            "exit_policy_mode": exit_policy,
            "exit_defer_max_days": int(exit_defer_max_days),
            "exit_deferred_total": exit_deferred_total,
            "max_exit_defer_days_observed": max_exit_defer_days_observed,
            "max_effective_holding_days_observed": max(
                holding_days + max_exit_defer_days_observed,
                max_terminal_extension_holding_days,
            ),
            "settle_suspended_through_delisting": bool(settle_suspended_through_delisting),
            "suspended_through_delisting_settlement_policy": (
                "opt-in narrow policy: only price_tail_missing at fixed exit, "
                "delisting_date > exit, no tradable bar from after exit through "
                "delisting date, terminal settled swap_merger with ratio>0/"
                "successor_price>0/cash_per_old_share=0, out_date within frozen "
                "WF role boundary; exit extended to out_date for terminal "
                "settlement (exit_date_original records the fixed exit); "
                "cash_offer/no_cash/missing terminal, tradable bar after exit "
                "and out_date<=exit are rejected; original delist classification "
                "still recorded via fixed_exit_delisted_entries"
            ),
            "suspended_through_delisting_settled_entries": terminal_extended_total,
            "fixed_exit_delisted_entries": fixed_exit_delisted_entries,
            "fixed_exit_delisted_settled_entries": fixed_exit_delisted_settled_entries,
            "fixed_exit_delist_settlement_unresolved_entries": fixed_exit_delist_unresolved_entries,
            "max_terminal_extension_holding_days_observed": max_terminal_extension_holding_days,
            "delist_classification_policy": (
                "delisted_during_hold iff delisting_date <= exit_date, OR "
                "(delisting_date is null and terminal exists and last_bar < exit_date); "
                "a future delisting_date with a suspended/missing exit bar is "
                "price_tail_missing (eligible for opt-in exit deferral), not a delist"
            ),
            "delisted_entries": delisted_entries,
            "delist_settlement_unresolved_entries": delist_unresolved_entries,
            "delisted_settlements_settled_entries": delisted_settled_entries,
            **({"terminal_settlements": terminal_overlay} if terminal_overlay else {}),
            "suspension_action_policy": suspension_action_policy,
            "bridge_suspended_day_events": bool(bridge_suspended_day_events),
            "corporate_action_bridge_total": corporate_action_bridge_total,
            "suspended_day_bridged_total": suspended_day_bridged_total,
            "rights_policy": rights_policy,
            "good_outcome_frozen": True,
            "require_limit_data": bool(require_limit_data),
            "rule_selection_verified": selection_verified,
            "oos_claimable": can_claim_oos,
            **(
                {
                    "pit_only": False,
                    "backtest_eligible": False,
                    "latest_restated_used": False,
                    "industry_scope_mode": UNCERTIFIED_INDUSTRY_SCOPE_MODE,
                }
                if industry_scope_relaxed else {}
            ),
            **(
                {
                    "transaction_costs_applied": True,
                    "transaction_costs_model_version": costs["model_version"],
                    "transaction_costs_good_outcome_basis": "net_return",
                }
                if costs is not None else {}
            ),
        },
    }
    if costs is not None:
        payload["costs"] = costs
    if industry_scope_relaxed:
        payload["uncertified_industry_scope"] = {
            "enabled": True,
            "mode": UNCERTIFIED_INDUSTRY_SCOPE_MODE,
            "industry_membership": (
                "as-of labels/financials at formation cutoff via available_at "
                "(uncertified; certified_only=False)"
            ),
            "panel_mode": "A",
            "pit_certified": False,
            "backtest_eligible": False,
            "latest_restated_used": False,
            "verdict_cap": "PARTIAL",
            "roll_forward_claim": False,
            "oos_claim": False,
            "alpha_claim": False,
            "warning": UNCERTIFIED_INDUSTRY_WARNING,
            "reason_code": UNCERTIFIED_INDUSTRY_REASON,
        }

    if run_ablation:
        base_conditions = norm["conditions"]
        ablated: list[dict[str, Any]] = []
        for idx, cond in enumerate(base_conditions):
            sub_rule = {
                "name": f"{norm['name']}__ablate_{idx}",
                "match": norm["match"],
                "eligible": dict(norm["eligible"]),
                "conditions": [c for j, c in enumerate(base_conditions) if j != idx],
            }
            if not sub_rule["conditions"]:
                ablated.append({
                    "removed_index": idx, "removed_field": cond["field"], "removed_condition": cond,
                    "verdict": "SKIPPED", "reason": "only_one_condition_remains_none",
                    "aggregate": None, "delta": None,
                })
                continue
            sub = run_event_study(
                data, rule=sub_rule, formation_dates=dates, holding_days=holding_days,
                benchmark_id=benchmark_id, good_outcome=good_spec,
                lookback_years=lookback_years, hurdle=hurdle, hurdle_basis=hurdle_basis,
                taxonomy=taxonomy, level=level, rights_policy=rights_policy,
                entry_defer_days=entry_defer_days, require_limit_data=require_limit_data,
                suspension_action_policy=suspension_action_policy,
                exit_policy=exit_policy,
                exit_defer_max_days=exit_defer_max_days,
                entry_suspension_defer_days=entry_suspension_defer_days,
                bridge_suspended_day_events=bridge_suspended_day_events,
                settle_suspended_through_delisting=settle_suspended_through_delisting,
                min_A=min_A, min_B=min_B, max_u_ratio=max_u_ratio,
                max_unprovable_ratio=max_unprovable_ratio,
                walk_forward=wf, rule_selected_on=None, rule_selection=None,
                run_ablation=False, include_entries=False,
                transaction_costs=costs,
                allow_uncertified_industry_scope=industry_scope_relaxed,
            )
            def _delta(key: str, sub_result: dict[str, Any] = sub) -> float | None:
                b, s = aggregate.get(key), sub_result["aggregate"].get(key)
                if b is not None and s is not None:
                    return s - b
                return None
            ablated.append({
                "removed_index": idx,
                "removed_field": cond["field"],
                "removed_condition": cond,
                "verdict": sub["overall_verdict"],
                "aggregate": sub["aggregate"],
                "oos_summary": sub["oos_summary"],
                "delta": {
                    "density_A_median": _delta("density_A_median"),
                    "lift_median": _delta("lift_median"),
                    "median_return_A_median": _delta("median_return_A_median"),
                },
                "reason_codes": sub["reason_codes"],
            })
        payload["ablation"] = {
            "baseline": {
                "density_A_median": aggregate["density_A_median"],
                "lift_median": aggregate["lift_median"],
                "median_return_A_median": aggregate["median_return_A_median"],
                "overall_verdict": overall_verdict,
            },
            "runs": ablated,
            "n_conditions": len(base_conditions),
        }
    return payload
