"""真实 staging → ``BacktestData`` 的 Parquet 适配器（root 接入点；不读正式库/不改 schema）。

设计：把已归一化的 Parquet 转成 ``contracts.py`` 记录，再交给 ``SyntheticBacktestData``
（同一套校验/排序/hash/方法），所以合成与真实数据共用全部引擎逻辑。

已就绪 staging 自动发现（相对 root；优先新布局，其次旧子目录）::

    backtest-staging/{prices,securities,actions,terminals,industry,shares,benchmark}.parquet
    （root 2026-12-17 真实十年 staging；prices 约 17.7M 行 → 用 stock_codes/date_from/date_to 子集
      冒烟；全市场分批由 root 导入任务负责）
    旧布局：security-backfill-staging/{security_basic,security_daily}.parquet、
            actions-return-staging/{corporate_action_ledger,terminal_flags}.parquet、
            industry-benchmark-staging/{industry_capco_all,benchmark_price_daily}.parquet

真实 staging 字段差异（已适配）：
- securities: ``listing_date`` 常为空但 ``ipo_date`` 有值 → fallback；``out_date`` 为退市日；
  ``is_listed`` 当前态不用于 as-of universe。
- prices: ``adjustflag='raw'``；``preclose``、``tradestatus``、``is_st`` 日频 → ST 区间由
  连续 is_st 日压缩（>10 自然日空档分段），是 as-of 资格近似，权威 ST 源可替换。
- benchmark: baostock 000300 等为价格指数（``is_total_return=False``）→ 引擎标 PRICE_INDEX_ONLY，
  不能当全收益基准。
- industry: 全部 ``certified=False``（法定披露截止日口径）；默认 P 面板视为 unknown，
  root 审查认证后可用 ``certified=True`` 列或 ``certify_industry``。
- terminals: root staging 当前 settlement_status 多为 delist_settlement_missing → 未核实退市
  结算一律不强平、PARTIAL。

尚待 root 落 staging/导出（接口已预留，列名合同见下）::

    financial_path : stock_code, statement, report_date, field_name, value,
                     available_at, version_key?, announcement_id?, revision_kind?,
                     certified?, unit?, version_order?, period_end?
    shares_path    : stock_code, effective_date, total_shares, available_at, source?
    benchmark_path : index_code, trade_date, open, close, is_total_return?, name?
                     （is_total_return 缺省按 benchmark_is_total_return；baostock=价格指数→False）
    AlphaPilot 归一 staging：kline（symbol→stock_code, date, open, high, low, close,
        pre_close, volume, amount, tradestatus?, adjust=raw）→ 可转成 prices 表；
      index（symbol→index_code, date, open, close, is_total_return?）；
      members（index_code, effective_from, effective_to, symbol）→ 基准成分/样本池（核心暂不消费）；
      dividends（symbol, ex_date, cash_per_share...）与 splits（symbol, ex_date, bonus/transfer/
        rights...）→ 归一进 corporate_action_ledger 后由 actions_path 读取。
      以上由 root 的导入脚本负责字段名归一；本适配器只读归一后的同名列，不猜源字段。

严接口纪律：
- 行情 ``adjustflag`` 非 3/raw 行直接 ``RawPriceRequiredError``（qfq/hfq 不得进回测）。
- 无显式涨跌停列时，用 ``preclose`` + 板块/ST 近似推导并写 ``warnings``；IPO 首日为
  no-limit 日，涨跌停置 None → 引擎 fail-closed 不买。
- 行业 ``certified`` 默认 False（staging 的 ``available_at`` 多为法定披露截止日，不是独立
  核实公告时刻）；``certify_industry=True`` 才在 P 面板使用——这一点必须由 root 审查后决定。
- 财务 ``certified`` 缺省 False；P 模式只认 True。``value`` 的 NaN→None（不是 0）。
- ``StagingData`` 的 ``snapshot_payload`` 是实际记录内容 hash，不是文件路径 hash；
  根代理应另存 raw 文件/行级 evidence（docs/evidence）。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.backtest.contracts import (
    LATEST_ONLY_DERIVED_FIELDS,
    LATEST_ONLY_DERIVED_SOURCE,
    OBSERVATION_KINDS,
    PIT_VERIFIED_INDUSTRY_BASES,
    BacktestError,
    BenchmarkPoint,
    CorporateActionEvent,
    DataContractError,
    FinancialObservation,
    IndustryObservation,
    PriceBar,
    RawPriceRequiredError,
    SecurityInfo,
    ShareObservation,
    StatusInterval,
    TerminalInfo,
    as_date,
    as_datetime,
)
from app.core.backtest.data import SyntheticBacktestData
from app.core.backtest.synthetic import limit_prices


def _clean(value: Any) -> Any:
    """pandas NaN/NaT/空串 → None；numpy 标量 → Python 标量。"""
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


def _pick(row: Any, *keys: str) -> Any:
    """按顺序返回第一个非空（NaN/NaT 安全）列值。"""
    for key in keys:
        try:
            if key not in row.index:
                continue
        except AttributeError:
            continue
        val = _clean(row.get(key))
        if val is not None and str(val).strip() != "":
            return val
    return None


def _board_from_code(code: str, exchange: str | None = None) -> str:
    if code.startswith(("300", "301")):
        return "chinext"
    if code.startswith("688"):
        return "star"
    if code.startswith(("8", "920")):
        return "bse"
    return "main"


def _read(df: pd.DataFrame | None, path: str | Path | None) -> pd.DataFrame:
    if df is not None:
        return df
    if path is None:
        return pd.DataFrame()
    p = Path(path)
    if not p.exists():
        raise DataContractError(f"staging parquet not found: {p}")
    return pd.read_parquet(p)


def _required_cols(df: pd.DataFrame, cols: tuple[str, ...], label: str) -> None:
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise DataContractError(
            f"{label}: missing required staging columns {missing}; available={list(df.columns)}"
        )


class StagingData(SyntheticBacktestData):
    """由归一化 Parquet staging 构造的回测数据（继承内存数据集全部方法与快照 hash）。"""

    def __init__(
        self,
        *,
        prices_path: str | Path | None = None,
        securities_path: str | Path | None = None,
        actions_path: str | Path | None = None,
        terminals_path: str | Path | None = None,
        industry_path: str | Path | None = None,
        industry_new_scope_path: str | Path | None = None,
        financial_path: str | Path | None = None,
        annual_supplement_path: str | Path | None = None,
        shares_path: str | Path | None = None,
        benchmark_path: str | Path | None = None,
        benchmark_id: str | None = None,
        benchmark_is_total_return: bool = False,
        derive_limits: bool = True,
        certify_industry: bool = False,
        prices_df: pd.DataFrame | None = None,
        securities_df: pd.DataFrame | None = None,
        actions_df: pd.DataFrame | None = None,
        terminals_df: pd.DataFrame | None = None,
        industry_df: pd.DataFrame | None = None,
        financial_df: pd.DataFrame | None = None,
        shares_df: pd.DataFrame | None = None,
        benchmark_df: pd.DataFrame | None = None,
        source_manifest: dict[str, Any] | None = None,
        annual_supplement_df: pd.DataFrame | None = None,
        annual_supplement_source: dict[str, Any] | None = None,
        stock_codes: Iterable[str] | None = None,
        date_from: dt.date | str | None = None,
        date_to: dt.date | str | None = None,
    ) -> None:
        warnings: list[str] = []
        code_filter: set[str] | None = None
        if stock_codes is not None:
            code_filter = {str(c).strip() for c in stock_codes}
        d_from = as_date(date_from) if date_from is not None else None
        d_to = as_date(date_to) if date_to is not None else None
        prices_frame = _read(prices_df, prices_path)
        _required_cols(prices_frame, ("stock_code", "date", "open", "high", "low", "close"), "prices")
        if code_filter is not None:
            prices_frame = prices_frame[prices_frame["stock_code"].astype(str).isin(code_filter)]
        if d_from is not None or d_to is not None:
            dates_series = prices_frame["date"].map(as_date)
            mask = pd.Series(True, index=prices_frame.index)
            if d_from is not None:
                mask &= dates_series >= d_from
            if d_to is not None:
                mask &= dates_series <= d_to
            prices_frame = prices_frame[mask]
        securities_frame = _read(securities_df, securities_path)
        if not securities_frame.empty:
            _required_cols(securities_frame, ("stock_code",), "securities")
            if code_filter is not None:
                securities_frame = securities_frame[securities_frame["stock_code"].astype(str).isin(code_filter)]
        actions_frame = _read(actions_df, actions_path)
        if not actions_frame.empty:
            if code_filter is not None and "stock_code" in actions_frame.columns:
                actions_frame = actions_frame[actions_frame["stock_code"].astype(str).isin(code_filter)]
            if "event_date" in actions_frame.columns and (d_from is not None or d_to is not None):
                ev_dates = actions_frame["event_date"].map(as_date)
                mask = pd.Series(True, index=actions_frame.index)
                if d_from is not None:
                    mask &= ev_dates >= d_from
                if d_to is not None:
                    mask &= ev_dates <= d_to
                actions_frame = actions_frame[mask]
        terminals_frame = _read(terminals_df, terminals_path)
        if not terminals_frame.empty and code_filter is not None and "stock_code" in terminals_frame.columns:
            terminals_frame = terminals_frame[terminals_frame["stock_code"].astype(str).isin(code_filter)]
        industry_frames = []
        if industry_df is not None:
            industry_frames.append(industry_df)
        else:
            ind = _read(None, industry_path)
            if not ind.empty:
                industry_frames.append(ind)
            ind2 = _read(None, industry_new_scope_path)
            if not ind2.empty:
                industry_frames.append(ind2)
        industry_frame = pd.concat(industry_frames, ignore_index=True) if industry_frames else pd.DataFrame()
        if not industry_frame.empty and code_filter is not None and "stock_code" in industry_frame.columns:
            industry_frame = industry_frame[industry_frame["stock_code"].astype(str).isin(code_filter)]
        financial_frame = _read(financial_df, financial_path)
        if not financial_frame.empty and code_filter is not None and "stock_code" in financial_frame.columns:
            financial_frame = financial_frame[financial_frame["stock_code"].astype(str).isin(code_filter)]
        # Optional derived annual-metric supplement (Baostock original-report
        # ratios).  Only loaded when the staging directory explicitly contains
        # the file, so canonical staging keeps its snapshot hash unchanged.
        # A caller may alternatively hand in ``annual_supplement_df`` (plus
        # ``annual_supplement_source`` provenance) to reuse the exact same row
        # cleaning/filter semantics without a temporary parquet file.
        supp_frame: pd.DataFrame | None = None
        supp_path: Path | None = None
        if annual_supplement_df is not None:
            supp_frame = annual_supplement_df
        elif annual_supplement_path is not None and Path(annual_supplement_path).is_file():
            supp_path = Path(annual_supplement_path)
            supp_frame = pd.read_parquet(supp_path)
        annual_supplement: list[dict[str, Any]] = []
        supplied_source = annual_supplement_source
        annual_supplement_source: dict[str, Any] = {"present": False, "n_rows": 0}
        if supp_frame is not None:
            for _, row in supp_frame.iterrows():
                rec: dict[str, Any] = {}
                for col in supp_frame.columns:
                    v = row[col]
                    try:
                        if pd.isna(v):
                            rec[str(col)] = None
                            continue
                    except (TypeError, ValueError):
                        pass
                    if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
                        rec[str(col)] = v.isoformat()
                    elif hasattr(v, "item"):
                        rec[str(col)] = v.item()
                    else:
                        rec[str(col)] = v
                rec["stock_code"] = str(rec.get("stock_code") or "").strip()
                if not rec["stock_code"]:
                    continue
                if code_filter is not None and rec["stock_code"] not in code_filter:
                    continue
                annual_supplement.append(rec)
            base_source: dict[str, Any] = {
                "present": bool(annual_supplement),
                "n_rows": len(annual_supplement),
                "policy": "fill_missing_target_year_metrics_only",
                "never_overwrites_alpha": True,
                "sources": sorted({str(r.get("source") or "") for r in annual_supplement}),
                "derivation": sorted({
                    str(r.get("derivation_version") or "") for r in annual_supplement
                    if r.get("derivation_version")
                }),
            }
            if supplied_source is not None:
                # Caller-supplied provenance (e.g. the DuckDB reader): keep its
                # keys, but the actually loaded rows always own present/n_rows
                # and the shared policy fields.
                merged_source = dict(supplied_source)
                for key, value in base_source.items():
                    merged_source.setdefault(key, value)
                merged_source["present"] = base_source["present"]
                merged_source["n_rows"] = base_source["n_rows"]
                annual_supplement_source = merged_source
            elif supp_path is not None:
                annual_supplement_source = {
                    "file": supp_path.name,
                    "sha256": hashlib.sha256(supp_path.read_bytes()).hexdigest(),
                    **base_source,
                }
            else:
                annual_supplement_source = {"file": "annual_supplement_df", **base_source}
        shares_frame = _read(shares_df, shares_path)
        if not shares_frame.empty:
            if code_filter is not None and "stock_code" in shares_frame.columns:
                shares_frame = shares_frame[shares_frame["stock_code"].astype(str).isin(code_filter)]
            if "effective_date" in shares_frame.columns and d_to is not None:
                eff = shares_frame["effective_date"].map(as_date)
                shares_frame = shares_frame[eff <= d_to]
        benchmark_frame = _read(benchmark_df, benchmark_path)
        if (
            not benchmark_frame.empty
            and "trade_date" in benchmark_frame.columns
            and (d_from is not None or d_to is not None)
        ):
            bt = benchmark_frame["trade_date"].map(as_date)
            mask = pd.Series(True, index=benchmark_frame.index)
            if d_from is not None:
                mask &= bt >= d_from - dt.timedelta(days=10)
            if d_to is not None:
                mask &= bt <= d_to
            benchmark_frame = benchmark_frame[mask]
        if code_filter is not None or d_from is not None or d_to is not None:
            warnings.append(
                "subset_loaded:"
                + ";".join([
                    f"codes={len(code_filter)}" if code_filter is not None else "codes=all",
                    f"from={d_from}" if d_from is not None else "from=all",
                    f"to={d_to}" if d_to is not None else "to=all",
                ])
            )

        # ── 逐股状态可用性（P0 R1：不能数据集级 any；每只股票须有自身逐行 status_known 证据）──
        def _known_bool(v: Any) -> bool:
            if v is None:
                return False
            try:
                if pd.isna(v):
                    return False
            except (TypeError, ValueError):
                pass
            return str(v).strip().lower() in ("true", "1", "t", "yes")

        all_price_codes = sorted({str(c).strip() for c in prices_frame["stock_code"].dropna().unique()})
        has_status_col = "status_known" in prices_frame.columns
        st_known_codes: set[str] = set()
        suspend_known_codes: set[str] = set()
        st_any_st_true = False
        if not prices_frame.empty and "stock_code" in prices_frame.columns:
            tmp_status = prices_frame[["stock_code"]].copy()
            tmp_status["_known"] = (
                prices_frame["status_known"].map(_known_bool) if has_status_col
                else pd.Series(False, index=prices_frame.index)
            )
            tmp_status["_st"] = (
                pd.to_numeric(prices_frame["is_st"], errors="coerce")
                if "is_st" in prices_frame.columns else pd.Series(float("nan"), index=prices_frame.index)
            )
            tmp_status["_tr"] = (
                pd.to_numeric(prices_frame["tradestatus"], errors="coerce")
                if "tradestatus" in prices_frame.columns else pd.Series(float("nan"), index=prices_frame.index)
            )
            tmp_status["stock_code"] = tmp_status["stock_code"].astype(str)
            for code, grp in tmp_status.groupby("stock_code"):
                if not bool(grp["_known"].all()):
                    continue
                if grp["_st"].notna().all():
                    st_known_codes.add(str(code))
                if grp["_tr"].notna().all():
                    suspend_known_codes.add(str(code))
            st_any_st_true = bool((tmp_status["_st"].fillna(0) > 0).any())
        n_price_codes = len(all_price_codes)
        n_st_known = len(st_known_codes)
        n_susp_known = len(suspend_known_codes)
        st_status_available = bool(n_price_codes > 0 and n_st_known > 0)
        suspend_status_available = bool(n_price_codes > 0 and n_susp_known > 0)
        status_gap_warnings: list[str] = []
        if not st_status_available:
            if has_status_col and st_any_st_true:
                status_gap_warnings.append("ST_STATUS_PARTIAL")
            status_gap_warnings.append("ST_STATUS_UNAVAILABLE")
        elif n_st_known < n_price_codes:
            status_gap_warnings.append(f"ST_STATUS_PARTIAL:{n_st_known}/{n_price_codes}")
        if not suspend_status_available:
            if has_status_col and n_price_codes and n_susp_known > 0:
                status_gap_warnings.append("SUSPEND_STATUS_PARTIAL")
            status_gap_warnings.append("SUSPEND_STATUS_UNAVAILABLE")
        elif n_susp_known < n_price_codes:
            status_gap_warnings.append(f"SUSPEND_STATUS_PARTIAL:{n_susp_known}/{n_price_codes}")
        warnings.extend(status_gap_warnings)

        # ── 证券/状态 ─────────────────────────────────────────────────
        securities: dict[str, SecurityInfo] = {}
        listing_dates: dict[str, dt.date | None] = {}
        for _, row in securities_frame.iterrows():
            code = str(_clean(row.get("stock_code")) or "").strip()
            if not code:
                continue
            # 真实 staging：listing_date 可能为空，但 ipo_date 有值（退市/非上市股需要 fallback）
            listing = as_date(_pick(row, "listing_date", "ipo_date", "db_listing_date"))
            delisting = as_date(_pick(row, "out_date", "delisting_date"))
            exchange = str(_pick(row, "exchange") or "")
            board = str(_pick(row, "board") or _board_from_code(code, exchange))
            listing_dates[code] = listing
            securities[code] = SecurityInfo(
                stock_code=code, name=str(_pick(row, "bs_name", "name") or ""),
                exchange=exchange, board=board, listing_date=listing, delisting_date=delisting,
                status_intervals=(), instrument_type="stock", source="staging:security_basic",
            )
        # 行情中出现但证券表没有的代码 → 不能进入 as-of universe（缺身份）；警告
        price_codes = sorted({str(c).strip() for c in prices_frame["stock_code"].dropna().unique()})
        unknown_codes = [c for c in price_codes if c not in securities]
        if unknown_codes:
            warnings.append(f"prices_with_unknown_security_identity:{len(unknown_codes)}")
        # ST 区间由 security_daily 的 is_st 日频列压缩成连续区间（仅作 as-of 资格近似；权威源可替换）
        st_map: dict[str, list[tuple[dt.date, dt.date]]] = {}
        if "is_st" in prices_frame.columns:
            tmp = prices_frame[["stock_code", "date", "is_st"]].copy()
            tmp["date"] = tmp["date"].map(as_date)
            tmp["stock_code"] = tmp["stock_code"].astype(str)
            tmp = tmp.sort_values(["stock_code", "date"])
            for code, grp in tmp.groupby("stock_code"):
                active = grp[grp["is_st"].fillna(0).astype(float) > 0]
                dates = sorted(set(active["date"].dropna()))
                if not dates:
                    continue
                ranges: list[tuple[dt.date, dt.date]] = []
                start = prev = dates[0]
                for day in dates[1:]:
                    # 相邻 ST 日中若有 >10 个自然日的空档（长期停牌/数据缺口）则分段；否则并段
                    if (day - prev).days > 10:
                        ranges.append((start, prev))
                        start = day
                    prev = day
                ranges.append((start, prev))
                st_map[code] = ranges
        for code, info in list(securities.items()):
            if code in st_map:
                securities[code] = SecurityInfo(
                    stock_code=info.stock_code, name=info.name, exchange=info.exchange,
                    board=info.board, listing_date=info.listing_date,
                    delisting_date=info.delisting_date, instrument_type=info.instrument_type,
                    source=info.source,
                    status_intervals=tuple(
                        StatusInterval(code, "st", d1, d2 + dt.timedelta(days=1), True, source="staging:is_st_daily_approx")
                        for d1, d2 in st_map[code]
                    ),
                )

        # ── 原始行情 ──────────────────────────────────────────────────
        have_limit_cols = all(c in prices_frame.columns for c in ("up_limit", "down_limit"))
        prices: dict[str, list[PriceBar]] = {}
        for _, row in prices_frame.iterrows():
            code = str(_clean(row.get("stock_code"))).strip()
            day = as_date(_pick(row, "date", "trade_date"))
            if day is None:
                continue
            adjustflag = _clean(row.get("adjustflag"))
            adjust = "raw" if adjustflag is None else str(adjustflag).strip().lower()
            if adjust not in ("3", "raw", "none", "unadjusted"):
                raise RawPriceRequiredError(
                    f"staging prices for {code} {day} has adjustflag={adjustflag!r}; qfq/hfq not allowed"
                )
            pre_close = _clean(row.get("preclose")) if "preclose" in prices_frame.columns else _clean(row.get("pre_close"))
            st_raw = _clean(row.get("is_st")) if "is_st" in prices_frame.columns else None
            tr_raw = _clean(row.get("tradestatus")) if "tradestatus" in prices_frame.columns else None
            if has_status_col:
                row_known = _known_bool(row.get("status_known"))
                if row_known:
                    is_st_val = bool(st_raw) if st_raw is not None else None
                    tr_val = int(tr_raw) if tr_raw is not None else 0
                else:
                    # 未知行：is_st/tradestatus 一律未知（即使源里硬编码 0/1 也不采信）
                    is_st_val = None
                    tr_val = 0
            else:
                # 旧 fixture 无 status_known 列：保留数值仅供 legacy is_st 区间适配；
                # 逐股 known 集合为空 → 引擎 fail-closed（U），不得当已核实非ST/可交易。
                row_known = False
                is_st_val = bool(st_raw) if st_raw is not None else None
                tr_val = int(tr_raw) if tr_raw is not None else 0
            is_st = is_st_val if is_st_val is not None else False
            board = securities.get(code).board if code in securities else _board_from_code(code)
            u = _clean(row.get("up_limit")) if "up_limit" in prices_frame.columns else None
            d = _clean(row.get("down_limit")) if "down_limit" in prices_frame.columns else None
            if u is None or d is None:
                if not derive_limits or pre_close is None:
                    u, d = None, None
                else:
                    listing = listing_dates.get(code)
                    if listing is not None and listing == day:
                        u, d = None, None  # IPO 首日通常无涨跌幅：fail-closed 不推导
                    else:
                        u, d = limit_prices(board, is_st, float(pre_close))
            prices.setdefault(code, []).append(PriceBar(
                stock_code=code, trade_date=day,
                open=float(_clean(row.get("open"))), high=float(_clean(row.get("high"))),
                low=float(_clean(row.get("low"))), close=float(_clean(row.get("close"))),
                pre_close=float(pre_close) if pre_close is not None else None,
                volume=_clean(row.get("volume")), turnover=_clean(_pick(row, "amount", "turnover")),
                tradestatus=tr_val, is_st=is_st_val, up_limit=float(u) if u is not None else None,
                down_limit=float(d) if d is not None else None,
                adjust="raw", source="staging:security_daily",
                status_known=row_known, status_source=str(_pick(row, "status_source") or ""),
            ))
        if not have_limit_cols:
            warnings.append("limits_derived_from_preclose_and_board_st_approx")
        else:
            warnings.append("limits_from_staging_columns")

        # ── 公司行动 ─────────────────────────────────────────────────
        actions: list[CorporateActionEvent] = []
        if not actions_frame.empty:
            _required_cols(actions_frame, ("stock_code", "event_date"), "actions")
            for _, row in actions_frame.iterrows():
                code = str(_clean(row.get("stock_code"))).strip()
                day = as_date(_clean(row.get("event_date")))
                if day is None or not code:
                    continue
                flags_raw = _clean(row.get("flags"))
                if isinstance(flags_raw, str):
                    flags = tuple(f for f in flags_raw.split(";") if f)
                elif isinstance(flags_raw, (list, tuple)):
                    flags = tuple(str(f) for f in flags_raw)
                else:
                    flags = ()
                actions.append(CorporateActionEvent(
                    stock_code=code, event_date=day,
                    cash_per_share=float(_clean(row.get("cash_per_share")) or 0.0),
                    bonus_per_share=float(_clean(row.get("bonus_per_share")) or 0.0),
                    transfer_per_share=float(_clean(row.get("transfer_per_share")) or 0.0),
                    rights_ratio=_clean(row.get("rights_ratio")),
                    rights_price=_clean(row.get("rights_price")),
                    share_event_class=str(_clean(row.get("share_event_class")) or "none"),
                    status=str(_clean(row.get("status")) or "complete"),
                    flags=flags,
                    xdxr_fenhong=_clean(row.get("xdxr_fenhong")),
                    xdxr_songzhuangu=_clean(row.get("xdxr_songzhuangu")),
                    announcement_date=as_date(_clean(row.get("announcement_date"))),
                    evidence_id=f"ledger:{code}:{day.isoformat()}",
                ))

        # ── 终局 ─────────────────────────────────────────────────────
        terminals: dict[str, TerminalInfo] = {}
        if not terminals_frame.empty:
            _required_cols(terminals_frame, ("stock_code", "settlement_status"), "terminals")
            for _, row in terminals_frame.iterrows():
                code = str(_clean(row.get("stock_code"))).strip()
                if not code:
                    continue
                status = str(_clean(row.get("settlement_status")) or "delist_settlement_missing")
                typ = _clean(row.get("settlement_type"))
                terminals[code] = TerminalInfo(
                    stock_code=code, settlement_status=status,
                    settlement_type=str(typ) if typ else None,
                    offer_price=_clean(row.get("offer_price")),
                    swap_ratio=_clean(row.get("swap_ratio")),
                    successor_price=_clean(row.get("successor_price")),
                    cash_per_old_share=_clean(row.get("cash_per_old_share")),
                    successor_code=_clean(row.get("successor_code")),
                    evidence_id=f"terminal:{code}",
                )

        # ── 行业观察 ─────────────────────────────────────────────────
        industry: list[IndustryObservation] = []
        industry_quarantined_rows = 0
        industry_quarantine_reasons: Counter[str] = Counter()
        if not industry_frame.empty:
            _required_cols(industry_frame, ("stock_code", "taxonomy", "report_date", "available_at", "level1_code"), "industry")
            for _, row in industry_frame.iterrows():
                code = str(_clean(row.get("stock_code"))).strip()
                rep = as_date(_clean(row.get("report_date")))
                avail = as_datetime(_clean(row.get("available_at")))
                if not code or rep is None or avail is None:
                    continue
                cert_val = _clean(row.get("certified")) if "certified" in industry_frame.columns else None
                certified = bool(cert_val) if cert_val is not None else bool(certify_industry)
                basis = str(_pick(row, "availability_basis") or "").strip().lower()
                statutory_deadline = as_date(_pick(row, "statutory_deadline", "statutory_deadline_date"))
                actual_announcement_at = as_datetime(
                    _pick(row, "actual_announcement_at", "actual_announcement", "announcement_at", "actual_frd_at")
                )
                ann_ref = str(_pick(row, "announcement_evidence_ref", "actual_announcement_ref", "evidence_ref") or "").strip()
                # P 白名单 basis 必须带三件证据列；缺列/缺值 → 逐行隔离（不整表崩溃），不进入 industry。
                if basis in PIT_VERIFIED_INDUSTRY_BASES:
                    missing = []
                    if statutory_deadline is None:
                        missing.append("statutory_deadline")
                    if actual_announcement_at is None:
                        missing.append("actual_announcement_at")
                    if not ann_ref:
                        missing.append("announcement_evidence_ref")
                    if missing:
                        industry_quarantined_rows += 1
                        industry_quarantine_reasons["missing:" + "+".join(missing)] += 1
                        continue
                try:
                    obs = IndustryObservation(
                        stock_code=code,
                        taxonomy=str(_clean(row.get("taxonomy")) or "capco_association"),
                        taxonomy_version=str(_clean(row.get("taxonomy_version")) or "capco_association_v1"),
                        level1_code=_clean(row.get("level1_code")), level1_name=_clean(row.get("level1_name")),
                        level2_code=_clean(row.get("level2_code")), level2_name=_clean(row.get("level2_name")),
                        report_date=rep, available_at=avail, certified=certified,
                        source=str(_clean(row.get("source")) or "staging:industry"),
                        membership_kind=str(_clean(row.get("membership_kind")) or "period_tag"),
                        effective_from=as_date(_clean(row.get("effective_from"))),
                        effective_to=as_date(_clean(row.get("effective_to"))),
                        available_at_precision=str(_clean(row.get("available_at_precision")) or "date_only_conservative"),
                        disclosure_source=str(_clean(row.get("disclosure_source")) or ""),
                        evidence_id=f"industry:{code}:{rep.isoformat()}:{_clean(row.get('source')) or ''}",
                        availability_basis=basis,
                        statutory_deadline=statutory_deadline,
                        actual_announcement_at=actual_announcement_at,
                        announcement_evidence_ref=ann_ref,
                    )
                except DataContractError as exc:
                    industry_quarantined_rows += 1
                    industry_quarantine_reasons["invalid:" + str(exc)[:120]] += 1
                    continue
                industry.append(obs)
        if industry_quarantined_rows:
            warnings.append(f"industry_rows_quarantined_incomplete_or_invalid_evidence:{industry_quarantined_rows}")
        if industry:
            n_certified = sum(1 for o in industry if o.certified)
            n_pit_verified = sum(1 for o in industry if o.pit_verified)
            if n_certified == 0:
                warnings.append("industry_certified_default_false__p_panel_requires_root_certification")
            elif n_pit_verified == 0:
                warnings.append("industry_certified_true_but_availability_basis_not_verified")
            elif n_pit_verified < n_certified:
                warnings.append("industry_certified_partial_availability_basis_verification")
            if certify_industry and n_pit_verified == 0:
                warnings.append("certify_industry_ignored_basis_not_verified")

        # ── 财务版本 / 股本 ───────────────────────────────────────────
        financial: list[FinancialObservation] = []
        # L-only descriptive ledger: annual not_mapped derived fields
        # (interest_bearing_debt/capex) kept OUTSIDE the PIT ledger and snapshot.
        financial_latest_only: list[FinancialObservation] = []
        financial_excluded_rows = 0
        financial_exclusion_reasons: Counter[str] = Counter()
        if not financial_frame.empty:
            _required_cols(
                financial_frame,
                (
                    "stock_code", "statement", "report_date", "field_name", "value", "available_at",
                    "observation_kind", "usable_pit_candidate", "period_report_flag", "review_status",
                    "ambiguous_same_day", "quarantine_reason", "first_disclosure_status",
                ),
                "financial",
            )
            if financial_frame["observation_kind"].map(_clean).isna().any():
                raise DataContractError(
                    "financial staging has rows with empty observation_kind; cannot distinguish annual/express/forecast"
                )
            for _, row in financial_frame.iterrows():
                code = str(_clean(row.get("stock_code"))).strip()
                rep = as_date(_clean(row.get("report_date")))
                avail = as_datetime(_clean(row.get("available_at")))
                field = _clean(row.get("field_name"))
                kind = str(_clean(row.get("observation_kind")) or "").strip().lower()
                if kind not in OBSERVATION_KINDS:
                    raise DataContractError(
                        f"financial staging row {code} {rep} has unknown observation_kind={kind!r}; "
                        f"allowed {OBSERVATION_KINDS}"
                    )
                if not code or rep is None or avail is None or not field:
                    continue
                # P1 R5：root 新增隔离/歧义/可用候选标记必须被消费；只允许 usable candidate +
                # review_status=usable_pit_candidate + official/later periodic + 非 quarantine/ambiguous。
                usable = _known_bool(row.get("usable_pit_candidate"))
                ambiguous = _known_bool(row.get("ambiguous_same_day"))
                quarantine_flag = _known_bool(row.get("quarantine")) if "quarantine" in financial_frame.columns else False
                quarantine_reason = str(_clean(row.get("quarantine_reason")) or "").strip()
                review_status = str(_clean(row.get("review_status")) or "").strip().lower()
                period_flag = str(_clean(row.get("period_report_flag")) or "").strip().lower()
                first_disc = str(_clean(row.get("first_disclosure_status")) or "").strip().lower()
                mismatch_raw = (
                    _clean(row.get("cninfo_report_period_mismatch"))
                    if "cninfo_report_period_mismatch" in financial_frame.columns else None
                )
                mismatch_flag = None if mismatch_raw is None else _known_bool(mismatch_raw)
                excl_reasons: list[str] = []
                if not usable:
                    excl_reasons.append("not_usable_pit_candidate")
                if quarantine_flag or quarantine_reason:
                    excl_reasons.append("quarantine")
                if ambiguous:
                    excl_reasons.append("ambiguous_same_day")
                if review_status != "usable_pit_candidate":
                    excl_reasons.append("review_status_not_usable")
                if period_flag not in (
                    "official_periodic_report", "later_periodic_report",
                    "annual_report", "quarterly_report", "express_report", "forecast",
                ):
                    excl_reasons.append("period_report_not_official_or_later")
                if first_disc not in (
                    "original_confirmed", "first_observed_later_comparative",
                    "first_observed_earlier_than_frd", "not_applicable_later_version",
                    "unknown_frd_missing",
                    # task-51 CNINFO-corrected first-disclosure semantics:
                    "later_revision", "same_day_quarterly_prior_year",
                    "quarterly_prior_year_comparison", "later_quarterly_prior_year",
                    "cninfo_unverified",
                ):
                    excl_reasons.append("first_disclosure_quarantined_or_unknown")
                if kind not in ("annual_report", "quarterly_report", "interim_report"):
                    excl_reasons.append("observation_kind_not_periodic_report")
                if excl_reasons:
                    financial_excluded_rows += 1
                    for reason in excl_reasons:
                        financial_exclusion_reasons[reason] += 1
                    # Retain ONLY the explicitly allow-listed not_mapped derived
                    # annual fields for L descriptive reads; never for P/backtest,
                    # never added to the PIT ledger/snapshot, and exclusion counts
                    # above remain unchanged.
                    if (
                        not usable
                        and not quarantine_flag and not quarantine_reason
                        and not ambiguous
                        and review_status == "not_mapped"
                        and field in LATEST_ONLY_DERIVED_FIELDS
                        and kind == "annual_report"
                        and period_flag == "annual_report"
                        and _clean(row.get("value")) is not None
                    ):
                        val_lo = _clean(row.get("value"))
                        cert_lo = _clean(row.get("certified")) if "certified" in financial_frame.columns else None
                        financial_latest_only.append(FinancialObservation(
                            stock_code=code, statement=str(_clean(row.get("statement")) or "unknown"),
                            report_date=rep, field_name=str(field),
                            value=float(val_lo),
                            available_at=avail,
                            version_key=str(_clean(row.get("version_key")) or f"{code}:{rep}:{field}:{avail.isoformat()}"),
                            announcement_id=str(_clean(row.get("announcement_id")) or ""),
                            revision_kind=str(_clean(row.get("revision_kind")) or "original"),
                            certified=bool(cert_lo) if cert_lo is not None else False,
                            unit=_clean(row.get("unit")),
                            period_end=as_date(_clean(row.get("period_end"))),
                            version_order=int(_clean(row.get("version_order")) or 0),
                            source=LATEST_ONLY_DERIVED_SOURCE,
                            observation_kind=kind,
                            usable_pit_candidate=False,
                            period_report_flag=period_flag,
                            first_disclosure_status=first_disc,
                            review_status=review_status,
                            ambiguous_same_day=False,
                            quarantine_reason="",
                            quarantine=False,
                            cninfo_report_period_mismatch=mismatch_flag,
                        ))
                    continue
                val = _clean(row.get("value"))
                cert_val = _clean(row.get("certified")) if "certified" in financial_frame.columns else None
                financial.append(FinancialObservation(
                    stock_code=code, statement=str(_clean(row.get("statement")) or "unknown"),
                    report_date=rep, field_name=str(field),
                    value=float(val) if val is not None else None,
                    available_at=avail,
                    version_key=str(_clean(row.get("version_key")) or f"{code}:{rep}:{field}:{avail.isoformat()}"),
                    announcement_id=str(_clean(row.get("announcement_id")) or ""),
                    revision_kind=str(_clean(row.get("revision_kind")) or "original"),
                    certified=bool(cert_val) if cert_val is not None else False,
                    unit=_clean(row.get("unit")),
                    period_end=as_date(_clean(row.get("period_end"))),
                    version_order=int(_clean(row.get("version_order")) or 0),
                    source="staging:financial",
                    observation_kind=kind,
                    usable_pit_candidate=usable,
                    period_report_flag=period_flag,
                    first_disclosure_status=first_disc,
                    review_status=review_status,
                    ambiguous_same_day=ambiguous,
                    quarantine_reason=quarantine_reason,
                    quarantine=quarantine_flag,
                    cninfo_report_period_mismatch=mismatch_flag,
                ))
        if financial_excluded_rows:
            warnings.append(f"financial_rows_excluded_not_usable_pit_candidate:{financial_excluded_rows}")
        shares: list[ShareObservation] = []
        if not shares_frame.empty:
            _required_cols(shares_frame, ("stock_code", "effective_date", "total_shares", "available_at"), "shares")
            for _, row in shares_frame.iterrows():
                code = str(_clean(row.get("stock_code"))).strip()
                eff = as_date(_clean(row.get("effective_date")))
                avail = as_datetime(_clean(row.get("available_at")))
                tot = _clean(row.get("total_shares"))
                if not code or eff is None or avail is None or tot is None:
                    continue
                shares.append(ShareObservation(
                    stock_code=code, effective_date=eff, total_shares=float(tot),
                    available_at=avail, source="staging:shares",
                ))

        # ── 基准 ─────────────────────────────────────────────────────
        benchmark: dict[str, list[BenchmarkPoint]] = {}
        if not benchmark_frame.empty:
            _required_cols(benchmark_frame, ("index_code", "trade_date", "close"), "benchmark")
            for _, row in benchmark_frame.iterrows():
                bid = str(_clean(row.get("index_code")) or "").strip()
                day = as_date(_clean(row.get("trade_date")))
                close = _clean(row.get("close"))
                if not bid or day is None or close is None:
                    continue
                if benchmark_id is not None and bid != benchmark_id:
                    continue
                tr_val = _clean(row.get("is_total_return")) if "is_total_return" in benchmark_frame.columns else None
                tr = bool(tr_val) if tr_val is not None else bool(benchmark_is_total_return)
                benchmark.setdefault(bid, []).append(BenchmarkPoint(
                    benchmark_id=bid, trade_date=day, close=float(close),
                    open=float(_clean(row.get("open"))) if _clean(row.get("open")) is not None else None,
                    is_total_return=tr, source=str(_clean(row.get("source")) or "staging:benchmark"),
                    name=str(_clean(row.get("name")) or ""),
                ))
        if benchmark and not benchmark_is_total_return and not any(
            p.is_total_return for pts in benchmark.values() for p in pts
        ):
            warnings.append("benchmark_is_price_index_not_total_return")

        cal_dates = sorted({
            p.trade_date for rows in prices.values() for p in rows
        } | {
            p.trade_date for pts in benchmark.values() for p in pts
        })
        if not cal_dates:
            raise BacktestError("staging produced no trading dates (prices/benchmark empty)")
        if not securities:
            raise DataContractError("staging has no security master rows; as-of universe cannot be built")
        for code in price_codes:
            if code not in securities:
                # 价格行有、身份无：不伪造证券；保留价格但不进入 universe（会被显式披露）
                continue
        self.staging_warnings = warnings
        self.staging_sources = dict(source_manifest or {})
        super().__init__(
            calendar=cal_dates, securities=list(securities.values()), prices=prices,
            corporate_actions=actions, terminals=terminals, financial=financial,
            latest_only_derived_financial=financial_latest_only,
            industry=industry, shares=shares, benchmarks=benchmark,
            annual_metric_supplement=annual_supplement,
        )
        self.annual_supplement_source = annual_supplement_source
        self.st_status_available = st_status_available
        self.suspend_status_available = suspend_status_available
        self.st_known_codes = set(st_known_codes)
        self.suspend_known_codes = set(suspend_known_codes)
        self.status_gap_warnings = list(status_gap_warnings)
        self.financial_excluded_rows = int(financial_excluded_rows)
        self.financial_exclusion_reasons = dict(financial_exclusion_reasons)
        self.industry_quarantined_rows = int(industry_quarantined_rows)
        self.industry_quarantine_reasons = dict(industry_quarantine_reasons)

    def staging_manifest(self) -> dict[str, Any]:
        manifest = {
            "kind": "staging_parquet",
            "warnings": list(self.staging_warnings),
            "sources": dict(self.staging_sources),
            "snapshot": self.snapshot_manifest(),
        }
        if self.annual_supplement_source.get("present"):
            manifest["annual_metric_supplement"] = dict(self.annual_supplement_source)
        return manifest

    def annual_metric_supplement_manifest(self) -> dict[str, Any]:
        base = super().annual_metric_supplement_manifest()
        if base.get("present") and self.annual_supplement_source.get("present"):
            base = {**base, **{
                k: v for k, v in self.annual_supplement_source.items()
                if k in ("file", "sha256", "n_rows", "policy", "never_overwrites_alpha", "sources", "derivation")
            }}
        return base


def from_backtest_staging(
    root: str | Path,
    *,
    financial_path: str | Path | None = None,
    shares_path: str | Path | None = None,
    benchmark_id: str | None = None,
    benchmark_is_total_return: bool = False,
    derive_limits: bool = True,
    certify_industry: bool = False,
    stock_codes: Iterable[str] | None = None,
    date_from: dt.date | str | None = None,
    date_to: dt.date | str | None = None,
    annual_supplement_path: str | Path | None = None,
) -> StagingData:
    """读 root 的 ``.planning/.../backtest-staging/{prices,securities,actions,terminals,industry,shares,benchmark}.parquet``。

    真实十年 staging 的 prices 约 17.7M 行，Python 对象化全量很重；冒烟/单测用 ``stock_codes``、
    ``date_from/date_to`` 做子集，并在 ``staging_warnings`` 标 ``subset_loaded``；全市场分年分批
    加载由 root 的导入任务负责（或后续向量化适配）。
    """
    r = Path(root)
    if annual_supplement_path is None:
        candidate = r / "annual_metric_supplement.parquet"
        if candidate.is_file():
            annual_supplement_path = candidate
    source_manifest: dict[str, Any] = {"staging_root": str(r), "layout": "backtest-staging"}
    if annual_supplement_path is not None and Path(annual_supplement_path).is_file():
        source_manifest["annual_metric_supplement_file"] = {
            "path": str(Path(annual_supplement_path).name),
            "sha256": hashlib.sha256(Path(annual_supplement_path).read_bytes()).hexdigest(),
        }
    overlay_manifest = r / "actions_official_overlay_manifest.json"
    if overlay_manifest.is_file():
        try:
            om = json.loads(overlay_manifest.read_text(encoding="utf-8"))
            actual_actions = r / "actions.parquet"
            if not actual_actions.is_file():
                raise DataContractError(
                    "actions overlay manifest present but actions.parquet is missing"
                )
            actual_actions_sha = hashlib.sha256(actual_actions.read_bytes()).hexdigest()
            claimed_actions_sha = om.get("staging_actions_sha256")
            if not claimed_actions_sha or claimed_actions_sha != actual_actions_sha:
                raise DataContractError(
                    "actions overlay hash mismatch: manifest says "
                    f"{claimed_actions_sha!r}, actual actions.parquet is {actual_actions_sha}"
                )
            source_manifest["actions_official_overlay"] = {
                "file": overlay_manifest.name,
                "manifest_sha256": hashlib.sha256(overlay_manifest.read_bytes()).hexdigest(),
                "actions_sha256": actual_actions_sha,
                "hash_verified": True,
                "source": om.get("source"),
                "rule": om.get("rule"),
                "overrides": om.get("overrides"),
                "same": om.get("same"),
                "override": om.get("override"),
                "official_sha256": om.get("official_sha256"),
                "fetched_codes": om.get("fetched_codes"),
                "official_rows": om.get("official_rows"),
                "holder_skips": om.get("holder_skips"),
                # Breakdown for merged overlays (CNINFO official + Sina public
                # disclosure mirror); kept verbatim from the pinned manifest.
                "sources": om.get("sources"),
                "cninfo": om.get("cninfo"),
                "sina": om.get("sina"),
                "holder_class_dividends": om.get("holder_class_dividends"),
                "placeholder_dedup": om.get("placeholder_dedup"),
            }
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    terminal_manifest = r / "terminal_settlements_manifest.json"
    if terminal_manifest.is_file():
        try:
            tm = json.loads(terminal_manifest.read_text(encoding="utf-8"))
            if tm.get("present"):
                actual_terminals = r / "terminals.parquet"
                if not actual_terminals.is_file():
                    raise DataContractError(
                        "terminal settlement manifest present but terminals.parquet is missing"
                    )
                actual_term_sha = hashlib.sha256(actual_terminals.read_bytes()).hexdigest()
                actual_term = pd.read_parquet(actual_terminals)
                if "settlement_status" not in actual_term.columns:
                    raise DataContractError("terminals.parquet lacks settlement_status")
                status = actual_term["settlement_status"].astype(str)
                n_total = int(len(actual_term))
                n_settled_actual = int((status == "settled").sum())
                type_col = (
                    actual_term["settlement_type"].astype(str)
                    if "settlement_type" in actual_term.columns else pd.Series([""] * n_total)
                )
                n_swap_actual = int(((status == "settled") & (type_col == "swap_merger")).sum())
                n_cash_actual = int(((status == "settled") & (type_col == "cash_offer")).sum())
                n_left_actual = int((status != "settled").sum())
                settled_codes_actual = sorted(
                    actual_term.loc[status == "settled", "stock_code"].astype(str).tolist()
                )
                settled_codes_manifest = sorted(
                    str(x.get("stock_code")) for x in (tm.get("settled") or [])
                )
                mismatches: list[str] = []
                if actual_term_sha != tm.get("terminals_sha256"):
                    mismatches.append(
                        f"terminals sha manifest={tm.get('terminals_sha256')!r} actual={actual_term_sha}"
                    )
                if n_total != int(tm.get("n_total", -1)):
                    mismatches.append(f"n_total manifest={tm.get('n_total')} actual={n_total}")
                if n_settled_actual != int(tm.get("n_settled_override", -1)):
                    mismatches.append(
                        f"n_settled manifest={tm.get('n_settled_override')} actual={n_settled_actual}"
                    )
                if n_swap_actual != int(tm.get("n_swap", -1)):
                    mismatches.append(f"n_swap manifest={tm.get('n_swap')} actual={n_swap_actual}")
                if n_cash_actual != int(tm.get("n_cash_offer", -1)):
                    mismatches.append(
                        f"n_cash_offer manifest={tm.get('n_cash_offer')} actual={n_cash_actual}"
                    )
                if n_left_actual != int(tm.get("n_left_missing", -1)):
                    mismatches.append(
                        f"n_left_missing manifest={tm.get('n_left_missing')} actual={n_left_actual}"
                    )
                if settled_codes_manifest != settled_codes_actual:
                    mismatches.append(
                        f"settled codes manifest={settled_codes_manifest} actual={settled_codes_actual}"
                    )
                if mismatches:
                    raise DataContractError(
                        "terminal settlement manifest does not match actual terminals.parquet: "
                        + "; ".join(mismatches)
                    )
                source_manifest["terminal_settlements"] = {
                    "file": terminal_manifest.name,
                    "manifest_sha256": hashlib.sha256(terminal_manifest.read_bytes()).hexdigest(),
                    "terminals_sha256": actual_term_sha,
                    "hash_verified": True,
                    "counts_verified": True,
                    "policy": tm.get("policy"),
                    "n_total": n_total,
                    "n_settled_override": n_settled_actual,
                    "n_swap": n_swap_actual,
                    "n_cash_offer": n_cash_actual,
                    "n_left_missing": n_left_actual,
                    "settled": tm.get("settled"),
                    "sources": tm.get("sources"),
                }
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    return StagingData(
        prices_path=r / "prices.parquet",
        securities_path=r / "securities.parquet",
        actions_path=r / "actions.parquet",
        terminals_path=r / "terminals.parquet",
        industry_path=r / "industry.parquet",
        benchmark_path=r / "benchmark.parquet",
        financial_path=financial_path,
        annual_supplement_path=annual_supplement_path,
        shares_path=shares_path if shares_path is not None else r / "shares.parquet",
        benchmark_id=benchmark_id,
        benchmark_is_total_return=benchmark_is_total_return,
        derive_limits=derive_limits,
        certify_industry=certify_industry,
        stock_codes=stock_codes,
        date_from=date_from,
        date_to=date_to,
        source_manifest=source_manifest,
    )


def from_staging_root(
    root: str | Path,
    *,
    financial_path: str | Path | None = None,
    shares_path: str | Path | None = None,
    benchmark_id: str | None = None,
    benchmark_is_total_return: bool = False,
    derive_limits: bool = True,
    certify_industry: bool = False,
    stock_codes: Iterable[str] | None = None,
    date_from: dt.date | str | None = None,
    date_to: dt.date | str | None = None,
) -> StagingData:
    """自动发现 staging 目录并构造 StagingData（优先新 backtest-staging 布局，其次旧子目录）。"""
    r = Path(root)
    if (r / "prices.parquet").exists() or (r / "backtest-staging" / "prices.parquet").exists():
        base = r if (r / "prices.parquet").exists() else r / "backtest-staging"
        return from_backtest_staging(
            base, financial_path=financial_path, shares_path=shares_path,
            benchmark_id=benchmark_id, benchmark_is_total_return=benchmark_is_total_return,
            derive_limits=derive_limits, certify_industry=certify_industry,
            stock_codes=stock_codes, date_from=date_from, date_to=date_to,
        )
    return StagingData(
        prices_path=r / "security-backfill-staging" / "security_daily.parquet",
        securities_path=r / "security-backfill-staging" / "security_basic.parquet",
        actions_path=r / "actions-return-staging" / "corporate_action_ledger.parquet",
        terminals_path=r / "actions-return-staging" / "terminal_flags.parquet",
        industry_path=r / "industry-benchmark-staging" / "industry_capco_all.parquet",
        industry_new_scope_path=r / "industry-benchmark-staging" / "industry_capco_new_scope.parquet",
        benchmark_path=r / "industry-benchmark-staging" / "benchmark_price_daily.parquet",
        financial_path=financial_path,
        shares_path=shares_path,
        benchmark_id=benchmark_id,
        benchmark_is_total_return=benchmark_is_total_return,
        derive_limits=derive_limits,
        certify_industry=certify_industry,
        stock_codes=stock_codes,
        date_from=date_from,
        date_to=date_to,
        source_manifest={"staging_root": str(r)},
    )
