"""只做多、等权、现金账户的组合回测执行器（研究原型；不接正式库/撮合）。

约定（均冻结在 definition，回放/审计可见）：
- 形成日 T（收盘 15:00 信息截止）→ 下一交易日 E 开盘成交（严格 T+1；不自动延期）。
- 卖出先于买入；目标=形成日 A 组等权；不留目标时全部卖出（不可卖则继续持有并记录）。
- 可买：非停牌、非涨停封板（low >= up_limit）、涨跌停数据齐（缺→limit_data_missing）。
  可卖：非停牌、非跌停封板（high <= down_limit）、涨跌停数据齐。
- 整手 100 股（买入必须整手；卖出允许零股/零散股）；买入按可用现金（含费用）向下取整手。
- 费用：按 `fee_schedule` 生效日期表（默认研究表；交易日前无适用条目→抛 PolicyViolation）。
  佣金= max(notional*rate, min_commission)；印花税只在卖出；过户费双向；滑点单列（bps）。
- 成交额上限：max_participation_pct（默认 5% 的当日 volume；volume 缺失→不成交）。
- 公司行动（除权日 d，按 d 开盘前持仓即前一日收盘持仓）：
  现金分红入现金；送转新增股份（lot 记 acquired_on=d，T+1 当日不可卖）；
  配股默认 decline（不认购、无现金/新股）；subscribe 时现金足够才认购，不足记录并放弃。
- 退市：terminal 已核实→在最后价格日之后的交易日按结算对价转现金；未核实→**不强平**，
  按最后收盘盯市并保留持仓，标 delist_unsettled，verdict 不得 CERTIFIED。
- 每日 NAV = 现金 + Σ 持仓×当日原始收盘（无当日 bar 时用最后有效收盘并记 stale）。
- 基准：与组合同日历；首次执行开盘建基准仓（units=initial_cash/bench_open）；价格指数须显式标
  price_index，不冒充全收益。
"""

from __future__ import annotations

import bisect
import datetime as dt
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from app.core.backtest.contracts import (
    BacktestError,
    PolicyViolation,
    as_date,
)
from app.core.backtest.data import BacktestData
from app.core.backtest.event_study import (
    buy_block_reason,
    classify_universe,
    generate_formation_dates,
    sell_block_reason,
)
from app.core.backtest.fundamentals import (
    corporate_action_policy,
    interval_total_return,  # noqa: F401  (re-export convenience)
)
from app.core.backtest.metrics import compute_nav_metrics

#: 默认研究费用表（须 G0/根代理核源；历史费率可能需补充/修订；缺适用条目时不会默认 0）。
DEFAULT_FEE_SCHEDULE: tuple[dict[str, Any], ...] = (
    {
        # 2022-04-29 前：过户费 0.002% 双向；印花税卖出 0.1%；佣金 0.025% 最低 5 元
        "effective_from": None, "effective_to": "2022-04-28",
        "commission_rate": 0.00025, "min_commission": 5.0,
        "stamp_duty_sell": 0.001, "transfer_fee_rate": 0.00002,
    },
    {
        # 2022-04-29 起过户费降至 0.001%；印花税仍 0.1%
        "effective_from": "2022-04-29", "effective_to": "2023-08-27",
        "commission_rate": 0.00025, "min_commission": 5.0,
        "stamp_duty_sell": 0.001, "transfer_fee_rate": 0.00001,
    },
    {
        # 2023-08-28 起印花税减半至 0.05%
        "effective_from": "2023-08-28", "effective_to": None,
        "commission_rate": 0.00025, "min_commission": 5.0,
        "stamp_duty_sell": 0.0005, "transfer_fee_rate": 0.00001,
    },
)
PORTFOLIO_FORMULA_VERSION = "portfolio_engine_v1"


# ── 费用/可卖股份小工具（可独立单测）──────────────────────────────────
def _normalize_fee_schedule(schedule: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    raw = list(schedule) if schedule is not None else [dict(e) for e in DEFAULT_FEE_SCHEDULE]
    out: list[dict[str, Any]] = []
    for entry in raw:
        rec = dict(entry)
        rec["_from"] = as_date(rec.get("effective_from")) if rec.get("effective_from") else None
        rec["_to"] = as_date(rec.get("effective_to")) if rec.get("effective_to") else None
        rec["commission_rate"] = float(rec.get("commission_rate", 0.0))
        rec["min_commission"] = float(rec.get("min_commission", 0.0))
        rec["stamp_duty_sell"] = float(rec.get("stamp_duty_sell", 0.0))
        rec["transfer_fee_rate"] = float(rec.get("transfer_fee_rate", 0.0))
        out.append(rec)
    if not out:
        raise PolicyViolation("fee_schedule must not be empty")
    return out


def fee_for_trade(
    side: str, notional: float, day: dt.date, schedule: list[dict[str, Any]]
) -> dict[str, float]:
    """按生效日期取一条费用表；缺适用条目→PolicyViolation（不默认 0）。"""
    chosen: dict[str, Any] | None = None
    for entry in schedule:
        frm, to = entry.get("_from"), entry.get("_to")
        if (frm is None or day >= frm) and (to is None or day <= to):
            chosen = entry
            break
    if chosen is None:
        raise PolicyViolation(f"no fee_schedule entry applies to {day}; refusing to default fees to 0")
    commission = max(notional * chosen["commission_rate"], chosen["min_commission"])
    stamp = notional * chosen["stamp_duty_sell"] if side == "SELL" else 0.0
    transfer = notional * chosen["transfer_fee_rate"]
    return {
        "commission": commission,
        "stamp_duty": stamp,
        "transfer_fee": transfer,
        "total": commission + stamp + transfer,
    }


def sellable_shares(lots: list[dict[str, Any]], trade_date: dt.date) -> float:
    """T+1：只有 acquired_on < trade_date 的 lot 可卖。"""
    return float(sum(float(lot["shares"]) for lot in lots if lot["acquired_on"] < trade_date))


def _consume_lots(lots: list[dict[str, Any]], qty: float, trade_date: dt.date) -> None:
    """FIFO 消耗可卖批次；原地修改 lots。"""
    remaining = qty
    for lot in list(lots):
        if remaining <= 1e-12:
            break
        if lot["acquired_on"] >= trade_date:
            continue
        take = min(float(lot["shares"]), remaining)
        lot["shares"] = float(lot["shares"]) - take
        remaining -= take
        if lot["shares"] <= 1e-9:
            lots.remove(lot)
    if remaining > 1e-6:
        raise BacktestError(f"internal lot accounting error: could not consume {remaining} shares")


def _settlement_per_share(term: Any) -> tuple[float | None, str]:
    if term is None or term.settlement_status != "settled":
        return None, "unsettled"
    typ = term.settlement_type
    if typ == "cash_offer" and term.offer_price is not None and term.offer_price > 0:
        return float(term.offer_price), "cash_offer"
    if (
        typ == "swap_merger"
        and term.swap_ratio is not None
        and term.successor_price is not None
        and term.successor_price >= 0
    ):
        return float(term.swap_ratio * term.successor_price + (term.cash_per_old_share or 0.0)), "swap_merger"
    return None, "unsettled"


def _resolve_formation_dates(
    calendar: Any,
    formation_dates: Iterable[dt.date | str] | None,
    formation: Mapping[str, Any] | None,
    end_day: dt.date,
) -> list[dt.date]:
    fcfg = dict(formation or {})
    if formation_dates is not None:
        dates = [as_date(d) for d in formation_dates]
    elif fcfg.get("dates"):
        dates = [as_date(d) for d in fcfg["dates"]]
    elif fcfg.get("start") and fcfg.get("end"):
        dates = generate_formation_dates(
            calendar, fcfg["start"], fcfg["end"], str(fcfg.get("frequency", "annual"))
        )
    else:
        dates = []
    out = sorted({d for d in dates if d is not None and d in calendar and d <= end_day})
    return out


def run_portfolio(
    data: BacktestData,
    *,
    rule: Mapping[str, Any],
    formation: Mapping[str, Any] | None = None,
    formation_dates: Iterable[dt.date | str] | None = None,
    start_date: dt.date | str | None = None,
    end_date: dt.date | str | None = None,
    initial_cash: float = 1_000_000.0,
    benchmark_id: str = "000300",
    lookback_years: int = 5,
    hurdle: float = 0.10,
    hurdle_basis: str = "after_tax",
    taxonomy: str = "capco_association",
    level: str = "L1",
    rights_policy: str = "decline",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
    lot_size: int = 100,
    fee_schedule: Iterable[Mapping[str, Any]] | None = None,
    slippage_bps: float = 0.0,
    max_participation_pct: float | None = 0.05,
    require_limit_data: bool = True,
    max_u_ratio: float = 0.05,
    risk_free_rate: float = 0.0,
) -> dict[str, Any]:
    """运行只做多等权组合回测；返回可 JSON 序列化 payload。"""
    if rights_policy not in ("decline", "subscribe"):
        raise BacktestError(f"unknown rights_policy: {rights_policy!r}")
    if initial_cash <= 0:
        raise BacktestError("initial_cash must be positive")
    if lot_size <= 0:
        raise BacktestError("lot_size must be positive")
    if slippage_bps < 0:
        raise BacktestError("slippage_bps must be non-negative")
    if max_participation_pct is not None and not (0 < max_participation_pct <= 1):
        raise BacktestError("max_participation_pct must be in (0, 1] or None")
    schedule = _normalize_fee_schedule(fee_schedule)
    cal = data.calendar()
    start_day = as_date(start_date) if start_date is not None else cal.dates[0]
    end_day = as_date(end_date) if end_date is not None else cal.dates[-1]
    if start_day is None or end_day is None or start_day > end_day:
        raise BacktestError("invalid start_date/end_date")
    nav_days = cal.between(start_day, end_day)
    if not nav_days:
        raise BacktestError("no trading days in [start_date, end_date]")

    # ── 预计算按日行情/事件/基准 ──────────────────────────────────────
    bar_map: dict[str, dict[dt.date, Any]] = {}
    bar_dates: dict[str, list[dt.date]] = {}
    for sec in data.securities():
        bars = data.price_bars(sec.stock_code, end=end_day)
        bar_map[sec.stock_code] = {b.trade_date: b for b in bars}
        bar_dates[sec.stock_code] = [b.trade_date for b in bars]
    events_by_day: dict[str, dict[dt.date, list[Any]]] = defaultdict(lambda: defaultdict(list))
    for ev in data.corporate_actions():
        events_by_day[ev.stock_code][ev.event_date].append(ev)
    bench_pts = data.benchmark_points(benchmark_id, start=nav_days[0], end=nav_days[-1])
    bench_by_day = {p.trade_date: p for p in bench_pts}

    # ── 形成日 → 执行日与目标 ─────────────────────────────────────────
    formations = _resolve_formation_dates(cal, formation_dates, formation, end_day)
    exec_plans: dict[dt.date, dict[str, Any]] = {}
    rebalances: list[dict[str, Any]] = []
    skipped_formations: list[dict[str, Any]] = []
    for T in formations:
        if start_day > T:
            skipped_formations.append({"formation_date": T.isoformat(), "reason": "before_start_date"})
            continue
        try:
            E = cal.strictly_after(T)
        except BacktestError:
            skipped_formations.append({"formation_date": T.isoformat(), "reason": "no_next_trading_day"})
            continue
        if end_day < E:
            skipped_formations.append({"formation_date": T.isoformat(), "reason": "execution_after_end_date"})
            continue
        if E in exec_plans:
            raise BacktestError(f"two formations map to same execution date {E}; use explicit distinct formation dates")
        cls = classify_universe(
            data, T, rule=rule, taxonomy=taxonomy, level=level,
            lookback_years=lookback_years, hurdle=hurdle, hurdle_basis=hurdle_basis,
        )
        targets = sorted(e["stock_code"] for e in cls["entries"] if e["group"] == "A")
        counts = cls["counts"]
        eligible = counts["A"] + counts["B"] + counts["U"]
        plan = {
            "formation_date": T.isoformat(),
            "cutoff": cls["cutoff"],
            "execution_date": E.isoformat(),
            "targets": targets,
            "counts": counts,
            "u_ratio": (counts["U"] / eligible) if eligible else 0.0,
            "partition_ok": cls["partition_ok"],
            "status_gaps": list(cls.get("status_gaps", [])),
        }
        exec_plans[E] = plan
        rebalances.append(plan)

    # ── 状态 ──────────────────────────────────────────────────────────
    positions: dict[str, list[dict[str, Any]]] = {}  # code -> lots
    cash = float(initial_cash)
    trades: list[dict[str, Any]] = []
    unfilled_orders: list[dict[str, Any]] = []
    settlements: list[dict[str, Any]] = []
    corporate_action_log: list[dict[str, Any]] = []
    warnings: list[str] = []
    flags: list[str] = []
    cum_traded_notional = 0.0
    cum_cost = 0.0
    cum_trades = 0
    cum_unfilled = 0
    cum_settlements = 0
    stale_price_days = 0
    suspended_mark_days = 0
    missing_price_holdings: set[str] = set()
    nav_rows: list[dict[str, Any]] = []
    last_close: dict[str, float] = {}
    bench_start_day: dt.date | None = None
    for plan in rebalances:
        if plan["targets"] and bench_start_day is None:
            bench_start_day = as_date(plan["execution_date"])
    bench_units: float | None = None
    bench_basis: str | None = None
    bench_last_close: float | None = None
    if bench_pts:
        bench_basis = "total_return_index" if all(p.is_total_return for p in bench_pts) else "price_index"
    if bench_start_day is not None:
        p0 = bench_by_day.get(bench_start_day)
        if p0 is not None and p0.open is not None:
            bench_units = float(initial_cash) / float(p0.open)
            if not p0.is_total_return:
                warnings.append("PRICE_INDEX_ONLY_BENCHMARK")
        else:
            flags.append("benchmark_missing_at_start")
            warnings.append("BENCHMARK_MISSING_AT_START")

    def _last_bar_info(code: str, day: dt.date) -> tuple[dt.date | None, float | None]:
        dates = bar_dates.get(code, [])
        idx = bisect.bisect_left(dates, day) - 1
        if idx < 0:
            return None, None
        return dates[idx], float(bar_map[code][dates[idx]].close)

    def _price_at_open(code: str, day: dt.date) -> float | None:
        bar = bar_map.get(code, {}).get(day)
        if bar is not None:
            return float(bar.open)
        _, lc = _last_bar_info(code, day)
        return lc

    def _add_unfilled(day: dt.date, code: str, side: str, intended: float, reason: str, *, decision: str, intended_value: float | None = None) -> None:
        nonlocal cum_unfilled
        cum_unfilled += 1
        unfilled_orders.append({
            "trade_date": day.isoformat(), "stock_code": code, "side": side,
            "intended_shares": round(float(intended), 4),
            "intended_value": round(float(intended_value), 4) if intended_value is not None else None,
            "reason": reason, "decision_reason": decision,
        })

    def _execute_rebalance(E: dt.date, plan: dict[str, Any]) -> None:
        nonlocal cash, cum_traded_notional, cum_cost, cum_trades
        targets: list[str] = list(plan["targets"])
        target_set = set(targets)
        # 开盘估值（现金 + 持仓按开盘价/最后有效收盘）
        opening_value = cash
        for code, lots in positions.items():
            sh = float(sum(float(lot["shares"]) for lot in lots))
            px = _price_at_open(code, E)
            if px is None:
                px = last_close.get(code)
            if px is not None:
                opening_value += sh * px
        n_targets = len(targets)
        target_value = opening_value / n_targets if n_targets else 0.0

        # ① 卖出（先于买入）：非目标清仓 / 目标超配部分减仓；只卖 T+1 可卖批次
        for code in sorted(list(positions)):
            lots = positions.get(code)
            if not lots:
                positions.pop(code, None)
                continue
            bar = bar_map.get(code, {}).get(E)
            cur_total = float(sum(float(lot["shares"]) for lot in lots))
            if cur_total <= 1e-9:
                positions.pop(code, None)
                continue
            if code not in target_set:
                desired_total = 0.0
            else:
                if bar is None:
                    continue
                desired_total = float(math.floor(target_value / bar.open / lot_size) * lot_size)
            if desired_total >= cur_total - 1e-9:
                continue
            wanted_sell = cur_total - desired_total
            eligible = sellable_shares(lots, E)
            sell_qty = min(wanted_sell, eligible)
            if sell_qty <= 1e-9:
                if code not in target_set:
                    _add_unfilled(E, code, "SELL", wanted_sell, "t_plus_one", decision="rebalance_exit", intended_value=wanted_sell * (bar.open if bar else 0.0))
                continue
            if bar is None:
                _add_unfilled(E, code, "SELL", sell_qty, "missing_bar", decision="rebalance_exit" if code not in target_set else "rebalance_trim")
                continue
            blk = sell_block_reason(bar, require_limit_data=require_limit_data)
            if blk is not None:
                _add_unfilled(E, code, "SELL", sell_qty, blk, decision="rebalance_exit" if code not in target_set else "rebalance_trim", intended_value=sell_qty * bar.open)
                continue
            # 卖出流动性上限（与买入对称）：单日单票最多成交 volume*max_participation_pct；剩余记 liquidity
            liquidity_remainder = 0.0
            if max_participation_pct is not None:
                if bar.volume is None:
                    _add_unfilled(E, code, "SELL", sell_qty, "liquidity_volume_missing", decision="rebalance_exit" if code not in target_set else "rebalance_trim")
                    continue
                cap_shares = float(math.floor(float(bar.volume) * max_participation_pct))
                if cap_shares <= 1e-9:
                    _add_unfilled(E, code, "SELL", sell_qty, "liquidity", decision="rebalance_exit" if code not in target_set else "rebalance_trim", intended_value=sell_qty * bar.open)
                    continue
                if sell_qty > cap_shares:
                    liquidity_remainder = sell_qty - cap_shares
                    sell_qty = cap_shares
            intended_sell = sell_qty
            exec_px = float(bar.open) * (1.0 - slippage_bps / 10000.0)
            notional = sell_qty * exec_px
            fees = fee_for_trade("SELL", notional, E, schedule)
            slip_cost = sell_qty * (float(bar.open) - exec_px)
            cash += notional - fees["total"]
            _consume_lots(lots, sell_qty, E)
            if not lots:
                positions.pop(code, None)
            cum_traded_notional += notional
            cum_cost += fees["total"] + slip_cost
            cum_trades += 1
            trades.append({
                "trade_date": E.isoformat(), "stock_code": code, "side": "SELL",
                "decision_reason": "rebalance_exit" if code not in target_set else "rebalance_trim",
                "intended_shares": round(intended_sell, 4), "filled_shares": round(sell_qty, 4),
                "price_raw": float(bar.open), "exec_price": round(exec_px, 6),
                "slippage_cost": round(slip_cost, 4),
                **{k: round(v, 4) for k, v in fees.items()},
                "notional": round(notional, 4), "cash_delta": round(notional - fees["total"], 4),
                "acquisition_date_note": "FIFO lots acquired before trade_date only (T+1)",
                "evidence_ref": "daily_market:" + E.isoformat(),
            })
            if liquidity_remainder > 1e-9:
                _add_unfilled(
                    E, code, "SELL", liquidity_remainder, "liquidity",
                    decision="rebalance_exit" if code not in target_set else "rebalance_trim",
                    intended_value=liquidity_remainder * float(bar.open),
                )
            # T+1 当日新批次（如除权日送转股）不可卖 → 仅对未卖出的当日批次记 t_plus_one
            t1_remain = max(cur_total - eligible, 0.0)
            if code not in target_set and t1_remain > 1e-9:
                _add_unfilled(E, code, "SELL", t1_remain, "t_plus_one", decision="rebalance_exit", intended_value=t1_remain * float(bar.close))

        # ② 买入（目标等权缺口，整手，费用/现金/流动性约束）
        for code in targets:
            bar = bar_map.get(code, {}).get(E)
            cur_shares = float(sum(float(lot["shares"]) for lot in positions.get(code, [])))
            cur_px = float(bar.open) if bar is not None else _price_at_open(code, E)
            if bar is None:
                _add_unfilled(E, code, "BUY", 0.0, "missing_bar", decision="rebalance_entry")
                continue
            cur_value = cur_shares * cur_px if cur_px is not None else 0.0
            gap = target_value - cur_value
            if gap <= 1e-9:
                continue
            exec_px = float(bar.open) * (1.0 + slippage_bps / 10000.0)
            desired = float(math.floor(gap / (exec_px * lot_size)) * lot_size)
            if desired <= 0:
                _add_unfilled(E, code, "BUY", 0.0, "below_one_lot", decision="rebalance_entry", intended_value=gap)
                continue
            blk = buy_block_reason(bar, require_limit_data=require_limit_data)
            if blk is not None:
                _add_unfilled(E, code, "BUY", desired, blk, decision="rebalance_entry", intended_value=desired * exec_px)
                continue
            qty = desired
            liq_remainder = 0.0
            if max_participation_pct is not None:
                if bar.volume is None:
                    _add_unfilled(E, code, "BUY", desired, "liquidity_volume_missing", decision="rebalance_entry", intended_value=desired * exec_px)
                    continue
                cap_qty = float(math.floor(float(bar.volume) * max_participation_pct / lot_size) * lot_size)
                if cap_qty <= 0:
                    _add_unfilled(E, code, "BUY", desired, "liquidity", decision="rebalance_entry", intended_value=desired * exec_px)
                    continue
                if qty > cap_qty:
                    liq_remainder = qty - cap_qty
                    qty = cap_qty
            # 现金约束：费用后现金不得为负
            affordable = qty
            while affordable > 1e-9:
                notional_try = affordable * exec_px
                fees_try = fee_for_trade("BUY", notional_try, E, schedule)
                if notional_try + fees_try["total"] <= cash + 1e-9:
                    break
                affordable -= lot_size
            if affordable <= 1e-9:
                _add_unfilled(E, code, "BUY", qty, "cash", decision="rebalance_entry", intended_value=qty * exec_px)
                if liq_remainder > 1e-9:
                    _add_unfilled(E, code, "BUY", liq_remainder, "liquidity", decision="rebalance_entry", intended_value=liq_remainder * exec_px)
                continue
            if liq_remainder > 1e-9:
                _add_unfilled(E, code, "BUY", liq_remainder, "liquidity", decision="rebalance_entry", intended_value=liq_remainder * exec_px)
            if affordable < qty:
                _add_unfilled(E, code, "BUY", qty - affordable, "cash", decision="rebalance_entry", intended_value=(qty - affordable) * exec_px)
            qty = affordable
            notional = qty * exec_px
            fees = fee_for_trade("BUY", notional, E, schedule)
            slip_cost = qty * (exec_px - float(bar.open))
            cash -= notional + fees["total"]
            positions.setdefault(code, []).append({"shares": float(qty), "acquired_on": E})
            cum_traded_notional += notional
            cum_cost += fees["total"] + slip_cost
            cum_trades += 1
            trades.append({
                "trade_date": E.isoformat(), "stock_code": code, "side": "BUY",
                "decision_reason": "rebalance_entry",
                "intended_shares": round(desired, 4),
                "filled_shares": round(qty, 4),
                "price_raw": float(bar.open), "exec_price": round(exec_px, 6),
                "slippage_cost": round(slip_cost, 4),
                **{k: round(v, 4) for k, v in fees.items()},
                "notional": round(notional, 4), "cash_delta": round(-(notional + fees["total"]), 4),
                "acquisition_date": E.isoformat(),
                "evidence_ref": "daily_market:" + E.isoformat(),
            })

    # ── 逐日推进 ──────────────────────────────────────────────────────
    for d in nav_days:
        day_settlements = 0

        # 0) 退市结算/处置：有 terminal 且最后价已过、或 delisting_date 已到且今日无 bar
        for code in sorted(list(positions)):
            lots = positions[code]
            bar_today = bar_map.get(code, {}).get(d)
            sec = data.security(code)
            if bar_today is not None:
                continue
            last_bar_day, last_px = _last_bar_info(code, d)
            delist_candidate = False
            if sec is not None and sec.delisting_date is not None and d >= sec.delisting_date:
                delist_candidate = True
            if data.terminal(code) is not None:
                delist_candidate = True
            if delist_candidate:
                term = data.terminal(code)
                per_share, typ = _settlement_per_share(term)
                shares_total = float(sum(float(lot["shares"]) for lot in lots))
                if per_share is not None and per_share > 0:
                    proceeds = shares_total * per_share
                    cash += proceeds
                    positions.pop(code, None)
                    cum_settlements += 1
                    day_settlements += 1
                    settlements.append({
                        "trade_date": d.isoformat(), "stock_code": code,
                        "settlement_type": typ, "per_old_share": round(per_share, 6),
                        "shares": round(shares_total, 4), "cash_proceeds": round(proceeds, 4),
                        "price_last": last_px, "last_bar_date": last_bar_day.isoformat() if last_bar_day else None,
                        "evidence_ref": (term.evidence_id if term is not None else ""),
                        "policy": "settle_first_trading_day_after_last_price_when_verified",
                    })
                else:
                    flags.append("delist_unsettled")
                    # 不强平：保留持仓，按最后有效收盘盯市
        # 1) 公司行动（除权日 d；按 d 开盘前持仓 = 前一日收盘持仓）
        #    与 total_return 同一政策（corporate_action_policy）：partial/unresolved/quarantined/
        #    announcement_after_event 一律不入账；每条事件（应用或跳过）都记 status/flags/applied。
        for code in sorted(list(positions)):
            evs = events_by_day.get(code, {}).get(d, [])
            for ev in evs:
                lots = positions.get(code, [])
                if not lots:
                    continue
                entitled = float(sum(float(lot["shares"]) for lot in lots))
                event_base = {
                    "trade_date": d.isoformat(), "stock_code": code,
                    "event_date": ev.event_date.isoformat(), "status": str(ev.status),
                    "flags": list(ev.flags),
                    "announcement_date": ev.announcement_date.isoformat() if ev.announcement_date else None,
                    "entitled_shares": round(entitled, 4),
                }
                # 公告日晚于除权日 → 除权时未知，不得入账（判 PARTIAL）
                if ev.announcement_date is not None and ev.announcement_date > ev.event_date:
                    flags.append("announcement_after_event")
                    corporate_action_log.append({
                        **event_base, "type": "corporate_action_skipped", "applied": False,
                        "reason": "announcement_after_event",
                    })
                    continue
                if str(ev.status) == "quarantined":
                    corporate_action_log.append({
                        **event_base, "type": "corporate_action_skipped", "applied": False,
                        "reason": "event_quarantined",
                    })
                    continue
                policy = corporate_action_policy(
                    ev, rights_policy=rights_policy,
                    share_event_policy=share_event_policy, conflict_policy=conflict_policy,
                )
                if not policy["apply"]:
                    flags.append(
                        "corporate_action_partial_event" if policy["partial"]
                        else "corporate_action_unresolved_event"
                    )
                    corporate_action_log.append({
                        **event_base, "type": "corporate_action_skipped", "applied": False,
                        "reason": policy["reason"], "policy_flags": list(policy["flags"]),
                        "policy_status": policy["status"],
                        "excluded_share_units": round(float(policy["excluded_share_units"]), 6),
                    })
                    continue
                policy_flags = list(policy["flags"])
                if policy["ignorable_decline_rights_price"]:
                    policy_flags.append("rights_price_missing_ignored_under_decline")
                if ev.announcement_date is None:
                    policy_flags.append("announcement_date_missing")
                applied_base = {
                    **event_base, "applied": True, "type": None,
                    "flags": policy_flags, "policy_flags": list(policy["flags"]),
                    "policy_status": policy["status"],
                }
                cash_per = float(policy["cash"])
                bonus = float(policy["bonus"])
                transfer = float(policy["transfer"])
                rights_ratio = float(policy["rights_ratio"])
                rights_price = float(policy["rights_price"])
                acted = False
                if cash_per > 0:
                    acted = True
                    div_cash = entitled * cash_per
                    cash += div_cash
                    corporate_action_log.append({
                        **applied_base, "type": "cash_dividend",
                        "cash_per_share": cash_per, "cash": round(div_cash, 4),
                        "cash_date_basis": "ex_date", "tax_basis": "pre_tax_dividend",
                    })
                add_shares = entitled * (bonus + transfer)
                if add_shares > 1e-12:
                    acted = True
                    positions[code].append({"shares": float(add_shares), "acquired_on": d})
                    corporate_action_log.append({
                        **applied_base, "type": "bonus_or_transfer",
                        "bonus_per_share": bonus, "transfer_per_share": transfer,
                        "new_shares": round(add_shares, 4), "acquired_on": d.isoformat(),
                    })
                if policy["has_rights"]:
                    acted = True
                    if rights_policy == "subscribe" and policy["exercised"]:
                        cost = entitled * rights_ratio * rights_price
                        new_sh = entitled * rights_ratio
                        if cash + 1e-9 >= cost:
                            cash -= cost
                            positions[code].append({"shares": float(new_sh), "acquired_on": d})
                            corporate_action_log.append({
                                **applied_base, "type": "rights_subscribed",
                                "new_shares": round(new_sh, 4), "cash_paid": round(cost, 4),
                                "rights_price": rights_price,
                            })
                        else:
                            warnings.append("RIGHTS_DECLINED_INSUFFICIENT_CASH")
                            flags.append("rights_unexercised_insufficient_cash")
                            corporate_action_log.append({
                                **applied_base, "type": "rights_lapsed_insufficient_cash",
                                "rights_ratio": rights_ratio,
                            })
                    else:
                        corporate_action_log.append({
                            **applied_base, "type": "rights_declined",
                            "rights_ratio": float(policy["event_rights_ratio"]), "policy": rights_policy,
                        })
                if not acted:
                    corporate_action_log.append({
                        **applied_base, "type": "corporate_action_noop",
                    })
        # 2) 调仓
        plan = exec_plans.get(d)
        if plan is not None:
            _execute_rebalance(d, plan)
        # 3) 收盘盯市 + 基准
        holdings_value = 0.0
        pos_snapshot: dict[str, Any] = {}
        stale_today: list[str] = []
        suspended_today: list[str] = []
        for code in sorted(positions):
            lots = positions[code]
            shares = float(sum(float(lot["shares"]) for lot in lots))
            if shares <= 1e-12:
                continue
            bar = bar_map.get(code, {}).get(d)
            if bar is not None:
                mark = float(bar.close)
                last_close[code] = mark
                is_suspended_today = not bar.tradable
            else:
                mark = last_close.get(code)
                is_suspended_today = False
                if mark is None:
                    _, mark = _last_bar_info(code, d)
                    if mark is not None:
                        last_close[code] = float(mark)
                if mark is None:
                    flags.append("missing_price_for_holding")
                    missing_price_holdings.add(code)
                    continue
                stale_today.append(code)
            if is_suspended_today:
                suspended_today.append(code)
            value = shares * mark
            holdings_value += value
            pos_snapshot[code] = {
                "shares": round(shares, 4), "close": round(float(mark), 6),
                "value": round(value, 4), "stale": code in stale_today,
                "suspended": is_suspended_today,
            }
        stale_price_days += len(stale_today)
        suspended_mark_days += len(suspended_today)
        nav = cash + holdings_value
        # 基准净值（初始现金为基准 1.0 规模；首次执行开盘建仓）
        if bench_start_day is None or d < bench_start_day:
            benchmark_nav = float(initial_cash)
        elif bench_units is None:
            benchmark_nav = None
        else:
            pt = bench_by_day.get(d)
            if pt is not None:
                bench_last_close = float(pt.close)
                benchmark_nav = bench_units * bench_last_close
            elif bench_last_close is not None:
                benchmark_nav = bench_units * bench_last_close
                flags.append("benchmark_stale")
            else:
                benchmark_nav = None
                flags.append("benchmark_missing")
        nav_rows.append({
            "trade_date": d.isoformat(),
            "cash": round(cash, 4),
            "holdings_value": round(holdings_value, 4),
            "nav": round(nav, 4),
            "benchmark_nav": round(benchmark_nav, 4) if benchmark_nav is not None else None,
            "positions": pos_snapshot,
            "n_positions": len(pos_snapshot),
            "stale_positions": stale_today,
            "suspended_positions": suspended_today,
            "turnover_ratio": 0.0,
            "cost": 0.0,
            "n_trades": 0,
            "n_settlements": day_settlements,
            "_cum_traded_notional": round(cum_traded_notional, 4),
            "_cum_trades": cum_trades,
            "_cum_unfilled": cum_unfilled,
            "_cum_settlements": cum_settlements,
            "missing_price_flags": sorted(missing_price_holdings),
        })

    # 逐日换手/成本/成交数：由已发生的 trades 按日汇总（保证与逐笔轨迹可对账）
    daily_cost: dict[str, float] = defaultdict(float)
    daily_notional: dict[str, float] = defaultdict(float)
    daily_trade_count: dict[str, int] = defaultdict(int)
    for tr in trades:
        day_key = tr["trade_date"]
        daily_cost[day_key] += float(tr["slippage_cost"]) + float(tr["commission"]) + float(tr["stamp_duty"]) + float(tr["transfer_fee"])
        daily_notional[day_key] += float(tr["notional"])
        daily_trade_count[day_key] += 1
    prev_day_nav = float(initial_cash)
    for row in nav_rows:
        row["cost"] = round(daily_cost.get(row["trade_date"], 0.0), 4)
        row["n_trades"] = daily_trade_count.get(row["trade_date"], 0)
        row["turnover_ratio"] = round(daily_notional.get(row["trade_date"], 0.0) / prev_day_nav, 8) if prev_day_nav > 0 else 0.0
        row["nav"] = round(row["nav"], 4)
        prev_day_nav = float(row["nav"])

    metrics = compute_nav_metrics(
        nav_rows, initial_cash=float(initial_cash), benchmark_basis=bench_basis,
        risk_free_rate=risk_free_rate,
    )

    final_positions = {code: round(sum(float(lot["shares"]) for lot in lots), 4) for code, lots in positions.items() if lots}
    unsettled_positions: list[str] = []
    for code in final_positions:
        term = data.terminal(code)
        sec = data.security(code)
        per_share, _ = _settlement_per_share(term)
        delisted_done = sec is not None and sec.delisting_date is not None and nav_days[-1] >= sec.delisting_date
        if per_share is None and (delisted_done or term is not None):
            unsettled_positions.append(code)
    if unsettled_positions:
        flags.append("delist_unsettled")
        warnings.append("UNSETTLED_DELISTING_POSITIONS_MARKED_NOT_FORCED_SOLD")
    if any(p["partition_ok"] is False for p in rebalances):
        flags.append("partition_mismatch")
    if any(p["u_ratio"] > max_u_ratio for p in rebalances):
        flags.append("u_ratio_above_threshold")
        warnings.append("U_RATIO_ABOVE_THRESHOLD")
    # 状态数据缺失 → 不能宣称已执行 ST/停牌约束（classify 已把资格未知者放 U；这里登记 not CERTIFIED）
    status_gaps_all = sorted({g for p in rebalances for g in p.get("status_gaps", [])})
    for gap in status_gaps_all:
        flags.append(gap)
        warnings.append(gap)
    if "missing_price_for_holding" in flags or missing_price_holdings:
        flags.append("missing_price_for_holding")
        warnings.append("MISSING_PRICE_FOR_HOLDING_MARKED_STALE")
    if "benchmark_stale" in flags or "benchmark_missing" in flags or "benchmark_missing_at_start" in flags:
        warnings.append("BENCHMARK_COVERAGE_INCOMPLETE")
    if bench_basis == "price_index":
        flags.append("price_index_only_benchmark")
        warnings.extend(["PRICE_INDEX_ONLY_BENCHMARK", "NOT_TOTAL_RETURN_COMPARABLE"])
    elif bench_basis is None:
        flags.append("benchmark_missing")
        warnings.append("BENCHMARK_COVERAGE_INCOMPLETE")
    if not require_limit_data:
        flags.append("limit_data_not_required")
        warnings.append("LIMIT_DATA_NOT_REQUIRED")
    if max_participation_pct is None:
        warnings.append("UNCONSTRAINED_LIQUIDITY")
    announcement_missing_n = sum(
        1 for e in corporate_action_log if "announcement_date_missing" in (e.get("flags") or [])
    )
    if announcement_missing_n:
        warnings.append("ACTION_ANNOUNCEMENT_DATE_MISSING")
    if any(e.get("applied") is False and e.get("reason") == "announcement_after_event" for e in corporate_action_log):
        flags.append("announcement_after_event")
        warnings.append("ANNOUNCEMENT_AFTER_EVENT_NO_ACCRUAL")
    if not rebalances or not any(tr for tr in trades) and not any(s for s in settlements):
        flags.append("no_execution")

    reason_codes = sorted(set(flags))
    fail_reasons = {"partition_mismatch", "no_execution", "missing_price_for_holding"}
    partial_reasons = {
        "delist_unsettled", "u_ratio_above_threshold", "benchmark_stale",
        "benchmark_missing", "benchmark_missing_at_start", "rights_unresolved",
        "rights_unexercised_insufficient_cash", "corporate_action_partial_event",
        "corporate_action_unresolved_event", "announcement_after_event",
        "st_status_unavailable", "suspend_status_unavailable",
        "price_index_only_benchmark", "limit_data_not_required",
    }
    if fail_reasons & set(reason_codes):
        verdict = "FAIL"
    elif partial_reasons & set(reason_codes):
        verdict = "PARTIAL"
    else:
        verdict = "CERTIFIED"
    if metrics.get("benchmark_price_index_only"):
        warnings.extend(["PRICE_INDEX_ONLY_BENCHMARK", "NOT_TOTAL_RETURN_COMPARABLE"])
    # claim gate：长期回测资格必须 verdict==CERTIFIED + 全收益基准 + 实际成交调仓≥3 +
    # 无 partial/未成交阻塞（非 below_one_lot）+ 无未结算退市。
    executed_rebalance_days = {t["trade_date"] for t in trades}
    blocking_unfilled = [u for u in unfilled_orders if u["reason"] != "below_one_lot"]
    long_term_claim_eligible = bool(
        verdict == "CERTIFIED"
        and bench_basis == "total_return_index"
        and len(nav_rows) >= 756
        and len(executed_rebalance_days) >= 3
        and not blocking_unfilled
        and not unsettled_positions
        and not status_gaps_all
    )
    long_term_blockers: list[str] = []
    if verdict != "CERTIFIED":
        long_term_blockers.append(f"verdict={verdict}")
    if bench_basis != "total_return_index":
        long_term_blockers.append(f"benchmark_basis={bench_basis}")
    if len(nav_rows) < 756:
        long_term_blockers.append("nav_days<756")
    if len(executed_rebalance_days) < 3:
        long_term_blockers.append("executed_rebalance_days<3")
    if blocking_unfilled:
        long_term_blockers.append("blocking_unfilled_orders")
    if unsettled_positions:
        long_term_blockers.append("unsettled_delisting")
    if status_gaps_all:
        long_term_blockers.append("status_gaps")

    payload = {
        "mode": "portfolio",
        "formula_version": PORTFOLIO_FORMULA_VERSION,
        "initial_cash": float(initial_cash),
        "start_date": nav_days[0].isoformat(),
        "end_date": nav_days[-1].isoformat(),
        "benchmark_id": benchmark_id,
        "benchmark_basis": bench_basis,
        "benchmark_basis_note": (
            "price_index" if bench_basis == "price_index"
            else "total_return_index" if bench_basis == "total_return_index" else "unavailable"
        ),
        "rule": rule,
        "rebalances": rebalances,
        "skipped_formations": skipped_formations,
        "trades": trades,
        "unfilled_orders": unfilled_orders,
        "settlements": settlements,
        "corporate_action_log": corporate_action_log,
        "nav": nav_rows,
        "metrics": metrics,
        "counts": {
            "rebalances_executed": len(rebalances),
            "trades": len(trades),
            "buys": sum(1 for t in trades if t["side"] == "BUY"),
            "sells": sum(1 for t in trades if t["side"] == "SELL"),
            "unfilled_orders": len(unfilled_orders),
            "settlements": len(settlements),
            "corporate_action_log": len(corporate_action_log),
            "corporate_action_applied": sum(1 for e in corporate_action_log if e.get("applied") is True),
            "corporate_action_skipped": sum(1 for e in corporate_action_log if e.get("applied") is False),
            "announcement_date_missing_events": announcement_missing_n,
            "stale_price_days": stale_price_days,
            "suspended_mark_days": suspended_mark_days,
            "unsettled_delisting_positions": len(unsettled_positions),
            "final_positions": len(final_positions),
        },
        "unfilled_reasons": dict(sorted(Counter(u["reason"] for u in unfilled_orders).items())),
        "unsettled_delisting_positions": sorted(unsettled_positions),
        "final_positions": final_positions,
        "long_term_claim_eligible": long_term_claim_eligible,
        "long_term_blockers": long_term_blockers,
        "status_gaps": status_gaps_all,
        "verdict": verdict,
        "reason_codes": reason_codes,
        "warnings": sorted(set(warnings)),
        "policies": {
            "execution": "T+1 next trading day open (strict; unfilled orders are not deferred and are recorded)",
            "sell_before_buy": True,
            "lot_size": lot_size,
            "slippage_bps": slippage_bps,
            "max_participation_pct": max_participation_pct,
            "liquidity_cap": "none (UNCONSTRAINED_LIQUIDITY)" if max_participation_pct is None else "symmetric buy/sell volume participation cap",
            "rights_policy": rights_policy,
            "share_event_policy": share_event_policy,
            "conflict_policy": conflict_policy,
            "corporate_action_policy_source": "app.core.total_return.event_return_factor (single source)",
            "corporate_action_partial_policy": "partial/unresolved/quarantined/announcement_after_event events are NOT accrued to NAV; logged with status/flags/applied",
            "dividend_cash_date_basis": "ex_date",
            "dividend_tax_basis": "pre_tax_dividend",
            "dividend_reinvestment": False,
            "delisting_policy": "settle when verified; never force-sell unsettled; mark last close",
            "require_limit_data": bool(require_limit_data),
            "fee_schedule": [
                {k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in e.items() if not k.startswith("_")}
                for e in schedule
            ],
            "fee_schedule_assumption": "default_research_schedule_v2" if fee_schedule is None else "caller_supplied",
            "benchmark_start": "first execution day with non-empty targets; units=initial_cash/bench_open",
            "benchmark_price_index_only": bench_basis == "price_index",
            "long_term_claim_gate": (
                "verdict==CERTIFIED AND benchmark_basis==total_return_index AND nav_days>=756 AND "
                "executed_rebalance_days>=3 AND no unfilled reason other than below_one_lot AND no unsettled delisting"
            ),
        },
        "audit": {
            "lookahead_guard": True,
            "pit_only": True,
            "latest_restated_used": False,
            "signal_cutoff": "formation_date 15:00 close",
            "execution_price": "next_trading_day raw_open (+/- slippage bps)",
            "raw_prices_only": True,
            "qfq_used": False,
            "require_limit_data": bool(require_limit_data),
            "corporate_action_policy_source": "app.core.total_return.event_return_factor",
            "long_term_claim_gate_applied": True,
        },
    }
    return payload
