"""行业面板扩展指标（9 项）：长周期个股收益/正收益占比、PE/PB 10 年日频分位、TTM 对齐。

本模块只被 ``industry_panel.compute_industry_panel`` 在 A/L 描述性模式下调用；P（认证候选）
路径保持旧 16 指标输出不变。

口径（与 PLAN §1 一致；研究用近似，非官方认证 PIT，不可回测）：
- 5/10 年个股收益：as-of 成员自 ``as_of - N 年``（同一月日；非交易日取其后首个交易日）开盘
  买入到 as-of 价日收盘的区间总回报；单一实现复用 ``fundamentals.interval_total_return``
  （rights_policy=decline / bridge_to_next_tradable_bar / bridge_suspended_day_events=True，
  与 D4 执行假设同）。成员起点日须已上市（listing_date <= 起点交易日）；非 PROVABLE、无价、
  未上市均不入样；中位数/正收益比例只在 PROVABLE 样本上计算。幸存者偏差：成员是 as-of
  成员，窗口内已退市/已移出者不在样本内（details 披露）。
- PE/PB 10 年日频分位：窗口内每个交易日，以当日 15:00 在册总股本（A/L 都用当日 cutoff；
  shares 只受 effective_date/available_at<=当日 15:00 约束）与当日可见的最近一年年报
  归母净利润/归母权益（pnp>0 / equity>0 才入样）计算逐成员估值，取成员中位数得到日频
  中位序列（不是 5 个年末点近似）；当前值 = as_of 当日日频中位值（与日频序列同口径，
  不用旧 ``pe_median`` 分子），百分位 = <=当前值的日数/可用日数×100；可用日数 < 60 →
  null+insufficient_daily_history；加载窗
  起点晚于 10 年前锚点 → null+history_before_loaded_window（不造数）。年报选择复用
  ``fundamentals.annual_period_eligible`` + ``_pick_annual_field``（l_descriptive
  original-first；A 按当日 15:00 cutoff 可见版本，L 无 cutoff 取该财年最新可得）；当日
  最新可见财年尚未可见/无年报时回退至前 1–3 个财年；最新可见年报的 pnp/权益 <=0 或缺失
  时该成员当日不入样（不回退到更老的正值年份）。
- TTM 对齐：对 as-of 成员，固定 as_of=目标年+1 的 5-06；最新累计季报为 as-of 年 Q1（03-31）。
  TTM(as_of)=Q1(as_of年)+FY(目标年)-Q1(目标年)；TTM(一年前)=Q1(目标年)+FY(目标年-1)-
  Q1(目标年-1)。年报读取复用 ``annual_period_financial_at``（A cutoff+original-first；
  L 无 cutoff 最新可得）；季报读取走 ``financial_observations`` + 按 cutoff 可得 + 同一
  original-first 版本守卫 ``annual_l_latest_allowed``（first_disclosure_status /
  revision_kind / pit_candidate_usable）。任一所需项缺失→该成员不入样并计
  n_missing_quarter；一年前 TTM<=0 → 不入样并计 n_nonpositive_ttm_prev；中位数仅在
  两值可得且基期>0 的成员上计算。
"""

from __future__ import annotations

import bisect
import datetime as dt
import itertools
import warnings
from collections import Counter
from typing import Any

import numpy as np

from app.core.backtest.contracts import BacktestError, PanelMetric, median
from app.core.backtest.data import BacktestData
from app.core.backtest.fundamentals import (
    ANNUAL_FINANCIAL_POLICY_L,
    _parent_net_profit,
    _pick_annual_field,
    annual_l_latest_allowed,
    annual_period_eligible,
    annual_period_financial_at,
    interval_total_return,
)

EXTRA_METRIC_NAMES: tuple[str, ...] = (
    "industry_stock_long_run_return_median_5y",
    "industry_stock_long_run_return_median_10y",
    "industry_stock_positive_return_share_5y",
    "industry_stock_positive_return_share_10y",
    "pe_10y_daily_percentile",
    "pb_10y_daily_percentile",
    "leader_10y_stability",
    "profit_volatility_10y",
    "ttm_parent_np_yoy_median",
)
EXTRA_HISTORY_YEARS = 10
HISTORY_BEFORE_LOADED_WINDOW = "history_before_loaded_window"
INSUFFICIENT_DAILY_HISTORY = "insufficient_daily_history"
RETURN_POLICY = {
    "rights_policy": "decline",
    "suspension_action_policy": "bridge_to_next_tradable_bar",
    "bridge_suspended_day_events": True,
}
DAILY_ANNUAL_FALLBACK_YEARS = 3
TTM_QUARTER_OBSERVATION_KIND = "quarterly_report"


def minus_years(day: dt.date, years: int) -> dt.date:
    """同一月日回退 years 年；2 月 29 日回退到非闰年时退为 2 月 28 日。"""
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return dt.date(day.year - years, day.month, day.day - 1)


def _pm(
    name: str,
    value: float | None,
    *,
    unit: str,
    n_effective: int,
    n_total: int,
    reason: str | None = None,
) -> PanelMetric:
    if value is None:
        return PanelMetric(
            metric=name, value=None, unit=unit, n_effective=n_effective, n_total=n_total,
            null_reason=reason or "uncomputable", status="uncomputable",
        )
    return PanelMetric(
        metric=name, value=float(value), unit=unit, n_effective=n_effective, n_total=n_total,
        null_reason=None, status="ok",
    )


def _security_for(data: BacktestData, code: str) -> Any:
    getter = getattr(data, "security", None)
    if callable(getter):
        return getter(code)
    for sec in data.securities():
        if sec.stock_code == code:
            return sec
    return None


def _earliest_price_date(data: BacktestData) -> dt.date | None:
    """加载的价格窗起点（不是 calendar 首日：calendar 含 benchmark 提前 10 天）。

    真实/合成数据有 ``_prices``（按股票排序的 bar 列表）：取各股票首根 bar 的最小日期，
    O(股票数)；无该缓存时退回 trading_dates 首日（public 路径的最保守近似）。
    """
    prices = getattr(data, "_prices", None)
    if isinstance(prices, dict):
        firsts = [rows[0].trade_date for rows in prices.values() if rows]
        return min(firsts) if firsts else None
    dates = data.trading_dates()
    return dates[0] if dates else None


# ── 5/10 年个股区间总回报（与 D4 同一 interval_total_return 实现）────────────


def _long_run_return(
    data: BacktestData, group: list[dict[str, Any]], *, as_of_day: dt.date,
    price_day: dt.date, years: int,
) -> dict[str, Any]:
    """返回 {returns, info}；info 为 details 披露（n_effective/n_total/排除数/起止日/原因）。"""
    calendar = data.calendar()
    anchor = minus_years(as_of_day, years)
    n_total = len(group)
    info: dict[str, Any] = {
        "lookback_years": years,
        "start_anchor": anchor.isoformat(),
        "end_date": price_day.isoformat(),
        "n_total": n_total,
    }
    earliest = _earliest_price_date(data)
    if earliest is None or anchor < earliest:
        info.update({
            "start_date": None, "n_effective": 0, "n_not_listed_at_start": 0,
            "n_unprovable": 0, "n_missing": 0, "n_unprovable_by_reason": {},
            "loaded_history_sufficient": False,
            "reason": HISTORY_BEFORE_LOADED_WINDOW,
        })
        return {"returns": [], "info": info, "reason": HISTORY_BEFORE_LOADED_WINDOW}
    try:
        start_day = calendar.next_on_or_after(anchor)
    except BacktestError:
        info.update({
            "start_date": None, "n_effective": 0, "n_not_listed_at_start": 0,
            "n_unprovable": 0, "n_missing": 0, "n_unprovable_by_reason": {},
            "loaded_history_sufficient": False,
            "reason": HISTORY_BEFORE_LOADED_WINDOW,
        })
        return {"returns": [], "info": info, "reason": HISTORY_BEFORE_LOADED_WINDOW}
    info["start_date"] = start_day.isoformat()
    info["loaded_history_sufficient"] = True
    returns: list[float] = []
    n_not_listed = 0
    n_unprovable = 0
    n_missing = 0
    reasons: Counter[str] = Counter()
    for sm in group:
        code = str(sm["stock_code"])
        sec = _security_for(data, code)
        listing_date = getattr(sec, "listing_date", None) if sec is not None else None
        if listing_date is None or listing_date > start_day:
            n_not_listed += 1
            continue
        tr = interval_total_return(
            data, code, start_day, price_day, **RETURN_POLICY,
        )
        gross = tr.get("gross_return")
        if tr.get("status") == "PROVABLE" and isinstance(gross, (int, float)):
            returns.append(float(gross))
            continue
        reason = str(tr.get("reason") or "not_provable")
        reasons[reason] += 1
        if reason in ("missing_entry_bar", "price_tail_missing"):
            n_missing += 1
        else:
            n_unprovable += 1
    info.update({
        "n_effective": len(returns),
        "n_not_listed_at_start": n_not_listed,
        "n_unprovable": n_unprovable,
        "n_missing": n_missing,
        "n_unprovable_by_reason": dict(sorted(reasons.items())),
    })
    return {"returns": returns, "info": info, "reason": None}


# ── TTM 对齐（累计季报 Q1 + 年报 FY − 上年同期 Q1）────────────────────────


def _quarter_parent_np(
    data: BacktestData, code: str, report_date: dt.date, *,
    cutoff: dt.datetime | None, mode: str,
) -> float | None:
    """读取指定季报（quarterly_report）的 parent_net_profit，附 A cutoff 与版本守卫。

    版本守卫与 l_descriptive 年度 original-first 同一谓词（``annual_l_latest_allowed``）：
    仅 original_confirmed×first_observed/original/correction、same_day_quarterly_prior_year×
    first/original、later_revision×cninfo_report_period_mismatch is False；另要求
    pit_candidate_usable。L 无 cutoff 取最新版本；A cutoff=as_of 15:00。
    """
    rows = data.financial_observations(code, report_date)
    eligible = [
        obs for obs in rows
        if obs.field_name == "parent_net_profit"
        and obs.observation_kind == TTM_QUARTER_OBSERVATION_KIND
        and obs.pit_candidate_usable
        and annual_l_latest_allowed(obs)
        and (mode == "L" or cutoff is None or obs.available_at <= cutoff)
    ]
    if not eligible:
        return None
    chosen = max(eligible, key=lambda obs: obs.rank_key())
    return float(chosen.value) if chosen.value is not None else None


def _annual_parent_np(
    data: BacktestData, code: str, fiscal_year: int, *,
    cutoff: dt.datetime | None,
) -> float | None:
    """年度 FY 归母净利润：复用 annual_period_financial_at（A cutoff / L 最新，original-first）。"""
    obs, _prov = annual_period_financial_at(
        data, code, dt.date(fiscal_year, 12, 31), cutoff,
        fields=("parent_net_profit",),
        certified_only=False, allow_latest=True, annual_policy=None,
    )
    if not obs:
        return None
    pnp = _parent_net_profit(obs)
    return float(pnp) if pnp is not None else None


def _ttm_yoy(
    data: BacktestData, group: list[dict[str, Any]], *, mode: str, as_of_day: dt.date,
    eff_cutoff: dt.datetime | None,
) -> dict[str, Any]:
    as_of_year = as_of_day.year
    target_year = as_of_year - 1
    quarter_dates = {
        "q1_as_of_year": dt.date(as_of_year, 3, 31),
        "q1_target_year": dt.date(target_year, 3, 31),
        "q1_two_years_before": dt.date(target_year - 1, 3, 31),
    }
    annual_years = {
        "fy_target_year": target_year,
        "fy_two_years_before": target_year - 1,
    }
    n_total = len(group)
    cutoff = eff_cutoff if mode == "A" else None
    yoys: list[float] = []
    n_missing_quarter = 0
    n_nonpositive_prev = 0
    missing_inputs: Counter[str] = Counter()
    for sm in group:
        code = str(sm["stock_code"])
        q_cur = _quarter_parent_np(
            data, code, quarter_dates["q1_as_of_year"], cutoff=cutoff, mode=mode
        )
        q_prev = _quarter_parent_np(
            data, code, quarter_dates["q1_target_year"], cutoff=cutoff, mode=mode
        )
        q_prev2 = _quarter_parent_np(
            data, code, quarter_dates["q1_two_years_before"], cutoff=cutoff, mode=mode
        )
        fy_prev = _annual_parent_np(
            data, code, annual_years["fy_target_year"], cutoff=cutoff
        )
        fy_prev2 = _annual_parent_np(
            data, code, annual_years["fy_two_years_before"], cutoff=cutoff
        )
        values = {
            "q1_as_of_year": q_cur, "q1_target_year": q_prev,
            "q1_two_years_before": q_prev2, "fy_target_year": fy_prev,
            "fy_two_years_before": fy_prev2,
        }
        missing_keys = [k for k, v in values.items() if v is None]
        if missing_keys:
            n_missing_quarter += 1
            for key in missing_keys:
                missing_inputs[key] += 1
            continue
        assert q_cur is not None and q_prev is not None and q_prev2 is not None
        assert fy_prev is not None and fy_prev2 is not None
        ttm_now = q_cur + fy_prev - q_prev
        ttm_prev = q_prev + fy_prev2 - q_prev2
        if ttm_prev <= 0:
            n_nonpositive_prev += 1
            continue
        yoys.append(ttm_now / ttm_prev - 1.0)
    info: dict[str, Any] = {
        "as_of": as_of_day.isoformat(),
        "cutoff": cutoff.isoformat() if cutoff is not None else None,
        "quarters_used": {
            key: value.isoformat() for key, value in quarter_dates.items()
        },
        "annual_years_used": {
            key: f"{value}-12-31" for key, value in annual_years.items()
        },
        "ttm_now_definition": (
            "Q1(as_of_year)+FY(target_year)-Q1(target_year)"
        ),
        "ttm_previous_definition": (
            "Q1(target_year)+FY(target_year-1)-Q1(target_year-1)"
        ),
        "yoy_definition": "TTM(as_of)/TTM(one_year_before)-1; only TTM(one_year_before)>0",
        "version_guard": (
            "quarterly_report only; pit_candidate_usable + original-first "
            "(annual_l_latest_allowed: first_disclosure_status original_confirmed x "
            "revision_kind first_observed|original|correction; later_revision only when "
            "cninfo_report_period_mismatch is False); A cutoff=as_of 15:00; L no cutoff latest; "
            "annual FY via annual_period_financial_at (allow_latest=True; A cutoff; "
            "l_descriptive original-first)"
        ),
        "n_total": n_total,
        "n_effective": len(yoys),
        "n_missing_quarter": n_missing_quarter,
        "missing_input_counts": dict(sorted(missing_inputs.items())),
        "n_nonpositive_ttm_prev": n_nonpositive_prev,
        "membership_basis": "asof_cohort",
    }
    reason: str | None = None
    if not yoys:
        if n_missing_quarter == n_total and n_total > 0:
            reason = "missing_quarter_or_annual"
        elif n_nonpositive_prev > 0 and n_missing_quarter == 0:
            reason = "nonpositive_ttm_prev_denominator"
        else:
            reason = "no_effective_ttm_yoy"
    return {"yoy": yoys, "info": info, "reason": reason}


# ── PE/PB 10 年日频分位（按年向量化；仅保留日频中位序列的计数）────────────


def _close_array(
    data: BacktestData, code: str, days: list[dt.date], day_index: dict[dt.date, int]
) -> np.ndarray:
    arr = np.full(len(days), np.nan, dtype=np.float64)
    if not days:
        return arr
    bars = data.price_bars(code, days[0], days[-1])
    for bar in bars:
        col = day_index.get(bar.trade_date)
        if col is not None:
            arr[col] = float(bar.close)
    return arr


def _share_array(
    data: BacktestData, code: str, days: list[dt.date], *, allow_latest: bool,
) -> np.ndarray:
    """逐交易日 15:00 在册总股本（等价于 total_shares_at(day 15:00, allow_latest)）。

    真实/合成数据把 shares 存在 ``_shares_by_code``；有该缓存时用事件扫描（语义与
    total_shares_at 相同），没有时退回逐日 public API 调用（慢但同一口径）。
    """
    n_days = len(days)
    arr = np.full(n_days, np.nan, dtype=np.float64)
    if not days:
        return arr
    cache = getattr(data, "_shares_by_code", None)
    rows = cache.get(str(code)) if isinstance(cache, dict) else None
    if rows is None:
        for j, day in enumerate(days):
            cutoff = dt.datetime.combine(day, dt.time(15, 0))
            sh = data.total_shares_at(code, cutoff, allow_latest=allow_latest)
            if sh is not None:
                arr[j] = float(sh.total_shares)
        return arr
    events: list[tuple[dt.date, Any]] = []
    cutoff_time = dt.time(15, 0)
    for sh in rows:
        avail = sh.available_at
        avail_day = avail.date() if avail.time() <= cutoff_time else avail.date() + dt.timedelta(days=1)
        elig_day = max(sh.effective_date, avail_day)
        events.append((elig_day, sh))
    events.sort(key=lambda item: item[0])
    changes: list[tuple[int, float]] = []
    best_key: tuple[dt.date, dt.datetime] | None = None
    best_val: float | None = None
    for elig_day, group in itertools.groupby(events, key=lambda item: item[0]):
        for _, sh in group:
            key = (sh.effective_date, sh.available_at)
            if best_key is None or key > best_key:
                best_key = key
                best_val = float(sh.total_shares)
        col = bisect.bisect_left(days, elig_day)
        if col >= n_days or best_val is None:
            continue
        if changes and changes[-1][0] == col:
            changes[-1] = (col, best_val)
        else:
            changes.append((col, best_val))
    if not changes:
        return arr
    idxs = np.array([c[0] for c in changes], dtype=np.int64)
    vals = np.array([c[1] for c in changes], dtype=np.float64)
    pos = np.searchsorted(idxs, np.arange(n_days), side="right") - 1
    valid = pos >= 0
    arr[valid] = vals[pos[valid]]
    return arr


def _schedule_arrays(
    entry: tuple[str, Any], days: list[dt.date], n_days: int,
) -> tuple[np.ndarray, np.ndarray]:
    """把单财年字段的可见性安排转成逐日 (visible, value) 数组。

    entry: ("latest", value) 表示 L 无 cutoff（所有交易日可见）；
    ("asof", [(available_at, value_or_None), ...]) 表示 A 按当日 15:00 cutoff 可见的变更点。
    """
    kind, payload = entry
    if kind == "latest":
        vis = np.ones(n_days, dtype=bool)
        val = np.full(n_days, np.nan, dtype=np.float64)
        if payload is not None:
            val[:] = float(payload)
        return vis, val
    idxs: list[int] = []
    vals: list[float] = []
    for ts, value in payload:
        if ts.time() <= dt.time(15, 0):
            col = bisect.bisect_left(days, ts.date())
        else:
            col = bisect.bisect_right(days, ts.date())
        if col >= n_days:
            continue
        idxs.append(col)
        vals.append(float(value) if value is not None else float("nan"))
    vis = np.zeros(n_days, dtype=bool)
    val = np.full(n_days, np.nan, dtype=np.float64)
    if not idxs:
        return vis, val
    idx_arr = np.array(idxs, dtype=np.int64)
    val_arr = np.array(vals, dtype=np.float64)
    pos = np.searchsorted(idx_arr, np.arange(n_days), side="right") - 1
    vis = pos >= 0
    val[vis] = val_arr[pos[vis]]
    return vis, val


def _latest_visible_annual_array(
    data: BacktestData, code: str, *, mode: str, days: list[dt.date],
    day_index: dict[dt.date, int], year_slices: dict[int, tuple[int, int]],
    fy_list: list[int], field: str,
) -> np.ndarray:
    """逐交易日：当日可见的最近一年年报该字段值（最新财年不可得/未可见时回退前 1–3 财年）。"""
    n_days = len(days)
    result = np.full(n_days, np.nan, dtype=np.float64)
    schedules: dict[int, tuple[str, Any]] = {}
    for fy in fy_list:
        rows = data.financial_observations(code, dt.date(fy, 12, 31))
        eligible = [
            obs for obs in rows
            if obs.field_name == field
            and annual_period_eligible(obs, annual_policy=ANNUAL_FINANCIAL_POLICY_L)
        ]
        if not eligible:
            continue
        if mode == "L":
            chosen = _pick_annual_field(
                eligible, allow_latest=True, annual_policy=ANNUAL_FINANCIAL_POLICY_L
            )
            schedules[fy] = ("latest", chosen.value)
            continue
        ordered = sorted(eligible, key=lambda obs: obs.rank_key())
        changes: list[tuple[dt.datetime, float | None]] = []
        visible: list[Any] = []
        for ts, group in itertools.groupby(ordered, key=lambda obs: obs.available_at):
            visible.extend(group)
            chosen = _pick_annual_field(
                visible, allow_latest=False, annual_policy=ANNUAL_FINANCIAL_POLICY_L
            )
            changes.append((ts, chosen.value))
        schedules[fy] = ("asof", changes)
    if not schedules:
        return result
    fy_arrays = {
        fy: _schedule_arrays(entry, days, n_days) for fy, entry in schedules.items()
    }
    decided = np.zeros(n_days, dtype=bool)
    for year, (start, end) in year_slices.items():
        sl = slice(start, end)
        sub_result = result[sl]
        sub_decided = decided[sl]
        for rank in range(1, DAILY_ANNUAL_FALLBACK_YEARS + 1):
            fy = year - rank
            if fy not in fy_arrays:
                continue
            vis, val = fy_arrays[fy]
            sub_vis = vis[sl]
            fill = (~sub_decided) & sub_vis
            if fill.any():
                sub_result[fill] = val[sl][fill]
            sub_decided |= sub_vis
            if sub_decided.all():
                break
        if sub_decided.all():
            continue
    return result


def _daily_pe_pb_percentiles(
    data: BacktestData, group: list[dict[str, Any]], *, mode: str, as_of_day: dt.date,
    price_day: dt.date,
) -> tuple[dict[str, PanelMetric], dict[str, Any]]:
    calendar = data.calendar()
    anchor = minus_years(as_of_day, EXTRA_HISTORY_YEARS)
    n_members = len(group)
    earliest = _earliest_price_date(data)
    if earliest is None or anchor < earliest:
        loaded_days = (
            len(calendar.between(earliest, price_day))
            if earliest is not None and earliest <= price_day else 0
        )
        info = {
            "lookback_years": EXTRA_HISTORY_YEARS,
            "start_anchor": anchor.isoformat(),
            "window_start": None,
            "window_end": price_day.isoformat(),
            "loaded_window_sufficient": False,
            "days_in_window": loaded_days,
            "history_days_used": 0,
            "n_members": n_members,
            "current_pe_median": None,
            "current_pb_median": None,
            "current_source": "as_of_day_daily_median",
            "valuation_membership_basis": "asof_cohort",
            "valuation_shares_basis": (
                "total_shares_at(day 15:00); A allow_latest=False / L allow_latest=True; "
                "shares constrained by effective_date & available_at <= day 15:00"
            ),
            "valuation_earnings_basis": (
                "latest visible annual-report field at day 15:00 "
                "(A cutoff-aware version selection; L latest restated per fiscal year; "
                f"fallback up to {DAILY_ANNUAL_FALLBACK_YEARS} prior fiscal years; "
                "l_descriptive original-first)"
            ),
        }
        metrics = {
            "pe_10y_daily_percentile": _pm(
                "pe_10y_daily_percentile", None, unit="percentile_0_100", n_effective=0,
                n_total=loaded_days, reason=HISTORY_BEFORE_LOADED_WINDOW,
            ),
            "pb_10y_daily_percentile": _pm(
                "pb_10y_daily_percentile", None, unit="percentile_0_100", n_effective=0,
                n_total=loaded_days, reason=HISTORY_BEFORE_LOADED_WINDOW,
            ),
        }
        details: dict[str, Any] = {
            "pe_10y_daily_history": dict(info),
            "pb_10y_daily_history": dict(info),
        }
        return metrics, details
    try:
        start_day = calendar.next_on_or_after(anchor)
    except BacktestError:
        start_day = None
    days = calendar.between(start_day, price_day) if start_day is not None else []
    if not days:
        metrics = {
            "pe_10y_daily_percentile": _pm(
                "pe_10y_daily_percentile", None, unit="percentile_0_100", n_effective=0,
                n_total=0, reason=HISTORY_BEFORE_LOADED_WINDOW,
            ),
            "pb_10y_daily_percentile": _pm(
                "pb_10y_daily_percentile", None, unit="percentile_0_100", n_effective=0,
                n_total=0, reason=HISTORY_BEFORE_LOADED_WINDOW,
            ),
        }
        details = {
            "pe_10y_daily_history": {
                "lookback_years": EXTRA_HISTORY_YEARS,
                "start_anchor": anchor.isoformat(), "window_start": None,
                "window_end": price_day.isoformat(), "loaded_window_sufficient": False,
                "days_in_window": 0, "history_days_used": 0, "n_members": n_members,
                "current_pe_median": None, "current_pb_median": None,
            },
            "pb_10y_daily_history": {
                "lookback_years": EXTRA_HISTORY_YEARS,
                "start_anchor": anchor.isoformat(), "window_start": None,
                "window_end": price_day.isoformat(), "loaded_window_sufficient": False,
                "days_in_window": 0, "history_days_used": 0, "n_members": n_members,
                "current_pe_median": None, "current_pb_median": None,
            },
        }
        return metrics, details
    n_days = len(days)
    day_index = {day: idx for idx, day in enumerate(days)}
    year_slices: dict[int, tuple[int, int]] = {}
    for idx, day in enumerate(days):
        year = day.year
        if year not in year_slices:
            year_slices[year] = (idx, idx + 1)
        else:
            year_slices[year] = (year_slices[year][0], idx + 1)
    min_year = min(year_slices)
    max_year = max(year_slices)
    fy_list = list(range(min_year - DAILY_ANNUAL_FALLBACK_YEARS, max_year))
    pe_matrix = np.full((n_members, n_days), np.nan, dtype=np.float64)
    pb_matrix = np.full((n_members, n_days), np.nan, dtype=np.float64)
    allow_latest = mode == "L"
    for row_idx, sm in enumerate(group):
        code = str(sm["stock_code"])
        close = _close_array(data, code, days, day_index)
        if not np.isfinite(close).any():
            continue
        shares = _share_array(data, code, days, allow_latest=allow_latest)
        pnp = _latest_visible_annual_array(
            data, code, mode=mode, days=days, day_index=day_index,
            year_slices=year_slices, fy_list=fy_list, field="parent_net_profit",
        )
        equity = _latest_visible_annual_array(
            data, code, mode=mode, days=days, day_index=day_index,
            year_slices=year_slices, fy_list=fy_list, field="total_equity_parent",
        )
        base = close * shares
        with np.errstate(divide="ignore", invalid="ignore"):
            pe_row = base / pnp
            pb_row = base / equity
        pe_row[~(np.isfinite(pe_row) & (pnp > 0))] = np.nan
        pb_row[~(np.isfinite(pb_row) & (equity > 0))] = np.nan
        pe_matrix[row_idx] = pe_row
        pb_matrix[row_idx] = pb_row

    def _daily_medians(matrix: np.ndarray) -> np.ndarray:
        out = np.full(matrix.shape[1], np.nan, dtype=np.float64)
        if matrix.shape[0] == 0:
            return out
        chunk = 512
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for start in range(0, matrix.shape[1], chunk):
                part = matrix[:, start:start + chunk]
                out[start:start + chunk] = np.nanmedian(part, axis=0)
        return out

    pe_daily = _daily_medians(pe_matrix)
    pb_daily = _daily_medians(pb_matrix)
    pe_counts = np.count_nonzero(np.isfinite(pe_matrix), axis=0)
    pb_counts = np.count_nonzero(np.isfinite(pb_matrix), axis=0)
    del pe_matrix, pb_matrix
    pe_used = int(np.isfinite(pe_daily).sum())
    pb_used = int(np.isfinite(pb_daily).sum())
    current_pe = float(pe_daily[-1]) if np.isfinite(pe_daily[-1]) else None
    current_pb = float(pb_daily[-1]) if np.isfinite(pb_daily[-1]) else None

    def _coverage_summary(counts: np.ndarray) -> dict[str, Any]:
        if counts.size == 0:
            return {"min": 0, "median": 0.0, "max": 0, "mean": 0.0, "as_of_day_members": 0,
                    "n_days": 0, "coverage_histogram": {}}
        uniq, freq = np.unique(counts, return_counts=True)
        return {
            "min": int(counts.min()),
            "median": float(np.median(counts)),
            "max": int(counts.max()),
            "mean": round(float(counts.mean()), 3),
            "as_of_day_members": int(counts[-1]),
            "n_days": int(counts.size),
            "coverage_histogram": {
                str(int(v)): int(f) for v, f in zip(uniq, freq, strict=True)
            },
        }

    pe_coverage = _coverage_summary(pe_counts)
    pb_coverage = _coverage_summary(pb_counts)
    base_info = {
        "lookback_years": EXTRA_HISTORY_YEARS,
        "start_anchor": anchor.isoformat(),
        "window_start": days[0].isoformat(),
        "window_end": days[-1].isoformat(),
        "loaded_window_sufficient": True,
        "days_in_window": n_days,
        "n_members": n_members,
        "valuation_membership_basis": "asof_cohort",
        "valuation_shares_basis": (
            "total_shares_at(day 15:00); A allow_latest=False / L allow_latest=True; "
            "shares constrained by effective_date & available_at <= day 15:00"
        ),
        "valuation_earnings_basis": (
            "latest visible annual-report field at day 15:00 "
            "(A cutoff-aware version selection; L latest restated per fiscal year; "
            f"fallback up to {DAILY_ANNUAL_FALLBACK_YEARS} prior fiscal years; "
            "l_descriptive original-first)"
        ),
    }
    metrics: dict[str, PanelMetric] = {}
    for metric, used, daily_series, current in (
        ("pe_10y_daily_percentile", pe_used, pe_daily, current_pe),
        ("pb_10y_daily_percentile", pb_used, pb_daily, current_pb),
    ):
        if used < 60:
            metrics[metric] = _pm(
                metric, None, unit="percentile_0_100", n_effective=used, n_total=n_days,
                reason=INSUFFICIENT_DAILY_HISTORY,
            )
        elif current is None:
            metrics[metric] = _pm(
                metric, None, unit="percentile_0_100", n_effective=used, n_total=n_days,
                reason=("current_pe_unavailable" if metric.startswith("pe") else "current_pb_unavailable"),
            )
        else:
            finite = daily_series[np.isfinite(daily_series)]
            pct = 100.0 * float(np.count_nonzero(finite <= float(current))) / used
            metrics[metric] = _pm(
                metric, pct, unit="percentile_0_100", n_effective=used, n_total=n_days,
            )
    pe_info = dict(base_info)
    pe_info.update({
        "history_days_used": pe_used, "current_pe_median": current_pe,
        "current_source": "as_of_day_daily_median",
        "daily_member_coverage": pe_coverage,
        "percentile_definition": (
            "100 * (# days with daily median PE <= as_of-day daily median PE) / "
            "history_days_used (same-basis daily series, not legacy pe_median)"
        ),
    })
    pb_info = dict(base_info)
    pb_info.update({
        "history_days_used": pb_used, "current_pb_median": current_pb,
        "current_source": "as_of_day_daily_median",
        "daily_member_coverage": pb_coverage,
        "percentile_definition": (
            "100 * (# days with daily median PB <= as_of-day daily median PB) / "
            "history_days_used (same-basis daily series, not legacy pb_median)"
        ),
    })
    details = {"pe_10y_daily_history": pe_info, "pb_10y_daily_history": pb_info}
    return metrics, details


# ── 对外入口 ───────────────────────────────────────────────────────────────


def compute_extra_metrics(
    data: BacktestData,
    group: list[dict[str, Any]],
    *,
    mode: str,
    target_year: int,
    as_of_day: dt.date,
    price_day: dt.date,
    eff_cutoff: dt.datetime | None,
) -> tuple[dict[str, PanelMetric], dict[str, Any]]:
    """计算某行业组的 4 类扩展指标（其余 leader/profit-vol 由 industry_panel helper 计算）。

    返回 (metrics, details)。A/L 均可调用；P 不调用（旧 16 指标输出保持）。
    """
    n_members = len(group)
    metrics: dict[str, PanelMetric] = {}
    details: dict[str, Any] = {}
    # 1) 5/10 年收益中位数 + 正收益占比
    for years in (5, 10):
        result = _long_run_return(
            data, group, as_of_day=as_of_day, price_day=price_day, years=years,
        )
        returns = result["returns"]
        info = dict(result["info"])
        median_value = median(returns)
        n_positive = sum(1 for v in returns if v > 0)
        positive_share = (n_positive / len(returns)) if returns else None
        info["median"] = median_value
        info["positive_share"] = positive_share
        info["n_positive"] = n_positive
        reason = result["reason"] or "no_provable_returns"
        metrics[f"industry_stock_long_run_return_median_{years}y"] = _pm(
            f"industry_stock_long_run_return_median_{years}y", median_value, unit="ratio",
            n_effective=len(returns), n_total=n_members,
            reason=reason if median_value is None else None,
        )
        metrics[f"industry_stock_positive_return_share_{years}y"] = _pm(
            f"industry_stock_positive_return_share_{years}y", positive_share, unit="ratio",
            n_effective=len(returns), n_total=n_members,
            reason=reason if positive_share is None else None,
        )
        details[f"long_run_return_{years}y"] = info
    details["returns_membership_basis"] = "asof_cohort"
    details["returns_survivorship_bias"] = (
        "members are the as-of cohort; stocks delisted or migrated out during the holding "
        "window are not in the cohort (survivorship-biased; not a survivorship-free index)"
    )
    details["returns_policy"] = dict(RETURN_POLICY)
    # 2) PE/PB 10 年日频分位
    pe_pb_metrics, pe_pb_details = _daily_pe_pb_percentiles(
        data, group, mode=mode, as_of_day=as_of_day, price_day=price_day,
    )
    metrics.update(pe_pb_metrics)
    details.update(pe_pb_details)
    # 3) TTM 对齐
    ttm_result = _ttm_yoy(
        data, group, mode=mode, as_of_day=as_of_day, eff_cutoff=eff_cutoff,
    )
    yoys = ttm_result["yoy"]
    ttm_median = median(yoys)
    metrics["ttm_parent_np_yoy_median"] = _pm(
        "ttm_parent_np_yoy_median", ttm_median, unit="ratio",
        n_effective=len(yoys), n_total=n_members,
        reason=None if ttm_median is not None else ttm_result["reason"],
    )
    details["ttm_parent_np_yoy_median"] = ttm_result["info"]
    return metrics, details
