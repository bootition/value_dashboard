"""构建 A 股可核验总收益基准 staging（官方 CSI 全收益指数 + ETF 全收益代理）。

实测结论（2026-12-18）：
- **官方 TR 可得**：中证指数官网 API（akshare ``stock_zh_index_hist_csindex``）直接返回
  全收益指数日线（仅收盘，开高低为 NaN），实测代码经返回的 ``指数中文全称`` 核实：
  H00300 沪深300全收益指数、H00905 中证小盘500全收益指数、H00852 中证1000全收益指数、
  H00016 上证50全收益指数；覆盖 2004-12-31/2004-01-01..2026-12-17（约 5.3k 行）。
  创业板指属深交所/国证，CSI API 查 399006/H399006 为 0 行 → **无官方 CSI TR**。
- 官方 TR 接口 `开盘` 仅 H00300 在 2021-09-10..2023-02-17 有 345 行、其余全 NaN；
  portfolio 长期基准需要 ``open``（benchmark units = initial_cash / p0.open），故 staging 的
  ``open`` 用**价格指数 open × 前一日 TR/价格指数 close 比**推导（`open_source=derived_price_open`）；
  同时在有 CSI open 的行做对照；不把推导 open 说成官方 open。
- **ETF 全收益代理**（仅作 399006 的主基准与其余指数的对照/回退，标 ``is_proxy=True``）：
  510300(沪深300)、510500(中证500)、510050(上证50)、159915(创业板指)、512100(中证1000)。
  Raw 日线用 **Sina ``fund_etf_hist_sina``**（从各 ETF 上市日起、到 2026-12-17，含 OHLC；
  510300 2012-05-28、510050 2005-02-23、159915 2011-12-09、510500 2013 起、512100 2016-09-29 起）；
  现金分红用 **Sina ``fund_etf_dividend_sina`` 累计分红差分**（比 Yahoo events 更全：510300 含 2012-12-18、
  510050 含 2006–2012 早期与 2026-12-02）；拆股用 Yahoo events（仅 510500 2022-08-26 1.145397:1）；
  Yahoo raw/events 作交叉校验（Yahoo raw 起始更晚/含 pre-list 行、最新只到 2026-12-16）。
  自建 TR：事件日 ``F = (m * P_ex + D) / P_prev``（m=拆股乘数，D=每股现金），非事件日 ``P_t/P_{t-1}``；
  TR 指数以首日 1000 为基；``open_tr = open_raw * nav_prev / close_raw_prev``。
  费用/跟踪误差已内含于 ETF 价格与分红，未另加交易费；**也不外加指数股息**。
- 与价格指数对比 tracking：官方 TR 相对价格指数的年化差≈股息率；ETF proxy 相对价格指数差≈股息率−费用−跟踪；
  对 4 个有官方 TR 的指数，ETF proxy 与官方 TR 的差即代理误差；输出 tracking_summary/yearly。

只读正式库/已有 staging，不修改；仅写 ``benchmark-tr-staging/`` 与本脚本/测试。
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

BASE = _REPO_ROOT / ".planning" / "2026-12-17-backtest-completion"
PRICE_INDEX_PATH = BASE / "industry-benchmark-staging" / "benchmark_price_daily.parquet"
OUT_DIR = BASE / "benchmark-tr-staging"
RAW_DIR = OUT_DIR / "raw"

#: 官方全收益指数：target(基准 index_code) ← CSI TR code。代码/名称由 API 返回的“指数中文全称”逐只核实。
OFFICIAL_TR: list[dict[str, str]] = [
    {"target": "000300", "official": "H00300", "name": "沪深300", "official_name": "沪深300全收益指数"},
    {"target": "000905", "official": "H00905", "name": "中证500", "official_name": "中证小盘500全收益指数"},
    {"target": "000852", "official": "H00852", "name": "中证1000", "official_name": "中证1000全收益指数"},
    {"target": "000016", "official": "H00016", "name": "上证50", "official_name": "上证50全收益指数"},
]
#: ETF 代理：symbol → target 基准。Sina 代码 = sh/sz + 数字；Yahoo 代码 = 数字.SS/.SZ。
ETF_PROXIES: list[dict[str, str]] = [
    {"symbol": "510300.SS", "sina": "sh510300", "target": "000300", "name": "沪深300", "etf_name": "华泰柏瑞沪深300ETF"},
    {"symbol": "510500.SS", "sina": "sh510500", "target": "000905", "name": "中证500", "etf_name": "南方中证500ETF"},
    {"symbol": "510050.SS", "sina": "sh510050", "target": "000016", "name": "上证50", "etf_name": "华夏上证50ETF"},
    {"symbol": "159915.SZ", "sina": "sz159915", "target": "399006", "name": "创业板指", "etf_name": "易方达创业板ETF"},
    {"symbol": "512100.SS", "sina": "sh512100", "target": "000852", "name": "中证1000", "etf_name": "南方中证1000ETF"},
]
#: 创业板指无官方 CSI TR；主 benchmark_tr 里 399006 仅用 159915 代理。
PROXY_ONLY_TARGETS = {"399006"}
OFFICIAL_TARGETS = {row["target"] for row in OFFICIAL_TR}
TRADING_DAYS_PER_YEAR = 252
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125 Safari/537.36"}

#: 主 benchmark_tr 列（root 可映射到 backtest-staging/benchmark.parquet；is_proxy 需 root 侧保留披露）。
BENCHMARK_COLS = [
    "index_code", "trade_date", "open", "close", "high", "low",
    "is_total_return", "is_proxy", "source", "proxy_symbol", "name", "official_tr_code", "notes",
    "quality",
]
#: raw 单日涨跌超过 ±25% 的 ETF 序列视为存在未标注份额折算/单位跳变，不可作代理（ETF 涨跌停 ±10%）。
PROXY_UNUSABLE_ABS_RETURN = 0.25
#: 可作 ETF 代理的 symbol（Sina/Yahoo raw 交叉一致、无大跳变、拆股日可对）；510500/512100 因 raw 尺度跳变排除，
#: 但这两只对应指数已有官方 TR（H00905/H00852），主基准不受影响。
USABLE_ETF_SYMBOLS = {"510300.SS", "510050.SS", "159915.SZ"}


def _date(value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"nat", "nan", "none"}:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


# ── 输入解析（纯函数）─────────────────────────────────────────────────
def parse_sina_etf_hist(df: pd.DataFrame) -> pd.DataFrame:
    """Sina ``fund_etf_hist_sina`` → trade_date/open/high/low/close/volume（升序、去重）。"""
    if df is None or len(df) == 0:
        raise ValueError("Sina ETF hist 为空")
    out = pd.DataFrame({
        "trade_date": pd.to_datetime(df["date"], errors="coerce").dt.date,
        "open": pd.to_numeric(df["open"], errors="coerce"),
        "high": pd.to_numeric(df["high"], errors="coerce"),
        "low": pd.to_numeric(df["low"], errors="coerce"),
        "close": pd.to_numeric(df["close"], errors="coerce"),
        "volume": pd.to_numeric(df.get("volume"), errors="coerce") if "volume" in df else np.nan,
    })
    out = out.dropna(subset=["trade_date", "close"])
    out = out[out["close"] > 0].drop_duplicates("trade_date", keep="last").sort_values("trade_date").reset_index(drop=True)
    return out


def parse_sina_cumulative_dividends(df: pd.DataFrame) -> pd.DataFrame:
    """Sina 累计分红 → 每事件每股现金：``amount = diff(累计); 首行 = 累计``；过滤 0 值行。"""
    cols = ["ex_date", "amount"]
    if df is None or len(df) == 0:
        return pd.DataFrame(columns=cols)
    data = df.copy()
    data["ex_date"] = pd.to_datetime(data["日期"], errors="coerce").dt.date
    data["cum"] = pd.to_numeric(data["累计分红"], errors="coerce").fillna(0.0)
    data = data.dropna(subset=["ex_date"]).sort_values("ex_date").reset_index(drop=True)
    data["amount"] = data["cum"].diff().fillna(data["cum"])
    data["amount"] = data["amount"].round(8)
    data = data[data["amount"] > 1e-9]
    return data[cols].reset_index(drop=True)


def parse_yahoo_chart(chart: dict[str, Any]) -> dict[str, Any]:
    """Yahoo chart result → raw bars + dividend/split events（供拆股与交叉校验）。"""
    result = chart.get("chart", {}).get("result", [None])[0] if "chart" in chart else chart
    if result is None:
        raise ValueError("Yahoo chart 无 result")
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    adj = (result.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose") or []
    bars = []
    for i, ts in enumerate(timestamps):
        day = dt.datetime.fromtimestamp(int(ts), dt.UTC).date()
        close = _num(quote.get("close", [None] * len(timestamps))[i]) if i < len(quote.get("close", [])) else None
        if close is None or close <= 0:
            continue
        bars.append({
            "trade_date": day,
            "open": _num(quote.get("open", [None] * len(timestamps))[i]),
            "high": _num(quote.get("high", [None] * len(timestamps))[i]),
            "low": _num(quote.get("low", [None] * len(timestamps))[i]),
            "close": close,
            "volume": _num(quote.get("volume", [None] * len(timestamps))[i]),
            "adjclose": _num(adj[i]) if i < len(adj) else None,
        })
    events = result.get("events") or {}
    divs = [
        {"ex_date": dt.datetime.fromtimestamp(int(v["date"]), dt.UTC).date(), "amount": _num(v.get("amount")) or 0.0}
        for v in (events.get("dividends") or {}).values()
    ]
    splits = [
        {
            "ex_date": dt.datetime.fromtimestamp(int(v["date"]), dt.UTC).date(),
            "numerator": _num(v.get("numerator")) or 1.0,
            "denominator": _num(v.get("denominator")) or 1.0,
        }
        for v in (events.get("splits") or {}).values()
    ]
    bars.sort(key=lambda r: r["trade_date"])
    divs.sort(key=lambda r: r["ex_date"])
    splits.sort(key=lambda r: r["ex_date"])
    return {
        "bars": pd.DataFrame(bars, columns=["trade_date", "open", "high", "low", "close", "volume", "adjclose"]),
        "dividends": divs,
        "splits": splits,
        "meta": result.get("meta") or {},
    }


def normalize_csi_tr(df: pd.DataFrame) -> pd.DataFrame:
    """CSI ``stock_zh_index_hist_csindex`` → trade_date, csi_open, close, full_name, short_name；去占位。"""
    if df is None or len(df) == 0:
        raise ValueError("CSI TR 返回为空")
    out = pd.DataFrame({
        "trade_date": pd.to_datetime(df["日期"], errors="coerce").dt.date,
        "csi_open": pd.to_numeric(df.get("开盘"), errors="coerce"),
        "csi_high": pd.to_numeric(df.get("最高"), errors="coerce"),
        "csi_low": pd.to_numeric(df.get("最低"), errors="coerce"),
        "close": pd.to_numeric(df["收盘"], errors="coerce"),
        "pct_chg": pd.to_numeric(df.get("涨跌幅"), errors="coerce"),
        "full_name": df["指数中文全称"].astype(str) if "指数中文全称" in df else "",
        "short_name": df["指数中文简称"].astype(str) if "指数中文简称" in df else "",
    })
    out = out.dropna(subset=["trade_date", "close"])
    out = out[out["close"] > 0]
    # 占位行：CSI 对基日 2004-12-31 的指数会额外返回 2004-01-01 的 1000.00、涨跌为空的假基期行；
    # 仅删除 2004-12-31 之前、close==1000 且 pct 为空/≈0 的行（H00016 首日 1011.35 不受影响）。
    before_base = out["trade_date"] < dt.date(2004, 12, 31)
    is_placeholder = ((out["close"] - 1000.0).abs() < 1e-6) & (
        out["pct_chg"].isna() | (out["pct_chg"].abs() < 0.01)
    )
    out = out[~(before_base & is_placeholder)]
    out = out.drop_duplicates("trade_date", keep="last").sort_values("trade_date").reset_index(drop=True)
    return out


def derive_tr_open(tr_df: pd.DataFrame, price_df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, Any]]:
    """给官方 TR（仅有 close）推导 open：``open_tr_t = price_open_t * TR_close_{t-1} / price_close_{t-1}``。

    需要交易日 t 的价格指数 open/close 与前一个 TR 交易日的价格指数 close；缺任一则 open=None。
    若 TR 原始 csi_open 非空，记录 derived 与 csi_open 的差异（仅交叉校验，不替换）。
    """
    tr = tr_df.copy().sort_values("trade_date").reset_index(drop=True)
    px = price_df.copy()
    px["trade_date"] = px["trade_date"].map(_date)
    px = px.dropna(subset=["trade_date", "close"]).drop_duplicates("trade_date", keep="last")
    px_by_day = {r.trade_date: r for r in px.itertuples(index=False)}
    opens: list[float | None] = []
    csi_diffs: list[float] = []
    for i, row in tr.iterrows():
        if i == 0:
            opens.append(None)
            continue
        prev = tr.iloc[i - 1]
        p_t = px_by_day.get(row["trade_date"])
        p_prev = px_by_day.get(prev["trade_date"])
        if p_t is None or p_prev is None:
            opens.append(None)
            continue
        if not (p_t.open and p_t.open > 0 and p_prev.close and p_prev.close > 0):
            opens.append(None)
            continue
        derived = float(p_t.open) * float(prev["close"]) / float(p_prev.close)
        opens.append(derived if derived > 0 else None)
        csi_open = _num(row.get("csi_open"))
        if csi_open is not None and csi_open > 0:
            csi_diffs.append(abs(derived - csi_open) / csi_open)
    tr["open"] = opens
    tr["open_source"] = ["derived_price_open" if v is not None else "missing_no_price_open" for v in opens]
    tr["price_open_available"] = [v is not None for v in opens]
    cross = {
        "n_rows": int(len(tr)),
        "open_nonnull": int(sum(1 for v in opens if v is not None)),
        "csi_open_nonnull": int(tr["csi_open"].notna().sum()),
        "csi_open_vs_derived_n": int(len(csi_diffs)),
        "csi_open_vs_derived_max_rel_diff": round(max(csi_diffs), 6) if csi_diffs else None,
        "csi_open_vs_derived_median_rel_diff": round(float(np.median(csi_diffs)), 6) if csi_diffs else None,
    }
    return tr, cross


def build_etf_tr(
    bars: pd.DataFrame,
    dividends: pd.DataFrame | list[dict[str, Any]],
    splits: list[dict[str, Any]] | None = None,
    *,
    base: float = 1000.0,
    adjclose_by_date: dict[dt.date, float] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """由 ETF 原始日线 + 每股现金分红 + 拆股事件构建全收益指数（首日=base）。

    事件日 ``F=(m*P_ex + D)/P_prev``；非事件日 ``F=P_t/P_prev``；``tr_close_t = tr_close_{t-1}*F``；
    ``tr_open_t = open_raw_t * tr_close_{t-1} / close_raw_{t-1}``（首日 ``open*base/close``）。
    """
    df = bars.copy()
    df["trade_date"] = df["trade_date"].map(_date)
    df = df.dropna(subset=["trade_date", "close"]).sort_values("trade_date").drop_duplicates("trade_date", keep="last").reset_index(drop=True)
    if len(df) == 0:
        raise ValueError("ETF bars 为空")
    days = [d for d in df["trade_date"].tolist()]
    if isinstance(dividends, pd.DataFrame):
        div_records = [{"ex_date": _date(r.ex_date), "amount": float(r.amount)} for r in dividends.itertuples(index=False)] if len(dividends) else []
    else:
        div_records = [{"ex_date": _date(r["ex_date"]), "amount": float(r.get("amount") or 0.0)} for r in dividends or []]
    split_records = [
        {"ex_date": _date(r["ex_date"]), "numerator": float(r.get("numerator") or 1.0), "denominator": float(r.get("denominator") or 1.0)}
        for r in (splits or [])
    ]

    def _eff_day(ex: dt.date | None) -> dt.date | None:
        if ex is None:
            return None
        idx = bisect.bisect_left(days, ex)
        return days[idx] if idx < len(days) else None

    div_by_day: dict[dt.date, float] = {}
    shifted: list[str] = []
    skipped: list[str] = []
    for rec in div_records:
        if rec["ex_date"] is None or rec["amount"] <= 0:
            continue
        eff = _eff_day(rec["ex_date"])
        if eff is None:
            skipped.append(f"div:{rec['ex_date']}")
            continue
        if eff != rec["ex_date"]:
            shifted.append(f"div:{rec['ex_date']}->{eff}")
        div_by_day[eff] = div_by_day.get(eff, 0.0) + rec["amount"]
    mult_by_day: dict[dt.date, float] = {}
    for rec in split_records:
        if rec["ex_date"] is None:
            continue
        eff = _eff_day(rec["ex_date"])
        if eff is None:
            skipped.append(f"split:{rec['ex_date']}")
            continue
        if eff != rec["ex_date"]:
            shifted.append(f"split:{rec['ex_date']}->{eff}")
        m = rec["numerator"] / rec["denominator"] if rec["denominator"] else 1.0
        mult_by_day[eff] = mult_by_day.get(eff, 1.0) * m

    rows: list[dict[str, Any]] = []
    nav = base
    prev_close_raw: float | None = None
    prev_nav: float | None = None
    adj_diffs: list[float] = []
    for i, bar in df.iterrows():
        day = bar["trade_date"]
        close_raw = float(bar["close"])
        open_raw = _num(bar.get("open"))
        high_raw = _num(bar.get("high"))
        low_raw = _num(bar.get("low"))
        D = float(div_by_day.get(day, 0.0))
        m = float(mult_by_day.get(day, 1.0))
        if i == 0:
            factor = 1.0
            nav = base
            scale = base / close_raw if close_raw > 0 else None
            tr_open = open_raw * scale if (open_raw is not None and open_raw > 0 and scale) else None
            tr_high = high_raw * scale if (high_raw is not None and high_raw > 0 and scale) else None
            tr_low = low_raw * scale if (low_raw is not None and low_raw > 0 and scale) else None
        else:
            factor = (m * close_raw + D) / prev_close_raw
            nav = prev_nav * factor
            scale = (prev_nav / prev_close_raw) if (prev_close_raw and prev_close_raw > 0) else None
            tr_open = open_raw * scale if (open_raw is not None and open_raw > 0 and scale) else None
            tr_high = high_raw * scale if (high_raw is not None and high_raw > 0 and scale) else None
            tr_low = low_raw * scale if (low_raw is not None and low_raw > 0 and scale is not None) else None
        adjacent = None
        if adjclose_by_date and i > 0 and prev_close_raw:
            a_prev = adjclose_by_date.get(df.iloc[i - 1]["trade_date"])
            a_now = adjclose_by_date.get(day)
            if a_prev and a_now and a_prev > 0 and a_now > 0:
                adjacent = a_now / a_prev
                adj_diffs.append(abs(adjacent - factor))
        rows.append({
            "trade_date": day, "open": tr_open, "high": tr_high, "low": tr_low, "close": nav,
            "raw_open": open_raw, "raw_close": close_raw,
            "factor": factor, "cash_dividend": D, "split_multiplier": m,
            "adjclose_ratio": adjacent,
            "adjclose_factor_diff": None if adjacent is None else abs(adjacent - factor),
        })
        prev_close_raw = close_raw
        prev_nav = nav
    out = pd.DataFrame(rows)
    cross = {
        "rows": int(len(out)),
        "first_date": str(out["trade_date"].iloc[0]), "last_date": str(out["trade_date"].iloc[-1]),
        "base": base,
        "dividend_events_applied": len(div_by_day), "dividend_total_per_share": round(float(sum(div_by_day.values())), 8),
        "split_events_applied": len(mult_by_day),
        "shifted_events": shifted[:20], "skipped_events": skipped[:20],
        "open_nonnull": int(out["open"].notna().sum()),
        "adjclose_compare_n": int(len(adj_diffs)),
        "adjclose_max_abs_factor_diff": round(float(max(adj_diffs)), 6) if adj_diffs else None,
        "adjclose_median_abs_factor_diff": round(float(np.median(adj_diffs)), 6) if adj_diffs else None,
        "adjclose_diff_gt_0.002": int(sum(1 for x in adj_diffs if x > 0.002)),
        "adjclose_diff_gt_0.01": int(sum(1 for x in adj_diffs if x > 0.01)),
    }
    return out, cross


def tracking_metrics(series_a: pd.DataFrame, series_b: pd.DataFrame, *, start: Any = "2015-01-01", end: Any = None) -> dict[str, Any]:
    """两条 close 序列对齐后的 tracking 指标：a 为被评估 TR（官方或 ETF proxy），b 为对照（价格指数或官方 TR）。"""
    a = series_a[["trade_date", "close"]].copy().rename(columns={"close": "a"})
    b = series_b[["trade_date", "close"]].copy().rename(columns={"close": "b"})
    a["trade_date"] = a["trade_date"].map(_date)
    b["trade_date"] = b["trade_date"].map(_date)
    m = a.dropna(subset=["trade_date", "a"]).merge(b.dropna(subset=["trade_date", "b"]), on="trade_date", how="inner")
    m = m.sort_values("trade_date").reset_index(drop=True)
    s = _date(start)
    e = _date(end)
    if s is not None:
        m = m[m["trade_date"] >= s]
    if e is not None:
        m = m[m["trade_date"] <= e]
    m = m.reset_index(drop=True)
    n = len(m)
    if n < 2:
        return {"n_days": int(n), "ok": False, "note": "insufficient_common_dates"}
    ra = m["a"].pct_change().dropna()
    rb = m["b"].pct_change().dropna()
    diff = ra - rb
    total_a = float(m["a"].iloc[-1] / m["a"].iloc[0] - 1.0)
    total_b = float(m["b"].iloc[-1] / m["b"].iloc[0] - 1.0)
    intervals = n - 1
    ann_a = (1.0 + total_a) ** (TRADING_DAYS_PER_YEAR / intervals) - 1.0
    ann_b = (1.0 + total_b) ** (TRADING_DAYS_PER_YEAR / intervals) - 1.0
    te = float(diff.std(ddof=1) * math.sqrt(TRADING_DAYS_PER_YEAR) * 100.0) if len(diff) > 1 else 0.0
    corr = float(ra.corr(rb)) if len(ra) > 1 else None
    return {
        "ok": True,
        "n_days": int(n),
        "start_date": str(m["trade_date"].iloc[0]),
        "end_date": str(m["trade_date"].iloc[-1]),
        "total_return_a_pct": round(total_a * 100.0, 4),
        "total_return_b_pct": round(total_b * 100.0, 4),
        "annualized_a_pct": round(ann_a * 100.0, 4),
        "annualized_b_pct": round(ann_b * 100.0, 4),
        "tracking_difference_pp_per_year": round((ann_a - ann_b) * 100.0, 4),
        "tracking_error_pct": round(te, 4),
        "correlation": None if corr is None or math.isnan(corr) else round(corr, 6),
        "max_abs_daily_diff_pct": round(float(diff.abs().max() * 100.0), 4),
        "days_a_gt_b": int((diff > 0).sum()),
    }


def yearly_returns(series_a: pd.DataFrame, series_b: pd.DataFrame, years: range = range(2016, 2025)) -> pd.DataFrame:
    """按自然年首末 close 计算 a/b 的收益与差（pp）：用于 2016–2024 样本对照。"""
    a = series_a[["trade_date", "close"]].copy()
    b = series_b[["trade_date", "close"]].copy()
    a["trade_date"] = a["trade_date"].map(_date)
    b["trade_date"] = b["trade_date"].map(_date)
    rows = []
    for year in years:
        lo, hi = dt.date(year, 1, 1), dt.date(year, 12, 31)
        ya = a[(a["trade_date"] >= lo) & (a["trade_date"] <= hi)].sort_values("trade_date")
        yb = b[(b["trade_date"] >= lo) & (b["trade_date"] <= hi)].sort_values("trade_date")
        if len(ya) < 2 or len(yb) < 2:
            rows.append({"year": year, "n_days": 0, "a_return_pct": None, "b_return_pct": None, "diff_pp": None})
            continue
        ra = float(ya["close"].iloc[-1] / ya["close"].iloc[0] - 1.0)
        rb = float(yb["close"].iloc[-1] / yb["close"].iloc[0] - 1.0)
        rows.append({"year": year, "n_days": int(len(ya)), "a_return_pct": round(ra * 100.0, 4), "b_return_pct": round(rb * 100.0, 4), "diff_pp": round((ra - rb) * 100.0, 4)})
    return pd.DataFrame(rows, columns=["year", "n_days", "a_return_pct", "b_return_pct", "diff_pp"])


# ── 网络/缓存读取 ─────────────────────────────────────────────────────
def _fetch_csi_tr(code: str, start: str = "20040101", end: str = "20261231") -> pd.DataFrame:
    import akshare as ak

    return ak.stock_zh_index_hist_csindex(symbol=code, start_date=start, end_date=end)


def _fetch_sina_etf_hist(sina_symbol: str) -> pd.DataFrame:
    import akshare as ak

    return ak.fund_etf_hist_sina(symbol=sina_symbol)


def _fetch_sina_etf_dividends(sina_symbol: str) -> pd.DataFrame:
    import akshare as ak

    return ak.fund_etf_dividend_sina(symbol=sina_symbol)


def _fetch_yahoo(symbol: str) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    params = {"period1": 1104537600, "period2": 1800000000, "interval": "1d", "events": "div,split", "includeAdjustedClose": "true"}
    r = requests.get(url, params=params, headers=YAHOO_HEADERS, timeout=25)
    r.raise_for_status()
    return r.json()


def _cache_read_csv(path: Path) -> pd.DataFrame | None:
    if path.exists():
        try:
            return pd.read_csv(path)
        except Exception:
            return None
    return None


def _to_cache(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False)


def _to_cache_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)


def build(
    out_dir: str | Path = OUT_DIR,
    price_path: str | Path = PRICE_INDEX_PATH,
    *,
    offline: bool = False,
    refresh: bool = False,
    write: bool = True,
) -> dict[str, Any]:
    """实测下载 + 构建 staging。缓存于 ``raw/``；``offline=True`` 只用缓存。"""
    t0 = time.time()
    out = Path(out_dir)
    raw = out / "raw"
    raw.mkdir(parents=True, exist_ok=True)

    price_all = pd.read_parquet(price_path)
    price_all["trade_date"] = price_all["trade_date"].map(_date)
    price_all = price_all.dropna(subset=["trade_date", "close"]).copy()
    price_by_code = {str(code): frame.copy() for code, frame in price_all.groupby("index_code")}

    # ── 官方 TR ───────────────────────────────────────────────────────
    official_frames: dict[str, pd.DataFrame] = {}
    official_cov: dict[str, Any] = {}
    official_opens_cross: dict[str, Any] = {}
    for spec in OFFICIAL_TR:
        target, official = spec["target"], spec["official"]
        cache = raw / f"csi_{official}.parquet"
        csi_df: pd.DataFrame | None = None
        if not refresh and cache.exists():
            try:
                csi_df = pd.read_parquet(cache)
            except Exception:
                csi_df = None
        if csi_df is None:
            if offline:
                raise RuntimeError(f"offline 模式缺 CSI 缓存: {cache}")
            raw_df = _fetch_csi_tr(official)
            _to_cache_parquet(raw_df, cache)
            csi_df = raw_df
        csi = normalize_csi_tr(csi_df)
        full_names = sorted(set(csi["full_name"].astype(str)))
        price_df = price_by_code[target]
        tr, cross = derive_tr_open(csi, price_df)
        tr["high"] = tr["csi_high"]
        tr["low"] = tr["csi_low"]
        tr["index_code"] = target
        tr["is_total_return"] = True
        tr["is_proxy"] = False
        tr["source"] = "csindex_official_tri:stock_zh_index_hist_csindex"
        tr["proxy_symbol"] = ""
        tr["name"] = spec["name"]
        tr["official_tr_code"] = official
        tr["quality"] = "official_tr_close;open_derived_from_price_open"
        tr["notes"] = (
            f"CSI官方全收益指数 {official}（{spec['official_name']}）；close=CSI TR收盘，open=价格指数open×前日TR/价格指数close比推导；"
            "CSI TR接口仅少量行有开盘价；official, is_proxy=False"
        )
        official_frames[target] = tr
        official_cov[target] = {
            "target": target, "name": spec["name"], "official_tr_code": official,
            "official_full_name_from_api": full_names,
            "name_verified": any("全收益" in n for n in full_names),
            "rows_raw": int(len(csi_df)), "rows_after_clean": int(len(tr)),
            "first_date": str(tr["trade_date"].iloc[0]), "last_date": str(tr["trade_date"].iloc[-1]),
            "open_nonnull": int(tr["open"].notna().sum()),
            "price_index_rows": int(len(price_df)),
            "price_first": str(price_df["trade_date"].min()), "price_last": str(price_df["trade_date"].max()),
        }
        official_opens_cross[target] = cross

    # ── ETF 代理 ──────────────────────────────────────────────────────
    proxy_frames: dict[str, pd.DataFrame] = {}
    proxy_cov: list[dict[str, Any]] = []
    crosschecks: list[dict[str, Any]] = []
    raw_compare: list[dict[str, Any]] = []
    for spec in ETF_PROXIES:
        symbol, sina, target = spec["symbol"], spec["sina"], spec["target"]
        # Sina raw daily（上市起完整；含 2026-12-17）
        hist_cache = raw / f"sina_etf_hist_{sina}.csv"
        hist_raw: pd.DataFrame | None = None if refresh else _cache_read_csv(hist_cache)
        if hist_raw is None:
            if offline:
                raise RuntimeError(f"offline 模式缺 Sina ETF 日线缓存: {hist_cache}")
            hist_raw = _fetch_sina_etf_hist(sina)
            _to_cache(hist_raw, hist_cache)
        bars = parse_sina_etf_hist(hist_raw)
        # Sina cumulative dividends → per-event
        div_cache = raw / f"sina_etf_dividends_{sina}.csv"
        div_raw: pd.DataFrame | None = None if refresh else _cache_read_csv(div_cache)
        if div_raw is None:
            if offline:
                div_raw = pd.DataFrame(columns=["日期", "累计分红"])
            else:
                div_raw = _fetch_sina_etf_dividends(sina)
                _to_cache(div_raw, div_cache)
        divs = parse_sina_cumulative_dividends(div_raw)
        # Yahoo chart: splits + cross-check raw/dividends
        yahoo_cache = raw / f"yahoo_{symbol}.json"
        yahoo_data: dict[str, Any] | None = None
        if not refresh and yahoo_cache.exists():
            try:
                yahoo_data = json.loads(yahoo_cache.read_text(encoding="utf-8"))
            except Exception:
                yahoo_data = None
        if yahoo_data is None:
            if offline:
                yahoo_data = {}
            else:
                try:
                    yahoo_json = _fetch_yahoo(symbol)
                    yahoo_cache.write_text(json.dumps(yahoo_json, ensure_ascii=False), encoding="utf-8")
                    yahoo_data = yahoo_json
                except Exception:
                    yahoo_data = {}
        parsed_y = parse_yahoo_chart(yahoo_data) if yahoo_data else {"bars": pd.DataFrame(), "dividends": [], "splits": [], "meta": {}}
        splits = parsed_y["splits"]
        ybars = parsed_y["bars"]
        adj_map = {r.trade_date: float(r.adjclose) for r in ybars.itertuples(index=False) if r.adjclose is not None and r.adjclose > 0} if len(ybars) else None
        tr, cross = build_etf_tr(bars, divs, splits, adjclose_by_date=adj_map)
        raw_ret = bars["close"].pct_change(fill_method=None)
        big_moves = [
            {"trade_date": str(r.trade_date), "close": round(float(r.close), 4), "ret_pct": round(float(r.ret_pct), 2)}
            for r in bars.assign(ret_pct=raw_ret * 100.0).itertuples(index=False)
            if abs(float(r.ret_pct)) > PROXY_UNUSABLE_ABS_RETURN * 100.0
        ] if len(bars) > 1 else []
        quality = "etf_proxy_tracking_ok" if spec["symbol"] in USABLE_ETF_SYMBOLS and not big_moves else "etf_proxy_unusable_raw_scale_break"
        # raw cross-check Sina vs Yahoo
        if len(ybars) and len(bars):
            merged = bars[["trade_date", "close"]].merge(ybars[["trade_date", "close"]], on="trade_date", suffixes=("_sina", "_yahoo"))
            merged = merged[merged["trade_date"] >= dt.date(2015, 1, 1)]
            if len(merged):
                rel = ((merged["close_sina"] - merged["close_yahoo"]).abs() / merged["close_sina"]).max()
                raw_compare.append({"symbol": symbol, "common_days": int(len(merged)), "max_rel_close_diff": round(float(rel), 6), "first_common": str(merged["trade_date"].min()), "last_common": str(merged["trade_date"].max())})
        # dividend cross-check Sina vs Yahoo events
        ydiv = parsed_y["dividends"]
        ydiv_map = {d["ex_date"]: d["amount"] for d in ydiv}
        sdiv_map = {d.ex_date: float(d.amount) for d in divs.itertuples(index=False)}
        matched = 0
        mism = []
        for day, amt in sdiv_map.items():
            if day in ydiv_map and abs(ydiv_map[day] - amt) <= 0.0005:
                matched += 1
            else:
                mism.append({"ex_date": str(day), "sina": amt, "yahoo": ydiv_map.get(day)})
        yonly = [str(d["ex_date"]) for d in ydiv if d["ex_date"] not in sdiv_map]
        cross.update({
            "dividend_sina_events": int(len(sdiv_map)), "dividend_yahoo_events": int(len(ydiv)),
            "dividend_matched": int(matched), "dividend_mismatch": mism[:10], "dividend_yahoo_only": yonly[:10],
            "splits_yahoo": [{"ex_date": str(s["ex_date"]), "numerator": s["numerator"], "denominator": s["denominator"]} for s in splits],
            "raw_first_sina": str(bars["trade_date"].iloc[0]), "raw_first_yahoo": str(ybars["trade_date"].iloc[0]) if len(ybars) else None,
            "raw_last_sina": str(bars["trade_date"].iloc[-1]), "raw_last_yahoo": str(ybars["trade_date"].iloc[-1]) if len(ybars) else None,
            "raw_big_moves_gt_25pct": big_moves[:10],
            "raw_big_move_count": int(len(big_moves)),
            "quality": quality,
        })
        tr["index_code"] = target
        tr["is_total_return"] = True
        tr["is_proxy"] = True
        tr["source"] = "etf_proxy_self_built:sina_raw+sina_cumulative_dividends+yahoo_splits"
        tr["proxy_symbol"] = symbol
        tr["name"] = f"{spec['name']}(ETF代理)"
        tr["official_tr_code"] = ""
        tr["quality"] = quality
        tr["notes"] = (
            f"ETF全收益代理：{spec['etf_name']} {symbol}（非官方指数，is_proxy=True）；raw=Sina日线({str(tr['trade_date'].iloc[0])}..)，"
            "现金分红=Sina累计差分再投，拆股=Yahoo events；费用/跟踪误差已内含；首日=1000；open=raw_open×前日TR/raw_close"
        )
        proxy_frames[target] = tr
        proxy_cov.append({
            "target": target, "name": spec["name"], "proxy_symbol": symbol, "sina_symbol": sina, "etf_name": spec["etf_name"],
            "rows": int(len(tr)), "first_date": str(tr["trade_date"].iloc[0]), "last_date": str(tr["trade_date"].iloc[-1]),
            "open_nonnull": int(tr["open"].notna().sum()),
            "dividend_events": int(cross["dividend_events_applied"]), "dividend_total_per_share": cross["dividend_total_per_share"],
            "split_events": int(cross["split_events_applied"]),
            "quality": quality,
            "usable_as_proxy": bool(quality == "etf_proxy_tracking_ok"),
            "raw_big_move_count": int(cross["raw_big_move_count"]),
            "trailing_5y_dividend_sum_note": "sum of per-event cash on Sina cumulative table",
        })
        crosschecks.append({"proxy_symbol": symbol, "target": target, **cross})
        # store raw parsed parquet for audit (small)
        if write:
            tr.to_parquet(raw / f"etf_tr_{symbol}.parquet", index=False)
            bars.to_parquet(raw / f"sina_bars_{symbol}.parquet", index=False)

    # ── 主 benchmark_tr：官方 4 + 399006 代理 ─────────────────────────
    main_parts: list[pd.DataFrame] = []
    for spec in OFFICIAL_TR:
        target = spec["target"]
        df = official_frames[target][BENCHMARK_COLS].copy()
        main_parts.append(df)
    # 399006: only proxy 159915
    p399 = proxy_frames["399006"][BENCHMARK_COLS].copy()
    main_parts.append(p399)
    main = pd.concat(main_parts, ignore_index=True)
    main["trade_date"] = main["trade_date"].map(_date)
    main = main.sort_values(["index_code", "trade_date"]).reset_index(drop=True)

    proxy_all = []
    for spec in ETF_PROXIES:
        df = proxy_frames[spec["target"]][BENCHMARK_COLS].copy()
        df["index_code"] = spec["target"]
        proxy_all.append(df)
    proxy_df = pd.concat(proxy_all, ignore_index=True).sort_values(["index_code", "trade_date"]).reset_index(drop=True)

    # ── tracking ──────────────────────────────────────────────────────
    comparisons: list[dict[str, Any]] = []
    yearly_records: list[pd.DataFrame] = []
    for spec in OFFICIAL_TR:
        target = spec["target"]
        price_df = price_by_code[target]
        # 1) 官方 TR vs 价格指数（2015-01-01..）
        m = tracking_metrics(official_frames[target], price_df, start="2015-01-01")
        comparisons.append({"comparison": "official_tr_vs_price_index", "index_code": target, "name": spec["name"], "a": f"official:{spec['official']}", "b": "price_index:baostock", **m})
        # 2) ETF proxy vs price index（仅 raw 尺度可信的 proxy）
        ptarget = spec["target"]
        psym = next(p["symbol"] for p in ETF_PROXIES if p["target"] == ptarget)
        proxy_usable = proxy_frames[ptarget]["quality"].iloc[0] == "etf_proxy_tracking_ok"
        if proxy_usable:
            pm = tracking_metrics(proxy_frames[ptarget], price_df, start="2015-01-01")
            comparisons.append({"comparison": "etf_proxy_vs_price_index", "index_code": target, "name": spec["name"], "a": f"etf_proxy:{psym}", "b": "price_index:baostock", **pm})
            po = tracking_metrics(proxy_frames[ptarget], official_frames[target], start="2015-01-01")
            comparisons.append({"comparison": "etf_proxy_vs_official_tr", "index_code": target, "name": spec["name"], "a": f"etf_proxy:{psym}", "b": f"official:{spec['official']}", **po})
        else:
            comparisons.append({"comparison": "etf_proxy_unusable_raw_scale_break", "index_code": target, "name": spec["name"], "a": f"etf_proxy:{psym}", "b": "not_used", "ok": False, "n_days": 0, "note": "Sina/Yahoo raw 出现未标注份额折算/尺度跳变；不用于 tracking 或回退；该指数已有官方 TR"})
        # yearly 2016–2024
        yd = yearly_returns(official_frames[target], price_df)
        yd.insert(0, "comparison", "official_tr_vs_price_index")
        yd.insert(0, "index_code", target)
        yearly_records.append(yd)
        if proxy_usable:
            yd2 = yearly_returns(proxy_frames[ptarget], price_df)
            yd2.insert(0, "comparison", "etf_proxy_vs_price_index")
            yd2.insert(0, "index_code", target)
            yearly_records.append(yd2)
            yd3 = yearly_returns(proxy_frames[ptarget], official_frames[target])
            yd3.insert(0, "comparison", "etf_proxy_vs_official_tr")
            yd3.insert(0, "index_code", target)
            yearly_records.append(yd3)

    # 399006: ETF proxy vs price index (no official TR)
    price399 = price_by_code["399006"]
    pm399 = tracking_metrics(proxy_frames["399006"], price399, start="2015-01-01")
    comparisons.append({"comparison": "etf_proxy_vs_price_index", "index_code": "399006", "name": "创业板指", "a": "etf_proxy:159915.SZ", "b": "price_index:baostock", **pm399})
    yd399 = yearly_returns(proxy_frames["399006"], price399)
    yd399.insert(0, "comparison", "etf_proxy_vs_price_index")
    yd399.insert(0, "index_code", "399006")
    yearly_records.append(yd399)

    yearly = pd.concat(yearly_records, ignore_index=True)
    yearly["trade_date"] = None

    coverage = {
        "official_tr": official_cov,
        "etf_proxy": proxy_cov,
        "main_benchmark": {
            "rows": int(len(main)), "index_codes": sorted(main["index_code"].unique().tolist()),
            "official_rows": int((~main["is_proxy"]).sum()), "proxy_rows": int(main["is_proxy"].sum()),
            "first_date": str(main["trade_date"].min()), "last_date": str(main["trade_date"].max()),
            "official_targets": sorted(OFFICIAL_TARGETS), "proxy_only_targets": sorted(PROXY_ONLY_TARGETS),
        },
        "proxy_file": {"rows": int(len(proxy_df)), "proxy_symbols": [p["symbol"] for p in ETF_PROXIES]},
        "official_csi_open_crosscheck": official_opens_cross,
        "price_index_source": str(price_path),
        "notes": {
            "official_tr_source": "中证指数官网 API (akshare stock_zh_index_hist_csindex)，代码→指数中文全称逐只核实；仅收盘，open 由价格指数 open 推导",
            "official_coverage": "H00300/H00905/H00852 去 2004-01-01 假基期占位后自 2004-12-31；H00016 自 2004-01-01；至 2026-12-17",
            "etf_proxy": "Sina raw 日线（上市起至 2026-12-17）+ Sina 累计分红差分 + Yahoo splits；Yahoo raw 最新 2026-12-16 且部分 ETF 起始晚于上市（510050 2008 vs 上市 2005；510300 2012-05-04 含 pre-list 行）；故 raw 主用 Sina",
            "is_proxy_semantics": "官方 TR: is_proxy=False；ETF代理: is_proxy=True（399006 主基准、其余作为对照/回退）。ETF proxy 非官方指数，不得冒充。",
            "fees": "ETF proxy 的 tracking difference 已内含管理费/托管费/现金拖累/跟踪误差；未另加交易费用或指数股息。",
            "open": "portfolio 长期回测需要 benchmark open；官方 TR 无完整 open，staging 以价格指数 open×前日TR/价格指数close推导，并保留 open_source 字段与 CSI 原始 open 对照。",
        },
    }
    stats = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "coverage": coverage,
        "tracking": comparisons,
        "yearly_sample": yearly.to_dict("records"),
        "crosschecks": crosschecks,
        "raw_crosscheck_sina_vs_yahoo": raw_compare,
        "recommendation": {
            "official_tr_available": [f"{r['target']}←{r['official']} ({r['official_name']})" for r in OFFICIAL_TR],
            "official_tr_unavailable": ["399006 创业板指：CSI API 399006/H399006 返回 0 行；非中证系列；用 159915 ETF 全收益代理"],
            "main_benchmark": "benchmark_tr.parquet：000300/000905/000852/000016 官方 TR（is_proxy=False）+ 399006 由 159915 代理（is_proxy=True）",
            "proxy_file": "benchmark_etf_proxy.parquet：5 只 ETF 代理（is_proxy=True），用于对照/回退；不得混入官方行",
            "etf_proxy_usable": "510300 / 510050 / 159915 可作代理（raw 交叉一致、无 >25% 单日跳变）；510500、512100 的 Sina/Yahoo raw 出现未标注份额折算/尺度跳变（510500 2015-04-15 +248.6%、512100 2022-09-05 +176.3%/Yahoo 2016-11-04 +172%），标 quality=etf_proxy_unusable_raw_scale_break，不用于 tracking/回退（两者对应指数已有官方 TR H00905/H00852）",
            "root_import": "root 将 benchmark_tr.parquet 映射到 backtest-staging/benchmark.parquet（保留 open/close/is_total_return/is_proxy/source；StagingData 现忽略 is_proxy，需在回测披露中显式保留“399006 为 ETF 代理”）；benchmark_id 用 target 码 000300/000905/000852/000016/399006。",
        },
        "elapsed_s": None,
    }
    stats["elapsed_s"] = round(time.time() - t0, 2)

    if write:
        main.to_parquet(out / "benchmark_tr.parquet", index=False)
        proxy_df.to_parquet(out / "benchmark_etf_proxy.parquet", index=False)
        yearly.to_parquet(out / "tracking_yearly.parquet", index=False)
        (out / "benchmark_tr_summary.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        (out / "tracking_summary.json").write_text(json.dumps({"generated_at": stats["generated_at"], "tracking": comparisons, "crosschecks": crosschecks, "raw_crosscheck_sina_vs_yahoo": raw_compare}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    stats["wrote"] = str(out) if write else None
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build total-return benchmark staging (CSI official TRI + ETF proxies)")
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    parser.add_argument("--price-path", default=str(PRICE_INDEX_PATH))
    parser.add_argument("--offline", action="store_true", help="use raw/ caches only (no network)")
    parser.add_argument("--refresh", action="store_true", help="ignore caches and refetch")
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)
    try:
        stats = build(args.out_dir, args.price_path, offline=args.offline, refresh=args.refresh, write=not args.no_write)
    except Exception as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "main_rows": stats["coverage"]["main_benchmark"]["rows"],
        "main_first_last": [stats["coverage"]["main_benchmark"]["first_date"], stats["coverage"]["main_benchmark"]["last_date"]],
        "official": {k: [v["official_tr_code"], v["name_verified"], v["rows_after_clean"], v["first_date"], v["last_date"], v["open_nonnull"]] for k, v in stats["coverage"]["official_tr"].items()},
        "proxy": {p["target"]: [p["proxy_symbol"], p["rows"], p["first_date"], p["last_date"], p["open_nonnull"]] for p in stats["coverage"]["etf_proxy"]},
        "tracking_official_vs_price": [{"code": c["index_code"], "ann": c.get("annualized_a_pct"), "price_ann": c.get("annualized_b_pct"), "diff_pp": c.get("tracking_difference_pp_per_year"), "te_pct": c.get("tracking_error_pct"), "corr": c.get("correlation"), "n": c.get("n_days")} for c in stats["tracking"] if c["comparison"] == "official_tr_vs_price_index"],
        "tracking_etf_vs_price": [{"code": c["index_code"], "ann": c.get("annualized_a_pct"), "price_ann": c.get("annualized_b_pct"), "diff_pp": c.get("tracking_difference_pp_per_year"), "te_pct": c.get("tracking_error_pct"), "n": c.get("n_days")} for c in stats["tracking"] if c["comparison"] == "etf_proxy_vs_price_index"],
        "tracking_etf_vs_official": [{"code": c["index_code"], "diff_pp": c.get("tracking_difference_pp_per_year"), "te_pct": c.get("tracking_error_pct"), "n": c.get("n_days")} for c in stats["tracking"] if c["comparison"] == "etf_proxy_vs_official_tr"],
        "wrote": stats["wrote"], "elapsed_s": stats["elapsed_s"],
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
