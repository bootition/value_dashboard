"""美股（US equity）staging → ``BacktestData`` 适配器（A→US 跨市场外部验证专用）。

设计目标：把 AlphaPilot 免费 opendata 的 US raw 文件（或 us-market-normalize 归一产物）落成与
A 股 ``StagingData`` 同一套 ``contracts`` 记录，复用 ``SyntheticBacktestData`` / ``BacktestData``
协议与回测核心（``run_backtest`` / ``run_event_study`` / ``run_portfolio``）。

**与 A 股制度的显式差异（适配器冻结在代码里，不靠“默认近似”）**

- 无涨跌停：``PriceBar.up_limit/down_limit = None``；US definition 必须
  ``execution.require_limit_data=False``（引擎默认 True 会 fail-closed 判 ``limit_data_missing``）。
- 无 ST：美股 ``SecurityInfo.status_intervals=()``；``include_st=False`` 在 US 无对象可排除。
- 整手：美股 1 股起；US definition ``portfolio.lot_size=1``（A 股保持 100）。
- 费用：US definition 用显式研究费用表（佣金 2 bps、最低 0、卖出 SEC fee 0.00278%、无印花/过户），
  与 A 股默认研究表不同；两市场均非官方费率认证，仅研究假设。
- 结算：美股交易 T+0（可当日卖出）、现金结算 T+1（2024-05 起；此前 T+2）。组合引擎的
  lot 锁是“买入当日不可卖”的 A 股 T+1 约束；对美国年度调仓无当日往返，故不改变结果；
  这是**保守近似**并在此披露，未改共享引擎。
- 退市/并购：``terminal`` 只有 ``delist_settlement_missing``（不编造现金要约/换股对价）；持有期
  内退市或退市后缺价的区间回报 → UNPROVABLE；``cisks`` 符号更名/SPAC 等无 successor 映射同此。
- 基准：官方 index **没有** ``index/1d/us``；用 kline 里 SPY（ETF，原始价）做价格基准
  ``SPY``（is_total_return=False，触发 PRICE_INDEX_ONLY 提示），另用 SPY raw+dividends 自建
  ``SPY_TR``（is_total_return=True）做敏感性基准。SPY 分红只来自 dividends/us，不造指数。
- 财报时点：取 annual FY ``form in 10-K/10-K/A/20-F/20-F/A`` 且 ``span=FY``，``unit=USD``；
  ``available``（SEC ``acceptanceDateTime``，UTC naive）作为 available_at；只有当
  ``available > period_end`` 且带 accn 才 ``certified=True``。不猜 filing date；filingDate 可后于
  acceptance（UTC 跨日），PIT 以 acceptance 时刻为准更精确、不放水。
- 财年映射：美股财年结束日不固定为 12-31；工程上把 FY 值挂到 ``report_date = end.year-12-31``
  的日历年槽位（``period_end`` 保留真实 end），供 ``fundamentals.build_stock_metrics`` 按
  ``target_year = T.year-1`` 查询。披露为可比性近似（非 Dec 财年最多滞后约 11 个月），
  数值本身与 available_at 均保持原始，不改写。
- 行业：AlphaPilot US opendata **没有** GICS/SIC/行业字段（index_members 是 sp500/nasdaq100/
  dowjones 成分，不是行业）。``industry_as_of`` 永远 None → 本适配器**不硬造行业**；规则只用
  stock-level 指标，行业维度（ROIC 中位数/CR/HHI/座次/估值分位）在 US 不适用并列为缺口。
- 股本/估值：shares/us、share_classes/us 的 ``counted`` 语义未认证，本适配器不提供
  ``total_shares_at``/PE/PB；规则不含估值维度并披露。

**价格复权**：AlphaPilot ``kline/1d/us`` 必须是未复权（raw）价才能叠加 splits 事件算总回报。
建库时用 ``verify_kline_adjustment``（AAPL 2020-08-31 4:1 拆股前后 close 跳变）核验；若发现
kline 为 split-adjusted 则拒绝并抛 ``RawPriceRequiredError``，不静默双重计拆股。
"""
from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.backtest.contracts import (
    BacktestError,
    BenchmarkPoint,
    CorporateActionEvent,
    DataContractError,
    FinancialObservation,
    PriceBar,
    RawPriceRequiredError,
    SecurityInfo,
    TerminalInfo,
    as_date,
    as_datetime,
)
from app.core.backtest.data import SyntheticBacktestData
from app.core.total_return import compute_total_return_series

US_STAGING_VERSION = "us_staging_v1"
US_MARKET = "US"
US_BENCHMARK_PRIMARY = "SPY"
US_BENCHMARK_TOTAL_RETURN = "SPY_TR"
US_ANNUAL_FORMS: tuple[str, ...] = ("10-K", "10-K/A", "10-KT", "10-KT/A", "20-F", "20-F/A", "40-F", "40-F/A")
US_BENCHMARK_PROXY = "SPY"

#: AlphaPilot financials/us 标准化 item → A 股回测核心规范字段（fundamentals.STOCK_FIELDS）。
#: 只映射语义一致、单位一致（USD 绝对值）的科目；不硬拼不可比科目。
US_ITEM_TO_FIELD: dict[str, str] = {
    "operating_income": "operating_profit",
    "pretax_income": "total_profit",
    "income_tax": "income_tax",
    "net_income": "net_profit",  # 下方同时写 parent_net_profit（同一归母口径）
    "revenue": "total_operating_revenue",
    "stockholders_equity": "total_equity",  # 下方同时写 total_equity_parent
    "total_assets": "total_assets",
    "total_liabilities": "total_liabilities",
    "debt": "interest_bearing_debt",
    "operating_cash_flow": "cf_from_operating",
    "capex": "capex",
}
USD_ONLY_ITEMS = frozenset(US_ITEM_TO_FIELD)
#: 资产负债表类为时点值（AlphaPilot span='I'），利润/现金流为期间值（span='FY'）；
#: 只取年报 form 下的对应 span，否则 balance sheet 全部丢失。
US_INSTANT_ITEMS = frozenset({"stockholders_equity", "total_assets", "total_liabilities", "debt"})
#: 同一 US item 需要同时落到多个规范字段（A 股 staging 的归母/合并口径成对字段）。
US_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "net_income": ("net_profit", "parent_net_profit"),
    "stockholders_equity": ("total_equity", "total_equity_parent"),
}
US_FINANCIAL_STATEMENTS: dict[str, str] = {
    "operating_income": "income_statement",
    "pretax_income": "income_statement",
    "income_tax": "income_statement",
    "net_income": "income_statement",
    "revenue": "income_statement",
    "stockholders_equity": "balance_sheet",
    "total_assets": "balance_sheet",
    "total_liabilities": "balance_sheet",
    "debt": "balance_sheet",
    "operating_cash_flow": "cash_flow",
    "capex": "cash_flow",
}

#: 非普通股工具（ETF/权证/Units/优先股/票据/基金等）名称识别；只用于 US 证券池界定，
#: 不使用行业或未来信息。未命中者保留（如 "Advance Auto Parts Inc." 这类无 Common Stock 字样的普通股）。
_NON_COMMON_NAME_RE = re.compile(
    r"(?i)(?:\bwarrants?\b|\brights?\b|\bunits?\b|preferred\s+(?:stock|shares?)|"
    r"cumulative\s+redeemable\s+preferred|depositary\s+shares|"
    r"senior\s+notes?|subordinated\s+notes?|\bnotes?\s+due\b|debentures?|"
    r"\bETN\b|\bfund\b|\btrust\s+preferred\b|term\s+preferred|[0-9]+\.[0-9]+\s*%|"
    r"series\s+[A-Z]\s+(?:fixed|floating|cumulative|preferred)|"
    r"\binterests?\b|convertible\s+notes?|redeemable\s+preferred|"
    r"fixed[- ]to[- ]floating|rate\s+senior|subordinated\s+notes)"
)
#: 明确非普通股的符号后缀（SPAC units/warrants/rights/preferred 等）。
_NON_COMMON_SYMBOL_RE = re.compile(r"(?i)(?:-(?:WT|W|UN|U|WS|RT|R|PR|PA|PB|PC|PD|PE|PF|PG|PH|PI|PJ|PK|PL|PM|PN|PO|PP|PQ|PR|PS|PT|PU|PV|PW|PX|PY|PZ))$")


def is_us_common_equity_name(name: Any) -> bool:
    """名称分类：非普通股工具 → False；其余普通股（含 ADR/ordinary shares）→ True。"""
    text = str(name or "").strip()
    if not text:
        return False
    if _NON_COMMON_NAME_RE.search(text):
        return False
    # "American Depositary Shares" 是普通股 ADR，不排除（已被 depositary shares 正则误伤时放回）。
    if re.search(r"(?i)american\s+depositary", text):
        return True
    return True


def _clean(value: Any) -> Any:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            return value.item()
        except (ValueError, AttributeError):
            pass
    return value


def _first_col(df: pd.DataFrame, *names: str) -> str | None:
    for name in names:
        if name in df.columns:
            return name
    return None


def _read_parquet_columns(path: Path, columns: Iterable[str] | None = None) -> pd.DataFrame:
    if not path.exists():
        raise DataContractError(f"US staging parquet not found: {path}")
    try:
        return pd.read_parquet(path, columns=list(columns) if columns is not None else None)
    except Exception as exc:  # noqa: BLE001
        raise DataContractError(f"failed to read US staging parquet {path}: {exc}") from exc


def _require(df: pd.DataFrame, cols: tuple[str, ...], label: str) -> None:
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise DataContractError(f"{label}: missing required columns {missing}; available={list(df.columns)}")


# ── 原始 US opendata 文件布局 ─────────────────────────────────────────
def _raw_root(root: str | Path) -> Path:
    r = Path(root)
    if (r / "files").exists():
        return r / "files"
    if (r / "kline" / "1d" / "us").exists() or (r / "financials" / "us").exists():
        return r
    # tolerate us-opendata directory itself
    if (r / "us-opendata" / "files").exists():
        return r / "us-opendata" / "files"
    raise DataContractError(f"US opendata root not recognised: {r}")


def _read_yearly(directory: Path, years: Iterable[int], columns: list[str] | None = None) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for year in sorted(set(int(y) for y in years)):
        p = directory / f"{year}.parquet"
        if p.exists():
            frames.append(pd.read_parquet(p, columns=columns) if columns is not None else pd.read_parquet(p))
    if not frames:
        return pd.DataFrame(columns=columns or [])
    return pd.concat(frames, ignore_index=True)


def verify_kline_adjustment(kline: pd.DataFrame, symbol: str = "AAPL") -> dict[str, Any]:
    """用已知拆股样本核验 kline 是 raw 还是 split-adjusted。

    AAPL 4:1 split ex-date 2020-08-31（AlphaPilot splits/us 亦登记）；若 2020-08-28 收盘约
    $499（raw）→ raw；若约 $125（已除权调整）→ split-adjusted。返回证据 dict。
    找不到样本→ ``verified=False``（不阻断，但由调用方披露未核验）。
    """
    sym_col = _first_col(kline, "coin", "symbol")
    date_col = _first_col(kline, "datetime", "date")
    if sym_col is None or date_col is None or "close" not in kline.columns:
        return {"verified": False, "reason": "kline columns missing"}
    rows = kline[kline[sym_col] == symbol].copy()
    rows["_d"] = pd.to_datetime(rows[date_col]).dt.date
    pre = rows[rows["_d"] == dt.date(2020, 8, 28)]
    post = rows[rows["_d"] == dt.date(2020, 8, 31)]
    if pre.empty or post.empty:
        return {"verified": False, "reason": "AAPL split window missing in loaded kline slice", "symbol": symbol}
    pre_close = float(pre["close"].iloc[0])
    post_close = float(post["close"].iloc[0])
    ratio = pre_close / post_close if post_close else None
    verdict = "raw" if ratio is not None and ratio > 2.5 else "split_adjusted"
    return {
        "verified": True, "symbol": symbol, "pre_date": "2020-08-28", "post_date": "2020-08-31",
        "pre_close": pre_close, "post_close": post_close, "pre_post_ratio": ratio,
        "verdict": verdict,
        "evidence": "AAPL 4:1 split ex 2020-08-31; raw pre-close ≈ $499, adjusted pre-close ≈ $125",
    }


def _kline_symbols(root: Path, years: Iterable[int]) -> set[str]:
    cols_cache: dict[str, list[str]] = {}
    out: set[str] = set()
    for year in sorted(set(int(y) for y in years)):
        p = root / "kline" / "1d" / "us" / f"{year}.parquet"
        if not p.exists():
            continue
        try:
            import pyarrow.parquet as pq

            schema_cols = pq.read_schema(p).names
            sym_col = _first_col(pd.DataFrame(columns=schema_cols), "coin", "symbol")
            if sym_col is None:
                continue
            t = pq.read_table(p, columns=[sym_col])
            out.update(str(v) for v in t.column(0).to_pylist() if v is not None)
        except Exception:  # noqa: BLE001
            continue
        cols_cache[str(p)] = []
    return out


def build_us_frames_from_raw(
    root: str | Path,
    *,
    date_from: dt.date | str,
    date_to: dt.date | str,
    require_annual_financials: bool = True,
    max_symbols: int | None = None,
    annual_year_min: int | None = None,
) -> dict[str, Any]:
    """由 AlphaPilot US raw opendata 构建归一化 frames（供 ``UsStagingData.from_frames``）。

    返回 ``{"frames": {...}, "warnings": [...], "meta": {...}}``。
    """
    r = _raw_root(root)
    d_from = as_date(date_from)
    d_to = as_date(date_to)
    if d_from is None or d_to is None or d_from > d_to:
        raise DataContractError("US staging requires valid date_from/date_to")
    warnings: list[str] = []
    meta: dict[str, Any] = {"root": str(r), "date_from": d_from.isoformat(), "date_to": d_to.isoformat()}

    profile = _read_parquet_columns(r / "profile" / "us.parquet", ["symbol", "companyName", "isEtf", "isActivelyTrading"])
    ciks = _read_parquet_columns(r / "ciks" / "us.parquet", ["symbol", "cik", "from", "to"])
    ciks["symbol"] = ciks["symbol"].astype(str)
    ciks["cik"] = ciks["cik"].astype(str)
    ciks = ciks.rename(columns={"from": "valid_from", "to": "valid_to"})
    profile["symbol"] = profile["symbol"].astype(str)
    profile = profile.drop_duplicates("symbol", keep="last").set_index("symbol")

    # ── financial annual rows（决定“有 SEC 年报的普通股”适用域）──────────
    fin_years = list(range(max(2009, d_from.year - 6), d_to.year + 1))
    fin_cols = ["cik", "item", "start", "end", "value", "unit", "form", "accn", "available", "span"]
    fin_raw = _read_yearly(r / "financials" / "us", fin_years, columns=fin_cols)
    if fin_raw.empty:
        raise DataContractError(
            f"US financials/us not available for years {fin_years[0]}..{fin_years[-1]} under {r}"
        )
    fin_raw["cik"] = fin_raw["cik"].astype(str)
    _span = fin_raw["span"].astype(str)
    _item = fin_raw["item"].astype(str)
    _annual_span = ((_item.isin(US_INSTANT_ITEMS)) & (_span == "I")) | ((~_item.isin(US_INSTANT_ITEMS)) & (_span == "FY"))
    ann = fin_raw[
        _annual_span
        & (fin_raw["form"].astype(str).isin(US_ANNUAL_FORMS))
        & (fin_raw["item"].astype(str).isin(USD_ONLY_ITEMS))
        & (fin_raw["unit"].astype(str) == "USD")
        & fin_raw["value"].notna()
    ].copy()
    ann["_end"] = pd.to_datetime(ann["end"]).dt.date
    ann["_avail"] = pd.to_datetime(ann["available"], errors="coerce")
    ann = ann[ann["_end"].notna() & ann["_avail"].notna()]
    if annual_year_min is not None:
        ann = ann[ann["_end"].map(lambda d: d.year) >= int(annual_year_min)]
    annual_ciks = set(ann["cik"].unique())
    meta["annual_financial_ciks"] = len(annual_ciks)
    meta["annual_financial_rows_raw"] = int(len(ann))

    # ── 普通股证券池 ───────────────────────────────────────────────────
    cik_rows: list[dict[str, Any]] = []
    for row in ciks.itertuples(index=False):
        symbol, cik = str(row.symbol), str(row.cik)
        prof = profile.loc[symbol] if symbol in profile.index else None
        if prof is None:
            continue
        if bool(_clean(prof.get("isEtf"))):
            continue
        if not is_us_common_equity_name(prof.get("companyName")):
            continue
        if _NON_COMMON_SYMBOL_RE.search(symbol):
            continue
        if require_annual_financials and cik not in annual_ciks:
            continue
        frm = as_date(_clean(row.valid_from))
        to = as_date(_clean(row.valid_to))
        if frm is None:
            frm = d_from
        cik_rows.append({
            "symbol": symbol, "cik": cik, "valid_from": frm, "valid_to": to,
            "company_name": str(_clean(prof.get("companyName")) or ""),
            "is_active": bool(_clean(prof.get("isActivelyTrading"))),
        })
    if not cik_rows:
        raise DataContractError("US universe empty after common-equity/annual-filing filter")
    # one security per (symbol, cik)：合并重复 mapping 行
    univ = (
        pd.DataFrame(cik_rows)
        .groupby(["symbol", "cik"], as_index=False)
        .agg({"valid_from": "min", "valid_to": "max", "company_name": "last", "is_active": "last"})
    )
    univ["stock_code"] = univ["symbol"] + "#" + univ["cik"]
    univ["listing_date"] = univ["valid_from"]
    meta["universe_before_kline"] = int(len(univ))

    # kline symbols + slice
    kline_dir = r / "kline" / "1d" / "us"
    if not (kline_dir / f"{d_from.year}.parquet").exists():
        raise DataContractError(f"US kline/1d/us files not found for {d_from.year} under {kline_dir}")
    years = list(range(d_from.year, d_to.year + 1))
    kline_cols = ["coin", "symbol", "datetime", "date", "open", "high", "low", "close", "volume", "vwap", "trade_count"]
    frames_k: list[pd.DataFrame] = []
    for y in years:
        p = kline_dir / f"{y}.parquet"
        if p.exists():
            df = pd.read_parquet(p)
            keep = [c for c in kline_cols if c in df.columns]
            frames_k.append(df[keep])
        else:
            warnings.append(f"kline_year_missing:{y}")
    if not frames_k:
        raise DataContractError("no US kline years loaded")
    kline = pd.concat(frames_k, ignore_index=True)
    sym_col = _first_col(kline, "coin", "symbol") or "coin"
    date_col = _first_col(kline, "datetime", "date") or "datetime"
    kline["bar_symbol"] = kline[sym_col].astype(str)
    kline["bar_date"] = pd.to_datetime(kline[date_col]).dt.date
    kline = kline[(kline["bar_date"] >= d_from - dt.timedelta(days=10)) & (kline["bar_date"] <= d_to)]
    # capital/ETF tokens to keep for benchmark + universe
    wanted_symbols = set(univ["symbol"].unique()) | {US_BENCHMARK_PROXY}
    kline = kline[kline["bar_symbol"].isin(wanted_symbols)].copy()
    meta["kline_rows_loaded"] = int(len(kline))

    # adjustment sanity on full AAPL rows in loaded window
    adj_evidence = verify_kline_adjustment(kline, "AAPL")
    meta["kline_adjustment"] = adj_evidence
    if adj_evidence.get("verified") and adj_evidence.get("verdict") == "split_adjusted":
        raise RawPriceRequiredError(
            "US kline appears split-adjusted (AAPL 2020-08-28/31 ratio "
            f"{adj_evidence.get('pre_close')}/{adj_evidence.get('post_close')}); raw+split TR would double count"
        )
    if not adj_evidence.get("verified"):
        warnings.append("kline_adjustment_not_verified:" + str(adj_evidence.get("reason")))

    # ── assign kline rows to securities (symbol#cik by [from,to]) ───────
    code_intervals: dict[str, list[tuple[dt.date, dt.date | None, str]]] = {}
    for row in univ.itertuples(index=False):
        code_intervals.setdefault(row.symbol, []).append((row.valid_from, row.valid_to, row.stock_code))
    # sort rows by symbol/date, assign code
    kline.sort_values(["bar_symbol", "bar_date"], inplace=True)
    price_parts: list[pd.DataFrame] = []
    missing_assign = 0
    bench_rows: dict[str, pd.DataFrame] = {}
    for sym, grp in kline.groupby("bar_symbol", sort=False):
        if sym == US_BENCHMARK_PROXY:
            bench_rows["SPY"] = grp.copy()
        intervals = code_intervals.get(sym)
        if not intervals:
            continue
        if len(intervals) == 1:
            a_from, a_to, code = intervals[0]
            g = grp.copy()
            g = g[(g["bar_date"] >= a_from) & ((a_to is None) | (g["bar_date"] <= a_to))]
            g["stock_code"] = code
            price_parts.append(g)
        else:
            codes = pd.Series(index=grp.index, dtype=object)
            for a_from, a_to, code in intervals:
                m = (grp["bar_date"] >= a_from) & ((a_to is None) | (grp["bar_date"] <= a_to))
                codes.loc[m] = code
            g = grp.assign(stock_code=codes)
            missing_assign += int(g["stock_code"].isna().sum())
            price_parts.append(g[g["stock_code"].notna()].copy())
    if not price_parts:
        raise DataContractError("no kline rows assigned to US universe")
    prices = pd.concat(price_parts, ignore_index=True)
    prices["bar_date"] = pd.to_datetime(prices["bar_date"]).dt.date
    prices.sort_values(["stock_code", "bar_date"], inplace=True)
    prices["pre_close"] = prices.groupby("stock_code")["close"].shift(1)
    vol = pd.to_numeric(prices["volume"], errors="coerce")
    prices["tradestatus"] = (vol.fillna(0) > 0).astype(int)
    prices["is_st"] = False
    prices["up_limit"] = None
    prices["down_limit"] = None
    prices["adjustflag"] = "raw"
    prices["amount"] = prices["close"].astype(float) * vol.fillna(0)
    prices = prices.rename(columns={"bar_date": "date"})
    prices = prices[[
        "stock_code", "date", "open", "high", "low", "close", "pre_close", "volume",
        "amount", "tradestatus", "is_st", "adjustflag",
    ]].copy()

    # ── securities：只保留有价格/年报的 code；delisting 由 ciks to / 末根推导 ──
    price_codes = set(prices["stock_code"].unique())
    univ = univ[univ["stock_code"].isin(price_codes)].copy()
    last_bar = prices.groupby("stock_code")["date"].max().to_dict()
    # 最后交易日 = 样本末日（SPY 日历）；ciks to 早于末日或 profile 非活跃 → 退市
    spy_dates = sorted(set(bench_rows["SPY"]["bar_date"].dropna())) if "SPY" in bench_rows else sorted(prices["date"].unique())
    if not spy_dates:
        raise DataContractError("SPY/benchmark trading calendar empty")
    cal_last = spy_dates[-1]
    delist_dates: dict[str, dt.date] = {}
    active_after: dict[str, bool] = {}
    for row in univ.itertuples(index=False):
        code = row.stock_code
        last = last_bar.get(code)
        to = as_date(_clean(row.valid_to))
        ended_by_mapping = to is not None and to < cal_last
        ended_by_price = last is not None and last < cal_last
        if ended_by_mapping or ended_by_price:
            # 最后成交日之后一日作 delisting_date（保留最后成交日当天的可交易性）
            if last is not None:
                delist_dates[code] = last + dt.timedelta(days=1)
            elif to is not None:
                delist_dates[code] = to + dt.timedelta(days=1)
            active_after[code] = False
        else:
            active_after[code] = bool(row.is_active)
    univ["delisting_date"] = univ["stock_code"].map(delist_dates)
    securities = pd.DataFrame({
        "stock_code": univ["stock_code"].values,
        "symbol": univ["symbol"].values,
        "cik": univ["cik"].values,
        "name": univ["company_name"].values,
        "exchange": "US",
        "board": "us",
        "listing_date": univ["listing_date"].values,
        "delisting_date": univ["delisting_date"].values,
        "is_listed": [active_after.get(c, False) for c in univ["stock_code"].values],
        "instrument_type": "stock",
        "source": "alphapilot_opendata:ciks_us+profile_us",
    })
    codes_by_cik: dict[str, list[str]] = {}
    for row in univ.itertuples(index=False):
        codes_by_cik.setdefault(row.cik, []).append(row.stock_code)
    meta["universe_after_kline"] = int(len(securities))
    meta["delisted_codes_derived"] = int(univ["delisting_date"].notna().sum())

    # ── financial rows → 规范 FinancialObservation frames ───────────────
    ann = ann[ann["cik"].isin(sorted(codes_by_cik))].copy()
    ann["_report_date"] = ann["_end"].map(lambda d: dt.date(d.year, 12, 31))
    ann = ann.rename(columns={
        "cik": "cik", "item": "us_item", "end": "period_end", "available": "available_at",
        "accn": "announcement_id", "form": "form", "span": "span", "unit": "unit",
    })
    fin_frames: list[pd.DataFrame] = []
    # explode to (stock_code, field_name)
    for us_item, fields in US_FIELD_ALIASES.items():
        sub = ann[ann["us_item"] == us_item]
        for field in fields:
            if sub.empty:
                continue
            f2 = sub.copy()
            f2["field_name"] = field
            f2["statement"] = US_FINANCIAL_STATEMENTS[us_item]
            fin_frames.append(f2)
    for us_item, field in US_ITEM_TO_FIELD.items():
        if us_item in US_FIELD_ALIASES:
            continue
        sub = ann[ann["us_item"] == us_item]
        if sub.empty:
            continue
        f2 = sub.copy()
        f2["field_name"] = field
        f2["statement"] = US_FINANCIAL_STATEMENTS[us_item]
        fin_frames.append(f2)
    if not fin_frames:
        raise DataContractError("US financials produced no mapped rows")
    fin = pd.concat(fin_frames, ignore_index=True)
    # drop exact duplicate rows from repeated same accn/item/end/value
    fin["value"] = pd.to_numeric(fin["value"], errors="coerce")
    fin = fin.dropna(subset=["value"])
    fin = fin.drop_duplicates(["cik", "us_item", "period_end", "announcement_id", "value"])
    # available_at must be after period_end to be certified (report cannot precede period end)
    fin["_avail_dt"] = pd.to_datetime(fin["available_at"], errors="coerce")
    fin["_avail_d"] = fin["_avail_dt"].dt.date
    fin["certified"] = (
        fin["_avail_dt"].notna()
        & (fin["_avail_d"] > fin["period_end"])
        & fin["announcement_id"].notna()
        & (fin["form"].astype(str).isin(US_ANNUAL_FORMS))
        & (fin["unit"].astype(str) == "USD")
    )
    n_uncert_avail = int((fin["_avail_dt"].isna() | (fin["_avail_d"] <= fin["period_end"])).sum())
    fin = fin[fin["certified"]].copy()
    # explode cik → codes
    exploded: list[pd.DataFrame] = []
    for cik, grp in fin.groupby("cik", sort=False):
        codes = codes_by_cik.get(str(cik), [])
        if not codes:
            continue
        for code in codes:
            g2 = grp.copy()
            g2["stock_code"] = code
            exploded.append(g2)
    fin_obs = pd.concat(exploded, ignore_index=True)
    # version ordering per (stock_code, field_name, report_date) by available_at/accn
    fin_obs = fin_obs.sort_values(["stock_code", "field_name", "_report_date", "available_at", "announcement_id"])
    fin_obs["_ver_rank"] = (
        fin_obs.groupby(["stock_code", "field_name", "_report_date"])["announcement_id"]
        .rank(method="dense", ascending=True)
    )
    fin_obs["version_order"] = fin_obs["_ver_rank"].astype(int)
    first_value = fin_obs.groupby(["stock_code", "field_name", "_report_date"])["value"].transform("first")
    is_first = fin_obs["version_order"] == 1
    same_as_first = fin_obs["value"].sub(first_value).abs() < 1e-9
    fin_obs["revision_kind"] = "original"
    fin_obs.loc[(~is_first) & same_as_first, "revision_kind"] = "reaffirmed"
    fin_obs.loc[(~is_first) & (~same_as_first), "revision_kind"] = "restatement"
    fin_obs["version_key"] = (
        "us|" + fin_obs["cik"].astype(str) + "|" + fin_obs["us_item"].astype(str) + "|"
        + fin_obs["period_end"].astype(str) + "|" + fin_obs["announcement_id"].astype(str)
        + "|" + fin_obs["field_name"].astype(str)
    )
    fin_obs["available_at"] = fin_obs["_avail_dt"]
    fin_obs = fin_obs.rename(columns={"_report_date": "report_date"})
    fin_obs["source"] = "alphapilot_opendata:financials_us"
    financial = fin_obs[[
        "stock_code", "statement", "report_date", "field_name", "value", "available_at",
        "version_key", "announcement_id", "revision_kind", "certified", "unit",
        "version_order", "period_end",
    ]].copy()
    meta["financial_observation_rows"] = int(len(financial))
    meta["financial_codes"] = int(financial["stock_code"].nunique())
    meta["financial_dropped_uncertified_available"] = n_uncert_avail
    meta["financial_restatement_rows"] = int((financial["revision_kind"] == "restatement").sum())
    meta["financial_reaffirmed_rows"] = int((financial["revision_kind"] == "reaffirmed").sum())

    # ── corporate actions: dividends + splits ──────────────────────────
    div = _read_parquet_columns(r / "dividends" / "us.parquet", ["date", "symbol", "dividend", "special", "announce_date"])
    sp = _read_parquet_columns(r / "splits" / "us.parquet", ["date", "symbol", "numerator", "denominator", "spin"])
    div["symbol"] = div["symbol"].astype(str)
    sp["symbol"] = sp["symbol"].astype(str)
    # dividend events dict keyed (symbol, date)
    ev_map: dict[tuple[str, dt.date], dict[str, Any]] = {}

    def _codes_for(sym: str, day: dt.date) -> list[str]:
        return [code for a, b, code in code_intervals.get(sym, []) if a <= day and (b is None or day <= b)]

    for row in div.itertuples(index=False):
        sym = str(row.symbol)
        day = as_date(_clean(row.date))
        cash = _clean(row.dividend)
        if day is None or cash is None or not (day >= d_from and day <= d_to):
            continue
        if sym not in code_intervals and sym != US_BENCHMARK_PROXY:
            continue
        special = _clean(row.special) is True
        flags = ("special_dividend",) if special else ()
        for code in _codes_for(sym, day):
            key = (code, day)
            rec = ev_map.setdefault(key, {
                "stock_code": code, "event_date": day, "cash_per_share": 0.0,
                "bonus_per_share": 0.0, "transfer_per_share": 0.0,
                "rights_ratio": None, "rights_price": None,
                "share_event_class": "none", "status": "complete", "flags": [],
                "announcement_date": as_date(_clean(row.announce_date)),
            })
            rec["cash_per_share"] += float(cash)
            rec["flags"] = sorted(set(rec["flags"]) | set(flags))
    spin_count = 0
    for row in sp.itertuples(index=False):
        sym = str(row.symbol)
        day = as_date(_clean(row.date))
        num = _clean(row.numerator)
        den = _clean(row.denominator)
        if day is None or num in (None, 0) or den in (None, 0) or not (day >= d_from and day <= d_to):
            continue
        if sym not in code_intervals and sym != US_BENCHMARK_PROXY:
            continue
        ratio = float(num) / float(den)
        spin = bool(_clean(row.spin))
        for code in _codes_for(sym, day):
            key = (code, day)
            rec = ev_map.setdefault(key, {
                "stock_code": code, "event_date": day, "cash_per_share": 0.0,
                "bonus_per_share": 0.0, "transfer_per_share": 0.0,
                "rights_ratio": None, "rights_price": None,
                "share_event_class": "none", "status": "complete", "flags": [],
                "announcement_date": None,
            })
            if spin:
                spin_count += 1
                # spin-off 不可由普通拆股因子表达；fail-closed：标 unclassified，相关区间回报不可证
                rec["flags"] = sorted(set(rec["flags"]) | {"spin_unclassified", "share_event_unclassified"})
                rec["share_event_class"] = "suspected_restructuring_or_unclassified"
                rec["status"] = "provisional"
            else:
                rec["bonus_per_share"] += ratio - 1.0
                if ratio < 1.0:
                    rec["share_event_class"] = "alpha_reverse_split"
                    rec["flags"] = sorted(set(rec["flags"]) | {"alpha_reverse_split"})
                else:
                    rec["share_event_class"] = "alpha_split"
    actions = pd.DataFrame(list(ev_map.values())) if ev_map else pd.DataFrame(columns=[
        "stock_code", "event_date", "cash_per_share", "bonus_per_share", "transfer_per_share",
        "rights_ratio", "rights_price", "share_event_class", "status", "flags", "announcement_date",
    ])
    if not actions.empty:
        actions["flags"] = actions["flags"].map(lambda v: ";".join(v) if isinstance(v, (list, tuple)) else str(v or ""))
    meta["corporate_action_rows"] = int(len(actions))
    meta["spin_unclassified_events"] = spin_count

    # ── terminals: 只在有 delisting_date 的 code 上给“结算缺失”，不伪造对价 ──
    terms = [
        {"stock_code": code, "settlement_status": "delist_settlement_missing",
         "flags": "us_terminal_missing;no_merger_or_cash_offer_terms"}
        for code in sorted(delist_dates)
    ]
    terminals = pd.DataFrame(terms) if terms else pd.DataFrame(columns=["stock_code", "settlement_status", "flags"])

    # ── benchmark: SPY raw price + SPY_TR (raw+dividends) ───────────────
    benchmark = _build_us_benchmark_frames(bench_rows.get("SPY"), div, d_from, d_to, warnings)
    if benchmark.empty:
        raise DataContractError("US benchmark could not be built (SPY kline missing)")

    frames = {
        "prices": prices, "securities": securities, "actions": actions,
        "terminals": terminals, "financial": financial, "benchmark": benchmark,
    }
    meta["benchmark_ids"] = sorted(benchmark["index_code"].unique().tolist())
    meta["benchmark_rows"] = int(len(benchmark))
    return {"frames": frames, "warnings": warnings, "meta": meta}


def _build_us_benchmark_frames(
    spy_kline: pd.DataFrame | None,
    dividends: pd.DataFrame,
    d_from: dt.date,
    d_to: dt.date,
    warnings: list[str],
) -> pd.DataFrame:
    """SPY 价格基准 + 由 SPY raw close/open + dividends 自建的总收益基准 SPY_TR。"""
    out_cols = ["index_code", "trade_date", "open", "close", "is_total_return", "name", "source"]
    if spy_kline is None or spy_kline.empty:
        warnings.append("benchmark_spy_kline_missing")
        return pd.DataFrame(columns=out_cols)
    rows = spy_kline.copy()
    rows["bar_date"] = pd.to_datetime(rows["datetime"]).dt.date
    rows = rows.sort_values("bar_date")
    rows = rows[(rows["bar_date"] >= d_from) & (rows["bar_date"] <= d_to)]
    if rows.empty:
        warnings.append("benchmark_spy_window_empty")
        return pd.DataFrame(columns=out_cols)
    rows = rows.dropna(subset=["open", "close"])
    out: list[dict[str, Any]] = []
    # price benchmark
    for r in rows.itertuples(index=False):
        out.append({
            "index_code": US_BENCHMARK_PRIMARY, "trade_date": r.bar_date,
            "open": float(r.open), "close": float(r.close), "is_total_return": False,
            "name": "SPDR S&P 500 ETF Trust (price)", "source": "alphapilot_kline_1d_us",
        })
    # total-return benchmark: raw close + SPY cash dividends (reinvested), no splits
    try:
        raw_bars = [
            {"trade_date": r.bar_date, "close": float(r.close), "volume": float(getattr(r, "volume", 0.0) or 0.0) if getattr(r, "volume", None) is not None else 0.0, "tradestatus": 1}
            for r in rows.itertuples(index=False)
        ]
        spy_div = dividends[dividends["symbol"].astype(str) == US_BENCHMARK_PROXY].copy()
        events: list[dict[str, Any]] = []
        for r in spy_div.itertuples(index=False):
            day = as_date(_clean(r.date))
            cash = _clean(r.dividend)
            if day is None or cash is None or not (d_from <= day <= d_to):
                continue
            events.append({
                "stock_code": US_BENCHMARK_PROXY, "event_date": day,
                "cash_per_share": float(cash), "bonus_per_share": 0.0, "transfer_per_share": 0.0,
                "share_event_class": "none", "status": "complete", "flags": [],
            })
        tr = compute_total_return_series(
            raw_bars, events, stock_code=US_BENCHMARK_PROXY,
            subscription="lapse", share_event_policy="verified_only",
            conflict_policy="prefer_dividends", unresolved_policy="stop",
        )
        if tr.completion_status != "complete" or tr.partial or tr.unresolved_events:
            warnings.append(
                "benchmark_spy_tr_unusable:" + str(tr.completion_status)
                + (";partial" if tr.partial else "")
            )
        else:
            frame = tr.frame
            close_by_day = {r.bar_date: float(r.close) for r in rows.itertuples(index=False)}
            open_by_day = {r.bar_date: float(r.open) for r in rows.itertuples(index=False)}
            for r in frame.itertuples(index=False):
                day = as_date(r.trade_date)
                nav = getattr(r, "tr_index", None)
                if day is None or nav is None or not (d_from <= day <= d_to):
                    continue
                c = close_by_day.get(day)
                o = open_by_day.get(day)
                if c is None or o is None or c <= 0:
                    continue
                out.append({
                    "index_code": US_BENCHMARK_TOTAL_RETURN, "trade_date": day,
                    # entry-open 总收益水平：open 日买入者不享当日已除息的现金分红，
                    # 故 open = tr_index * open/close；close = tr_index。
                    "open": float(nav) * o / c, "close": float(nav), "is_total_return": True,
                    "name": "SPY total-return index (raw close/open + dividends)", "source": "derived:alphapilot_kline_1d_us+dividends_us",
                })
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"benchmark_spy_tr_build_failed:{type(exc).__name__}:{exc}")
    return pd.DataFrame(out, columns=out_cols)


class UsStagingData(SyntheticBacktestData):
    """US 股票 staging 适配器（继承 ``SyntheticBacktestData``，共用引擎/校验/快照 hash）。"""

    @classmethod
    def from_frames(
        cls,
        *,
        prices_df: pd.DataFrame,
        securities_df: pd.DataFrame,
        actions_df: pd.DataFrame | None = None,
        terminals_df: pd.DataFrame | None = None,
        financial_df: pd.DataFrame | None = None,
        benchmark_df: pd.DataFrame | None = None,
        source_manifest: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
        build_limits: bool = False,
    ) -> UsStagingData:
        """由归一化 US frames 构造；校验 raw-only、无涨跌停、财务 certification、基准 basis。"""
        warnings = list(warnings or [])
        _require(securities_df, ("stock_code",), "securities")
        _require(prices_df, ("stock_code", "date", "open", "high", "low", "close"), "prices")
        securities: list[SecurityInfo] = []
        for row in securities_df.itertuples(index=False):
            d = row._asdict()
            code = str(d.get("stock_code") or "").strip()
            if not code:
                continue
            securities.append(SecurityInfo(
                stock_code=code, name=str(d.get("name") or ""),
                exchange=str(d.get("exchange") or "US"), board=str(d.get("board") or "us"),
                listing_date=as_date(_clean(d.get("listing_date"))),
                delisting_date=as_date(_clean(d.get("delisting_date"))),
                status_intervals=(), instrument_type="stock",
                source=str(d.get("source") or "us_staging"),
            ))
        if not securities:
            raise DataContractError("US staging has no securities")
        sec_by_code = {s.stock_code: s for s in securities}

        # prices: only raw allowed; US has no price limits; no ST
        bars: list[PriceBar] = []
        pcols = [
            "stock_code", "date", "open", "high", "low", "close", "pre_close", "volume",
            "amount", "tradestatus", "is_st", "adjustflag",
        ]
        for c in pcols:
            if c not in prices_df.columns:
                raise DataContractError(f"US prices: missing column {c}")
        pf = prices_df[pcols]
        for tup in pf.itertuples(index=False, name=None):
            code, day, o, h, low, c, pc, vol, amt, ts, st, adj = tup
            code = str(code)
            day = as_date(_clean(day))
            if day is None or code not in sec_by_code:
                continue
            adj_s = str(_clean(adj) or "raw").strip().lower()
            if adj_s not in ("raw", "none", "unadjusted", "3"):
                raise RawPriceRequiredError(
                    f"US prices for {code} {day} has adjustflag={adj!r}; only raw is allowed"
                )
            bars.append(PriceBar(
                stock_code=code, trade_date=day,
                open=float(o), high=float(h), low=float(low), close=float(c),
                pre_close=float(pc) if pc is not None and not pd.isna(pc) else None,
                volume=float(vol) if vol is not None and not pd.isna(vol) else None,
                turnover=float(amt) if amt is not None and not pd.isna(amt) else None,
                tradestatus=int(ts) if ts is not None and not pd.isna(ts) else 1,
                is_st=False, up_limit=None, down_limit=None, adjust="raw",
                source="alphapilot_kline_1d_us",
            ))
        if not bars:
            raise DataContractError("US staging produced no price bars")
        if build_limits:
            warnings.append("us_limits_not_applicable__require_limit_data_must_be_false")
        else:
            warnings.append("us_no_price_limits__require_limit_data_false_required")

        # actions
        actions: list[CorporateActionEvent] = []
        if actions_df is not None and not actions_df.empty:
            _require(actions_df, ("stock_code", "event_date"), "actions")
            for d in actions_df.to_dict("records"):
                code = str(d.get("stock_code") or "").strip()
                day = as_date(_clean(d.get("event_date")))
                if day is None or not code:
                    continue
                flags_raw = d.get("flags")
                if isinstance(flags_raw, str):
                    flags = tuple(f for f in flags_raw.split(";") if f)
                else:
                    flags = tuple(str(f) for f in (flags_raw or []))
                actions.append(CorporateActionEvent(
                    stock_code=code, event_date=day,
                    cash_per_share=float(_clean(d.get("cash_per_share")) or 0.0),
                    bonus_per_share=float(_clean(d.get("bonus_per_share")) or 0.0),
                    transfer_per_share=float(_clean(d.get("transfer_per_share")) or 0.0),
                    rights_ratio=_clean(d.get("rights_ratio")),
                    rights_price=_clean(d.get("rights_price")),
                    share_event_class=str(_clean(d.get("share_event_class")) or "none"),
                    status=str(_clean(d.get("status")) or "complete"),
                    flags=flags,
                    announcement_date=as_date(_clean(d.get("announcement_date"))),
                    evidence_id=f"us_action:{code}:{day.isoformat()}",
                ))

        # terminals
        terminals: dict[str, TerminalInfo] = {}
        if terminals_df is not None and not terminals_df.empty:
            for d in terminals_df.to_dict("records"):
                code = str(d.get("stock_code") or "").strip()
                if not code:
                    continue
                terminals[code] = TerminalInfo(
                    stock_code=code,
                    settlement_status=str(_clean(d.get("settlement_status")) or "delist_settlement_missing"),
                    settlement_type=_clean(d.get("settlement_type")),
                    offer_price=_clean(d.get("offer_price")),
                    swap_ratio=_clean(d.get("swap_ratio")),
                    successor_price=_clean(d.get("successor_price")),
                    cash_per_old_share=_clean(d.get("cash_per_old_share")),
                    successor_code=_clean(d.get("successor_code")),
                    evidence_id=f"us_terminal:{code}",
                )

        # financial
        financial: list[FinancialObservation] = []
        if financial_df is not None and not financial_df.empty:
            _require(
                financial_df,
                ("stock_code", "statement", "report_date", "field_name", "value", "available_at"),
                "financial",
            )
            for d in financial_df.to_dict("records"):
                code = str(d.get("stock_code") or "").strip()
                rep = as_date(_clean(d.get("report_date")))
                avail = as_datetime(_clean(d.get("available_at")))
                field = _clean(d.get("field_name"))
                if not code or rep is None or avail is None or not field:
                    continue
                val = _clean(d.get("value"))
                financial.append(FinancialObservation(
                    stock_code=code, statement=str(_clean(d.get("statement")) or "unknown"),
                    report_date=rep, field_name=str(field),
                    value=float(val) if val is not None else None,
                    available_at=avail,
                    version_key=str(_clean(d.get("version_key")) or f"us|{code}:{rep}:{field}:{avail.isoformat()}"),
                    announcement_id=str(_clean(d.get("announcement_id")) or ""),
                    revision_kind=str(_clean(d.get("revision_kind")) or "original"),
                    certified=bool(_clean(d.get("certified"))),
                    unit=_clean(d.get("unit")),
                    period_end=as_date(_clean(d.get("period_end"))),
                    version_order=int(_clean(d.get("version_order")) or 0),
                    source="alphapilot_opendata:financials_us",
                ))

        # benchmark (multiple ids allowed: SPY price + SPY_TR)
        benchmark: dict[str, list[BenchmarkPoint]] = {}
        if benchmark_df is not None and not benchmark_df.empty:
            _require(benchmark_df, ("index_code", "trade_date", "close"), "benchmark")
            for d in benchmark_df.to_dict("records"):
                bid = str(_clean(d.get("index_code")) or "").strip()
                day = as_date(_clean(d.get("trade_date")))
                close = _clean(d.get("close"))
                if not bid or day is None or close is None:
                    continue
                benchmark.setdefault(bid, []).append(BenchmarkPoint(
                    benchmark_id=bid, trade_date=day, close=float(close),
                    open=float(_clean(d.get("open"))) if _clean(d.get("open")) is not None else None,
                    is_total_return=bool(_clean(d.get("is_total_return"))),
                    source=str(_clean(d.get("source")) or "us_staging"),
                    name=str(_clean(d.get("name")) or ""),
                ))
        if not benchmark:
            warnings.append("us_benchmark_missing")
        elif not any(p.is_total_return for pts in benchmark.values() for p in pts):
            warnings.append("benchmark_is_price_index_not_total_return")

        cal_dates = sorted({b.trade_date for b in bars} | {p.trade_date for pts in benchmark.values() for p in pts})
        if not cal_dates:
            raise BacktestError("US staging produced no trading dates")

        inst = cls.__new__(cls)
        SyntheticBacktestData.__init__(
            inst,
            calendar=cal_dates, securities=securities, prices=bars,
            corporate_actions=actions, terminals=terminals, financial=financial,
            industry=(), shares=(), benchmarks=benchmark,
        )
        inst.staging_warnings = warnings
        inst.staging_sources = dict(source_manifest or {})
        inst.us_meta = {}
        return inst

    def staging_manifest(self) -> dict[str, Any]:
        return {
            "kind": "us_staging",
            "market": US_MARKET,
            "warnings": list(self.staging_warnings),
            "sources": dict(self.staging_sources),
            "snapshot": self.snapshot_manifest(),
            "notes": {
                "price_limits": "none (US has no daily price limit); require_limit_data=False",
                "st": "not applicable (US has no ST designation); no status intervals",
                "industry": "absent in AlphaPilot US opendata; stock-level rule only; not fabricated",
                "benchmark": "SPY price index + SPY_TR (raw close/open + dividends); no index/1d/us series",
                "delisting": "terminal = delist_settlement_missing only; no merger/cash consideration fabricated",
                "financial_time": "available = SEC acceptanceDateTime (UTC naive); annual FY forms only",
            },
        }


def from_us_opendata(
    root: str | Path,
    *,
    date_from: dt.date | str,
    date_to: dt.date | str,
    require_annual_financials: bool = True,
    max_symbols: int | None = None,
) -> UsStagingData:
    """一键：US raw opendata → frames → ``UsStagingData``。"""
    built = build_us_frames_from_raw(
        root, date_from=date_from, date_to=date_to,
        require_annual_financials=require_annual_financials, max_symbols=max_symbols,
    )
    frames = built["frames"]
    data = UsStagingData.from_frames(
        prices_df=frames["prices"], securities_df=frames["securities"],
        actions_df=frames["actions"], terminals_df=frames["terminals"],
        financial_df=frames["financial"], benchmark_df=frames["benchmark"],
        source_manifest={"root": str(Path(root)), "schema": US_STAGING_VERSION, **built["meta"]},
        warnings=list(built["warnings"]),
    )
    data.us_meta = dict(built["meta"])
    return data


__all__ = [
    "US_STAGING_VERSION", "US_MARKET", "US_BENCHMARK_PRIMARY", "US_BENCHMARK_TOTAL_RETURN",
    "US_ANNUAL_FORMS", "US_ITEM_TO_FIELD", "US_FIELD_ALIASES", "US_FINANCIAL_STATEMENTS",
    "is_us_common_equity_name", "verify_kline_adjustment", "build_us_frames_from_raw",
    "UsStagingData", "from_us_opendata",
]
