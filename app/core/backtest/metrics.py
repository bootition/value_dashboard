"""组合净值/基准/风险指标（纯函数，公式版本化）。

公式（backtest_metrics_v1）：
- 累计收益 = final_nav / initial_cash - 1
- 年化 = (final/initial)^(252/n_days) - 1（n_days = 净值行数；不足 1 年不年化外推而是如实给 annualized 并报告 n_days）
- 日收益 r_t = nav_t/nav_{t-1} - 1（首日 prev=initial_cash）
- 年化波动 = stdev(r, ddof=1) * sqrt(252)
- Sharpe = (mean(r) * 252 - rf) / 年化波动；rf 默认 0（披露）
- 最大回撤 = min(nav_t / 历史峰值 - 1)（负数；0 表示无回撤）
- Calmar = 年化 / |最大回撤|
- 基准：同区间、同币种；价格指数须标 benchmark_basis=price_index（PRICE_INDEX_ONLY）
- 超额：excess_cumulative = 组合累计 - 基准累计；年化超额 = 组合年化 - 基准年化
- 跟踪误差 = stdev(active daily, ddof=1) * sqrt(252)；信息比率 = mean(active)*252 / 跟踪误差
- 换手 = Σ 每日 trade_notional/前一日 nav；成本拖累 = Σ成本 / 平均nav
"""

from __future__ import annotations

import math
from typing import Any

from app.core.backtest.contracts import NAV_METRICS_FORMULA_VERSION, mean, stdev


def _daily_returns(values: list[float], *, prev0: float) -> list[float]:
    out: list[float] = []
    prev = prev0
    for v in values:
        if prev > 0:
            out.append(v / prev - 1.0)
        prev = v
    return out


def _max_drawdown(nav: list[float], *, initial: float | None = None) -> float | None:
    """最大回撤从 initial（初始资金）与首日净值的较大者起算，首日费用/滑点跌幅不被漏掉。"""
    if not nav:
        return None
    peak = max(nav[0], float(initial)) if initial is not None else nav[0]
    mdd = 0.0
    for v in nav:
        peak = max(peak, v)
        if peak > 0:
            mdd = min(mdd, v / peak - 1.0)
    return mdd


def compute_nav_metrics(
    nav_rows: list[dict[str, Any]],
    *,
    initial_cash: float,
    benchmark_basis: str | None = None,
    risk_free_rate: float = 0.0,
) -> dict[str, Any]:
    """由每日净值行计算组合/基准/超额/成本指标。"""
    if not nav_rows:
        return {
            "formula_version": NAV_METRICS_FORMULA_VERSION,
            "n_days": 0,
            "status": "no_nav",
        }
    nav = [float(r["nav"]) for r in nav_rows]
    n_days = len(nav)
    final = nav[-1]
    cumulative = final / initial_cash - 1.0 if initial_cash > 0 else None
    years = n_days / 252.0
    annualized = (final / initial_cash) ** (1.0 / years) - 1.0 if initial_cash > 0 and final > 0 and years > 0 else None
    rets = _daily_returns(nav, prev0=float(initial_cash))
    vol = stdev(rets, ddof=1)
    annual_vol = vol * math.sqrt(252.0) if vol is not None else None
    sharpe = ((mean(rets) * 252.0 - risk_free_rate) / annual_vol) if annual_vol not in (None, 0.0) else None
    mdd = _max_drawdown(nav, initial=initial_cash)
    calmar = (annualized / abs(mdd)) if annualized is not None and mdd not in (None, 0.0) else None

    bench_vals = [r.get("benchmark_nav") for r in nav_rows]
    bench_available = all(v is not None for v in bench_vals) and benchmark_basis is not None
    is_total_return_benchmark = benchmark_basis == "total_return_index"
    bench_metrics: dict[str, Any] = {
        "benchmark_nav_start": float(bench_vals[0]) if bench_vals and bench_vals[0] is not None else None,
        "benchmark_nav_end": float(bench_vals[-1]) if bench_vals and bench_vals[-1] is not None else None,
        "benchmark_cumulative_return": None,
        "benchmark_annualized_return": None,
        "benchmark_max_drawdown": None,
        "benchmark_basis": benchmark_basis,
        "benchmark_price_index_only": benchmark_basis == "price_index" if benchmark_basis else None,
        "excess_comparable": False,
        "excess_cumulative_return": None,
        "excess_annualized_return": None,
        "tracking_error": None,
        "information_ratio": None,
    }
    if bench_available:
        b = [float(v) for v in bench_vals]
        bcum = b[-1] / initial_cash - 1.0 if initial_cash > 0 else None
        bann = (b[-1] / initial_cash) ** (1.0 / years) - 1.0 if initial_cash > 0 and years > 0 else None
        bret = _daily_returns(b, prev0=float(initial_cash))
        bvol = stdev(bret, ddof=1)
        bench_metrics.update({
            "benchmark_cumulative_return": bcum,
            "benchmark_annualized_return": bann,
            "benchmark_max_drawdown": _max_drawdown(b, initial=initial_cash),
            "benchmark_volatility": bvol * math.sqrt(252.0) if bvol is not None else None,
        })
        # 只有全收益基准才可计算"超额/跟踪误差/信息比率"；价格指数只给价格指数自身涨跌，
        # 不输出未限定的 excess/IR（避免把价格指数差称 TR 超额）。
        if is_total_return_benchmark:
            active = [a - c for a, c in zip(rets, bret, strict=True)]
            te = stdev(active, ddof=1)
            te = te * math.sqrt(252.0) if te is not None else None
            bench_metrics.update({
                "excess_comparable": True,
                "excess_cumulative_return": (cumulative - bcum) if cumulative is not None and bcum is not None else None,
                "excess_annualized_return": (annualized - bann) if annualized is not None and bann is not None else None,
                "tracking_error": te,
                "information_ratio": (mean(active) * 252.0 / te) if te not in (None, 0.0) else None,
            })
        else:
            bench_metrics["benchmark_note"] = (
                "PRICE_INDEX_ONLY: benchmark is a price index, not total-return; "
                "excess return / tracking error / information ratio are intentionally null (NOT_TOTAL_RETURN_COMPARABLE)"
            )

    turnover_sum = 0.0
    cost_sum = 0.0
    for r in nav_rows:
        turnover_sum += float(r.get("turnover_ratio") or 0.0)
        cost_sum += float(r.get("cost") or 0.0)
    avg_nav = mean(nav)
    cost_drag = (cost_sum / avg_nav) if avg_nav not in (None, 0.0) else None
    return {
        "formula_version": NAV_METRICS_FORMULA_VERSION,
        "n_days": n_days,
        "years": years,
        "initial_cash": initial_cash,
        "final_nav": final,
        "cumulative_return": cumulative,
        "annualized_return": annualized,
        "daily_return_mean": mean(rets),
        "annualized_volatility": annual_vol,
        "sharpe": sharpe,
        "risk_free_rate": risk_free_rate,
        "max_drawdown": mdd,
        "calmar": calmar,
        "total_turnover_ratio": turnover_sum,
        "total_turnover_notional": float(nav_rows[-1].get("_cum_traded_notional") or 0.0),
        "total_cost": cost_sum,
        "cost_drag": cost_drag,
        "cost_drag_of_initial_cash": (cost_sum / initial_cash) if initial_cash > 0 else None,
        "annualized_cost_drag": (cost_drag * 252.0 / n_days) if cost_drag is not None and n_days else None,
        "n_trades": int(nav_rows[-1].get("_cum_trades") or 0),
        "n_unfilled_orders": int(nav_rows[-1].get("_cum_unfilled") or 0),
        "n_settlements": int(nav_rows[-1].get("_cum_settlements") or 0),
        **bench_metrics,
        "warnings": (
            ["PRICE_INDEX_ONLY_BENCHMARK", "NOT_TOTAL_RETURN_COMPARABLE"]
            if benchmark_basis == "price_index" else []
        ),
        "notes": {
            "benchmark_alignment": "benchmark_nav normalized to 1.0 at first execution open; pre-investment flat",
            "risk_free": "rf=0 research convention unless explicitly passed",
            "turnover": "sum of daily traded notional / prior-day nav",
        },
    }
