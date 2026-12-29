"""行业面板（四维原始指标）：PIT P / latest_restated L / as-of 未认证近似 A 三模式严格分离。

维度（对应原始材料 273–407 与 reports/211 §4 / 212 §6；只输出原始事实，不做玄学总分）：
1. 盈利与分布：roic_nopat_median / roic_nopat_median_5y / roic_operating_median_5y /
   roic_hurdle_share / profit_growth_volatility / profit_loss_year_count
2. 竞争格局代理：cr3 / cr5 / hhi（上市公司披露营收集中度代理，不是全行业）/
   leader_top3_stability
3. 现金转化：capex_to_ocf / fcf_to_net_profit
4. 估值与结果：pe_median / pb_median / pe_percentile / pb_percentile
   （结果类长期收益在 event_study 中计算，不在本面板混入生意质量）
5. 长周期结果与对齐（仅 A/L 输出；P 保持旧 16 指标不变）：industry_stock_long_run_return_median_5y/
   _10y、industry_stock_positive_return_share_5y/_10y、pe_10y_daily_percentile、pb_10y_daily_percentile、
   leader_10y_stability、profit_volatility_10y、ttm_parent_np_yoy_median（实现在 industry_extra.py）

口径纪律：
- P：``cutoff`` 必填（默认 as_of 当日 15:00 收盘）；财务/行业/股本均只读
  ``available_at <= cutoff`` 且 ``certified=True``。未认证/缺失→指标 null + 原因。
- L：显式 ``allow_latest=True``，读取当前最新值/最新分类，``backtest_eligible=False``；
  仅作描述性对照，不得进入 A/B 或组合。
- A（as-of 未认证近似）：``cutoff`` 必填（默认 as_of 当天 15:00）；行业标签取
  ``available_at <= cutoff`` 的最新可得逐期标签（CSMAR Indcd，不要求 certified）；财务走
  l_descriptive original-first guard（allow_latest=True + cutoff，含 separate not_mapped
  derived 账本且同样被 cutoff 过滤）、股本/估值 as-of；仍 certified=False、非官方 PIT 认证、
  非回测资格（``backtest_eligible=False``）；仅描述性研究近似，不得进入 A/B 或组合。
- 比值分母 <=0 保留原值/None 并标 ``INVALID_DENOMINATOR``，不截断不置 0。
- 严格窗口：5 年指标需要窗口内每年都有有效观测，缺年 → None + ``missing_periods``。
- PE/PB 历史分位：用 as_of 当时行业成员（披露 ``valuation_membership_basis=asof_cohort``）
  与各年末原始价×历史股本、当时可见年度归母净利润；历史点不足 3 个不报分位。
- 5/10 年收益复用 ``fundamentals.interval_total_return``（与 D4 同一执行假设）；leader/profit-vol
  的 5y/10y 共用参数化 helper（不复制公式）；PE/PB 10 年日频分位按日频中位序列计算（当前值=
  as_of 当日日频中位值，非旧 pe_median）；TTM 季报复用 l_descriptive original-first 版本守卫。
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Any

from app.core.backtest.contracts import (
    LATEST_ONLY_DERIVED_SOURCE,
    PANEL_FORMULA_VERSION,
    BacktestError,
    PanelMetric,
    as_date,
    median,
    stdev,
)
from app.core.backtest.data import BacktestData
from app.core.backtest.fundamentals import (
    ANNUAL_METRIC_VALUE_POLICY,
    _net_profit,
    _parent_equity,
    _parent_net_profit,
    _revenue,
    annual_period_financial_at,
    build_stock_metrics,
)
from app.core.backtest.industry_extra import (
    EXTRA_HISTORY_YEARS,
    EXTRA_METRIC_NAMES,
    compute_extra_metrics,
)

LEGACY_METRIC_NAMES: tuple[str, ...] = (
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
INDUSTRY_METRIC_NAMES: tuple[str, ...] = LEGACY_METRIC_NAMES + EXTRA_METRIC_NAMES
DEFAULT_HURDLE = 0.10
DEFAULT_LOOKBACK_YEARS = 5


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


def _year_metric(stock: dict[str, Any], year: int, key: str) -> float | None:
    ym = stock["years"].get(str(year))
    if ym is None:
        return None
    val = ym["metrics"].get(key)
    return float(val) if val is not None else None


def _year_obs(stock: dict[str, Any], year: int) -> dict[str, Any]:
    return stock.get("annual_obs", {}).get(year) or {}


def _leader_top3_stability(
    group: list[dict[str, Any]], *, old_year: int, cur_pairs: list[tuple[float, str]]
) -> tuple[float | None, str | None, list[str], list[str]]:
    """龙头前 3 座次稳定性（参数化 old_year）：目标年前 3 vs old_year 前 3 交集数/3。

    5y（old_year=target-lookback）与 10y（old_year=target-10）共用本实现；任一端不足 3 家→null。
    """
    cur_top = [code for _, code in sorted(cur_pairs, key=lambda x: (-x[0], x[1]))[:3]]
    old_pairs: list[tuple[float, str]] = []
    for sm in group:
        year_metrics = sm["years"].get(str(old_year))
        if year_metrics is None or not year_metrics["available"]:
            continue
        rev = _revenue(_year_obs(sm, old_year))
        if rev is not None and rev > 0:
            old_pairs.append((rev, sm["stock_code"]))
    if len(cur_top) == 3 and len(old_pairs) >= 3:
        old_top = [code for _, code in sorted(old_pairs, key=lambda x: (-x[0], x[1]))[:3]]
        return len(set(cur_top) & set(old_top)) / 3.0, None, cur_top, old_top
    reason = (
        "fewer_than_3_current_leader_revenue"
        if len(cur_top) < 3
        else "insufficient_leader_history"
    )
    return None, reason, cur_top, []


def _profit_volatility(
    profit_by_year: dict[int, float], *, window_years: list[int]
) -> tuple[float | None, str | None, int, list[int]]:
    """行业总利润增长率波动率（参数化窗口）：窗口内相邻年增长率标准差(ddof=1)。

    5y（window=target-4..target，4 个增长率）与 10y（window=target-9..target，9 个增长率）
    共用本实现；上一年<=0 不入样且整格标 nonpositive_profit_base；缺年→missing_profit_years。
    """
    growth_rates: list[float] = []
    invalid_base = False
    missing_profit_years: list[int] = []
    for y in window_years[1:]:
        cur = profit_by_year.get(y)
        prev = profit_by_year.get(y - 1)
        if cur is None or prev is None:
            missing_profit_years.append(y)
            continue
        if prev <= 0:
            invalid_base = True
            continue
        growth_rates.append(cur / prev - 1.0)
    vol = None
    reason: str | None = None
    if invalid_base:
        reason = "nonpositive_profit_base"
    elif missing_profit_years or len(growth_rates) < 2:
        reason = "missing_profit_years"
    else:
        vol = stdev(growth_rates, ddof=1)
    return vol, reason, len(growth_rates), missing_profit_years


def _valuation_at(
    data: BacktestData,
    stock: dict[str, Any],
    *,
    day: dt.date,
    cutoff: dt.datetime | None,
    annual_year: int,
    certified_only: bool,
    allow_latest: bool,
) -> tuple[float | None, float | None]:
    """在 day 收盘按当时可见年度数据计算 PE/PB（市值=原始收盘×当时总股本）。"""
    bar = data.price_bar(stock["stock_code"], day)
    shares = data.total_shares_at(stock["stock_code"], cutoff, allow_latest=allow_latest)
    if bar is None or shares is None:
        return None, None
    obs = _year_obs(stock, annual_year)
    pnp = _parent_net_profit(obs) if obs else None
    eq = _parent_equity(obs) if obs else None
    mktcap = bar.close * shares.total_shares
    pe = mktcap / pnp if pnp is not None and pnp > 0 else None
    pb = mktcap / eq if eq is not None and eq > 0 else None
    return pe, pb


def compute_industry_panel(
    data: BacktestData,
    as_of: dt.date | str,
    *,
    mode: str = "P",
    taxonomy: str = "capco_association",
    level: str = "L1",
    cutoff: dt.datetime | str | None = None,
    lookback_years: int = DEFAULT_LOOKBACK_YEARS,
    hurdle: float = DEFAULT_HURDLE,
    hurdle_basis: str = "after_tax",
) -> dict[str, Any]:
    """计算 as_of 日行业面板。见模块说明；返回可直接 JSON 序列化的 dict。"""
    if mode not in ("P", "L", "A"):
        raise ValueError(f"mode must be 'P', 'L' or 'A', got {mode!r}")
    if hurdle_basis not in ("after_tax", "pre_tax"):
        raise ValueError(f"hurdle_basis must be 'after_tax' or 'pre_tax', got {hurdle_basis!r}")
    as_of_day = as_date(as_of)
    if as_of_day is None:
        raise ValueError("as_of date is required")
    calendar = data.calendar()
    price_day = calendar.on_or_before(as_of_day)
    target_year = as_of_day.year - 1
    allow_latest = mode == "L"
    certified_only = mode == "P"
    asof_uncertified = mode == "A"
    extra_enabled = mode in ("A", "L")
    stock_lookback_years = (
        max(lookback_years, EXTRA_HISTORY_YEARS) if extra_enabled else lookback_years
    )
    # A uses the L original-first guard (l_descriptive) WITH a cutoff, so the separate
    # not_mapped derived ledger (interest_bearing_debt/capex) is merged and cutoff-filtered.
    financial_latest = mode in ("L", "A")
    annual_policy = None
    if mode in ("P", "A"):
        eff_cutoff = (
            dt.datetime.combine(as_of_day, dt.time(15, 0))
            if cutoff is None
            else (cutoff if isinstance(cutoff, dt.datetime) else dt.datetime.fromisoformat(str(cutoff)))
        )
        if asof_uncertified and eff_cutoff > dt.datetime.combine(as_of_day, dt.time(15, 0)):
            raise ValueError("as-of mode A cutoff must not be later than as_of 15:00")
    else:
        eff_cutoff = None
    window_years = list(range(target_year - lookback_years + 1, target_year + 1))

    members: list[dict[str, Any]] = []
    stock_industry: dict[str, tuple[str, str, str] | None] = {}
    unknown_codes: list[str] = []
    for sec in data.securities():
        code = sec.stock_code
        if not sec.is_listed_as_of(as_of_day):
            continue
        ind = data.industry_as_of(
            code,
            eff_cutoff,
            taxonomy=taxonomy,
            level=level,
            certified_only=certified_only,
            allow_latest=allow_latest,
        )
        if ind is None:
            unknown_codes.append(code)
            stock_industry[code] = None
            continue
        ind_code, ind_name = ind.code_for(level)
        if not ind_code:
            unknown_codes.append(code)
            stock_industry[code] = None
            continue
        stock_industry[code] = (ind.taxonomy_version, str(ind_code), str(ind_name or ""))
        sm = build_stock_metrics(
            data, code, eff_cutoff,
            target_year=target_year, lookback_years=stock_lookback_years,
            certified_only=certified_only, allow_latest=financial_latest,
            annual_policy=annual_policy,
        )
        members.append(sm)

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for sm in members:
        info = stock_industry.get(sm["stock_code"])
        if info is None:
            continue
        groups[info].append(sm)
    # L-only descriptive inputs: which not_mapped derived fields were actually
    # consumed from the separate non-PIT ledger (never present in P).
    latest_only_used_fields: dict[str, int] = {}
    latest_only_stocks: set[str] = set()
    legacy_start_year = target_year - lookback_years
    for sm in members:
        li = sm.get("latest_only_derived_inputs") or {}
        if not li:
            continue
        # 额外 10 年财务载入只服务新指标（leader 营收 / 利润波动 / 收益与 TTM）；这些不消费
        # not_mapped 派生账本（interest_bearing_debt/capex）。派生输入计数/告警只统计旧
        # 5y 窗口年份，保持旧 16 指标构建的元数据语义不变。
        legacy_li = {
            year_key: fields for year_key, fields in li.items()
            if (not extra_enabled) or int(year_key) >= legacy_start_year
        }
        if not legacy_li:
            continue
        latest_only_stocks.add(sm["stock_code"])
        for fs in legacy_li.values():
            for f in fs:
                latest_only_used_fields[f] = latest_only_used_fields.get(f, 0) + 1
    latest_only_manifest = data.latest_only_derived_manifest()

    rows: list[dict[str, Any]] = []
    for (version, ind_code, ind_name), group in sorted(groups.items()):
        n_members = len(group)
        # ── 基础可用性 ────────────────────────────────────────────────
        n_target_valid = 0
        n_price_valid = 0
        for sm in group:
            if sm["target_year_available"]:
                n_target_valid += 1
            bar = data.price_bar(sm["stock_code"], price_day)
            sh = data.total_shares_at(
                sm["stock_code"], eff_cutoff, allow_latest=allow_latest
            )
            if bar is not None and sh is not None:
                n_price_valid += 1

        # ── 1. 盈利/分布 ──────────────────────────────────────────────
        # 年度期末口径（annual_period_eligible）来源构成：original_annual / later_comparative / revision
        panel_source_counts: dict[str, int] = {}
        for sm in group:
            for cls in (
                sm.get("annual_metric_value_source_classes", {}).get(str(target_year), {}).values()
            ):
                panel_source_counts[str(cls)] = panel_source_counts.get(str(cls), 0) + 1
        latest_roic_nopat = [
            v for sm in group
            if (v := _year_metric(sm, target_year, "roic_nopat")) is not None
        ]
        latest_roic_op = [
            v for sm in group
            if (v := _year_metric(sm, target_year, "roic_operating")) is not None
        ]
        med_nopat = median(latest_roic_nopat)
        metrics: dict[str, PanelMetric] = {}
        metrics["roic_nopat_median"] = _pm(
            "roic_nopat_median", med_nopat, unit="ratio",
            n_effective=len(latest_roic_nopat), n_total=n_members,
            reason=None if med_nopat is not None else "no_effective_roic_nopat",
        )
        # 5 年窗口：每年行业 ROIC 中位数，再取其中位数；缺年 → missing_periods
        yearly_medians: list[float] = []
        missing_years: list[int] = []
        valid_stock_years = 0
        for y in window_years:
            vals = [
                v for sm in group
                if (v := _year_metric(sm, y, "roic_nopat")) is not None
            ]
            valid_stock_years += len(vals)
            if vals:
                yearly_medians.append(median(vals))  # type: ignore[arg-type]
            else:
                missing_years.append(y)
        med5 = (
            median(yearly_medians)
            if not missing_years and len(yearly_medians) == lookback_years
            else None
        )
        metrics["roic_nopat_median_5y"] = _pm(
            "roic_nopat_median_5y", med5, unit="ratio",
            n_effective=valid_stock_years, n_total=n_members * lookback_years,
            reason=None if med5 is not None else f"missing_periods:{','.join(str(y) for y in missing_years) or 'no_effective_values'}",
        )
        yearly_op: list[float] = []
        op_missing: list[int] = []
        op_valid_stock_years = 0
        for y in window_years:
            vals = [
                v for sm in group
                if (v := _year_metric(sm, y, "roic_operating")) is not None
            ]
            op_valid_stock_years += len(vals)
            if vals:
                yearly_op.append(median(vals))  # type: ignore[arg-type]
            else:
                op_missing.append(y)
        med5_op = (
            median(yearly_op)
            if not op_missing and len(yearly_op) == lookback_years
            else None
        )
        metrics["roic_operating_median_5y"] = _pm(
            "roic_operating_median_5y", med5_op, unit="ratio",
            n_effective=op_valid_stock_years, n_total=n_members * lookback_years,
            reason=None if med5_op is not None else f"missing_periods:{','.join(str(y) for y in op_missing) or 'no_effective_values'}",
        )
        hurdle_values = latest_roic_nopat if hurdle_basis == "after_tax" else latest_roic_op
        if hurdle_values:
            hits = sum(1 for v in hurdle_values if v > hurdle)
            share = hits / len(hurdle_values)
            metrics["roic_hurdle_share"] = _pm(
                "roic_hurdle_share", share, unit="ratio",
                n_effective=len(hurdle_values), n_total=n_members,
            )
        else:
            metrics["roic_hurdle_share"] = _pm(
                "roic_hurdle_share", None, unit="ratio",
                n_effective=0, n_total=n_members, reason="no_effective_roic",
            )
        # 行业利润总额（各年可得公司求和）→ 增长率波动、亏损年数
        profit_by_year: dict[int, float] = {}
        profit_coverage: dict[int, int] = {}
        for y in window_years:
            vals = []
            for sm in group:
                if not sm["years"][str(y)]["available"]:
                    continue
                p = _net_profit(_year_obs(sm, y))
                if p is not None:
                    vals.append(p)
            profit_coverage[y] = len(vals)
            if vals:
                profit_by_year[y] = float(sum(vals))
        loss_years = sum(1 for v in profit_by_year.values() if v < 0)
        metrics["profit_loss_year_count"] = _pm(
            "profit_loss_year_count", float(loss_years), unit="count",
            n_effective=len(profit_by_year), n_total=lookback_years,
        )
        vol, vol_reason, n_growth_rates, _missing_growth_years = _profit_volatility(
            profit_by_year, window_years=window_years
        )
        metrics["profit_growth_volatility"] = _pm(
            "profit_growth_volatility", vol, unit="ratio",
            n_effective=n_growth_rates, n_total=max(lookback_years - 1, 0),
            reason=vol_reason,
        )

        # ── 2. 竞争格局代理（上市公司披露营收）───────────────────────
        rev_pairs: list[tuple[float, str]] = []
        nonpositive_rev = 0
        for sm in group:
            if not sm["years"][str(target_year)]["available"]:
                continue
            rev = _revenue(_year_obs(sm, target_year))
            if rev is None:
                continue
            if rev <= 0:
                nonpositive_rev += 1
                continue
            rev_pairs.append((rev, sm["stock_code"]))
        total_rev = sum(v for v, _ in rev_pairs)
        n_rev = len(rev_pairs)
        shares_sorted = sorted(
            ((v / total_rev, code) for v, code in rev_pairs), key=lambda x: (-x[0], x[1])
        ) if total_rev > 0 else []
        cr3 = sum(s for s, _ in shares_sorted[:3]) if n_rev >= 3 else None
        cr5 = sum(s for s, _ in shares_sorted[:5]) if n_rev >= 5 else None
        hhi = sum(s * s for s, _ in shares_sorted) * 10000.0 if n_rev >= 1 else None
        metrics["cr3"] = _pm(
            "cr3", cr3, unit="ratio", n_effective=n_rev, n_total=n_members,
            reason=None if cr3 is not None else ("fewer_than_3_revenue_observations" if n_rev < 3 else "no_positive_revenue"),
        )
        metrics["cr5"] = _pm(
            "cr5", cr5, unit="ratio", n_effective=n_rev, n_total=n_members,
            reason=None if cr5 is not None else ("fewer_than_5_revenue_observations" if n_rev < 5 else "no_positive_revenue"),
        )
        metrics["hhi"] = _pm(
            "hhi", hhi, unit="index_points_0_10000", n_effective=n_rev, n_total=n_members,
            reason=None if hhi is not None else "no_positive_revenue",
        )
        # 龙头座次稳定性：最新年 vs 5 年前，同一 as-of 成员口径（披露 basis；与 10y 共用 helper）
        old_year = target_year - lookback_years
        stability, stability_reason, cur_top, old_top = _leader_top3_stability(
            group, old_year=old_year, cur_pairs=rev_pairs
        )
        metrics["leader_top3_stability"] = _pm(
            "leader_top3_stability", stability, unit="ratio",
            n_effective=3 if stability is not None else 0, n_total=3,
            reason=stability_reason,
        )

        # ── 3. 现金转化 ────────────────────────────────────────────────
        capex_vals: list[float] = []
        ocf_vals: list[float] = []
        capex_ocf_pairs: list[tuple[float, float]] = []
        fcf_vals: list[float] = []
        np_vals: list[float] = []
        ocf_np_pairs: list[tuple[float, float]] = []
        ocf_nonpositive = 0
        np_nonpositive = 0
        for sm in group:
            if not sm["years"][str(target_year)]["available"]:
                continue
            m = sm["years"][str(target_year)]["metrics"]
            ocf = m.get("ocf")
            capex = m.get("capex")
            fcf = m.get("fcf")
            np_ = m.get("net_profit")
            if ocf is not None:
                ocf_vals.append(ocf)
                if ocf <= 0:
                    ocf_nonpositive += 1
            if capex is not None:
                capex_vals.append(capex)
            if ocf is not None and capex is not None:
                capex_ocf_pairs.append((capex, ocf))
            if fcf is not None:
                fcf_vals.append(fcf)
            if np_ is not None:
                np_vals.append(np_)
                if np_ <= 0:
                    np_nonpositive += 1
            if fcf is not None and np_ is not None:
                ocf_np_pairs.append((fcf, np_))
        sum_capex = sum(c for c, _ in capex_ocf_pairs)
        sum_ocf = sum(o for _, o in capex_ocf_pairs)
        if not capex_ocf_pairs:
            metrics["capex_to_ocf"] = _pm(
                "capex_to_ocf", None, unit="ratio", n_effective=0, n_total=n_members,
                reason="missing_ocf_or_capex",
            )
        elif sum_ocf <= 0:
            metrics["capex_to_ocf"] = _pm(
                "capex_to_ocf", None, unit="ratio", n_effective=len(capex_ocf_pairs), n_total=n_members,
                reason="INVALID_DENOMINATOR",
            )
        else:
            metrics["capex_to_ocf"] = _pm(
                "capex_to_ocf", sum_capex / sum_ocf, unit="ratio",
                n_effective=len(capex_ocf_pairs), n_total=n_members,
            )
        sum_fcf = sum(f for f, _ in ocf_np_pairs)
        sum_np = sum(p for _, p in ocf_np_pairs)
        if not ocf_np_pairs:
            metrics["fcf_to_net_profit"] = _pm(
                "fcf_to_net_profit", None, unit="ratio", n_effective=0, n_total=n_members,
                reason="missing_fcf_or_net_profit",
            )
        elif sum_np <= 0:
            metrics["fcf_to_net_profit"] = _pm(
                "fcf_to_net_profit", None, unit="ratio", n_effective=len(ocf_np_pairs), n_total=n_members,
                reason="INVALID_DENOMINATOR",
            )
        else:
            metrics["fcf_to_net_profit"] = _pm(
                "fcf_to_net_profit", sum_fcf / sum_np, unit="ratio",
                n_effective=len(ocf_np_pairs), n_total=n_members,
            )

        # ── 4. 估值/历史分位 ───────────────────────────────────────────
        pe_list: list[float] = []
        pb_list: list[float] = []
        for sm in group:
            pe, pb = _valuation_at(
                data, sm, day=price_day, cutoff=eff_cutoff,
                annual_year=target_year, certified_only=certified_only, allow_latest=allow_latest,
            )
            if pe is not None:
                pe_list.append(pe)
            if pb is not None:
                pb_list.append(pb)
        pe_med = median(pe_list)
        pb_med = median(pb_list)
        metrics["pe_median"] = _pm(
            "pe_median", pe_med, unit="x", n_effective=len(pe_list), n_total=n_members,
            reason=None if pe_med is not None else "no_positive_earnings_or_price",
        )
        metrics["pb_median"] = _pm(
            "pb_median", pb_med, unit="x", n_effective=len(pb_list), n_total=n_members,
            reason=None if pb_med is not None else "no_positive_equity_or_price",
        )
        # 历史年点：每年年末原始收盘 × 当时总股本 / 当时可见的上一财年归母净利润
        hist_pe: list[float] = []
        hist_pb: list[float] = []
        hist_missing_years: list[int] = []
        for y in window_years:
            try:
                val_day = calendar.on_or_before(dt.date(y, 12, 31))
            except BacktestError:
                hist_missing_years.append(y)
                continue
            cutoff_y = dt.datetime.combine(val_day, dt.time(15, 0)) if mode in ("P", "A") else None
            # 年末点时，可用的最新年报为 y-1；用 data.financial_at 直接读取，不借道当前值
            y_pe: list[float] = []
            y_pb: list[float] = []
            for sm in group:
                code = sm["stock_code"]
                bar = data.price_bar(code, val_day)
                sh = data.total_shares_at(code, cutoff_y, allow_latest=allow_latest)
                if bar is None or sh is None:
                    continue
                obs_y, _prov_y = annual_period_financial_at(
                    data, code, dt.date(y - 1, 12, 31), cutoff_y,
                    fields=("parent_net_profit", "net_profit", "total_equity_parent", "total_equity"),
                    certified_only=certified_only, allow_latest=financial_latest,
                    annual_policy=annual_policy,
                )
                pnp = _parent_net_profit(obs_y) if obs_y else None
                eq = _parent_equity(obs_y) if obs_y else None
                mktcap = bar.close * sh.total_shares
                if pnp is not None and pnp > 0:
                    y_pe.append(mktcap / pnp)
                if eq is not None and eq > 0:
                    y_pb.append(mktcap / eq)
            if y_pe:
                hist_pe.append(median(y_pe))  # type: ignore[arg-type]
            else:
                hist_missing_years.append(y)
            if y_pb:
                hist_pb.append(median(y_pb))  # type: ignore[arg-type]
        n_hist_pe = len(hist_pe)
        if pe_med is not None and n_hist_pe >= 3:
            pct = 100.0 * sum(1 for v in hist_pe if v <= pe_med) / n_hist_pe
            metrics["pe_percentile"] = _pm(
                "pe_percentile", pct, unit="percentile_0_100",
                n_effective=n_hist_pe, n_total=n_hist_pe,
            )
        else:
            metrics["pe_percentile"] = _pm(
                "pe_percentile", None, unit="percentile_0_100",
                n_effective=n_hist_pe, n_total=n_hist_pe,
                reason=(
                    "insufficient_valuation_history" if n_hist_pe < 3
                    else "current_pe_unavailable"
                ),
            )
        n_hist_pb = len(hist_pb)
        if pb_med is not None and n_hist_pb >= 3:
            pct = 100.0 * sum(1 for v in hist_pb if v <= pb_med) / n_hist_pb
            metrics["pb_percentile"] = _pm(
                "pb_percentile", pct, unit="percentile_0_100",
                n_effective=n_hist_pb, n_total=n_hist_pb,
            )
        else:
            metrics["pb_percentile"] = _pm(
                "pb_percentile", None, unit="percentile_0_100",
                n_effective=n_hist_pb, n_total=n_hist_pb,
                reason=(
                    "insufficient_valuation_history" if n_hist_pb < 3
                    else "current_pb_unavailable"
                ),
            )

        # ── 5. 长周期结果与对齐（仅 A/L；P 保持旧 16 指标输出）──────────
        if extra_enabled:
            # 10 年利润波动：窗口 target-9..target（9 个相邻年增长率），与 5y 共用参数化 helper
            window_years_10y = list(
                range(target_year - EXTRA_HISTORY_YEARS + 1, target_year + 1)
            )
            profit_by_year_10y: dict[int, float] = {}
            profit_coverage_10y: dict[int, int] = {}
            for y in window_years_10y:
                vals10: list[float] = []
                for sm in group:
                    ym10 = sm["years"].get(str(y))
                    if ym10 is None or not ym10["available"]:
                        continue
                    p10 = _net_profit(_year_obs(sm, y))
                    if p10 is not None:
                        vals10.append(p10)
                profit_coverage_10y[y] = len(vals10)
                if vals10:
                    profit_by_year_10y[y] = float(sum(vals10))
            vol10, vol10_reason, n_growth_10, missing10 = _profit_volatility(
                profit_by_year_10y, window_years=window_years_10y
            )
            metrics["profit_volatility_10y"] = _pm(
                "profit_volatility_10y", vol10, unit="ratio",
                n_effective=n_growth_10, n_total=max(len(window_years_10y) - 1, 0),
                reason=vol10_reason,
            )
            # 10 年龙头稳定：old_year=target-10，与 5y 共用 helper
            old_year_10y = target_year - EXTRA_HISTORY_YEARS
            stability_10, stability_10_reason, _, old_top_10 = _leader_top3_stability(
                group, old_year=old_year_10y, cur_pairs=rev_pairs
            )
            metrics["leader_10y_stability"] = _pm(
                "leader_10y_stability", stability_10, unit="ratio",
                n_effective=3 if stability_10 is not None else 0, n_total=3,
                reason=stability_10_reason,
            )
            # 5/10y 个股收益+正收益占比、PE/PB 10y 日频分位、TTM 对齐（industry_extra）
            extra_metrics, extra_details = compute_extra_metrics(
                data, group, mode=mode, target_year=target_year, as_of_day=as_of_day,
                price_day=price_day, eff_cutoff=eff_cutoff,
            )
            metrics.update(extra_metrics)
        ordered_names = INDUSTRY_METRIC_NAMES if extra_enabled else LEGACY_METRIC_NAMES
        ordered_metrics = {k: metrics[k] for k in ordered_names if k in metrics}
        details: dict[str, Any] = {
            "target_year": target_year,
            "lookback_years": lookback_years,
            "hurdle": hurdle,
            "hurdle_basis": hurdle_basis,
            "window_years": window_years,
            "annual_metric_value_policy": ANNUAL_METRIC_VALUE_POLICY,
            "annual_period_eligible": True,
            "annual_metric_value_source_counts": dict(sorted(panel_source_counts.items())),
            "coverage": {
                # 兼容键：annual_report 现按 annual-period 口径（年末 annual_report 或非歧义
                # 年末 quarterly_report 比较/后续值；express/中期季报/ambiguous 排除）。
                "annual_report": n_target_valid / n_members if n_members else None,
                "annual_period_eligible": n_target_valid / n_members if n_members else None,
                "price_and_shares": n_price_valid / n_members if n_members else None,
            },
            "profit_by_year": profit_by_year,
            "profit_coverage": profit_coverage,
            "ocf_nonpositive_count": ocf_nonpositive,
            "net_profit_nonpositive_count": np_nonpositive,
            "nonpositive_revenue_count": nonpositive_rev,
            "total_revenue_proxy": total_rev,
            "leader_top3_current": cur_top,
            "leader_top3_old_year": old_top,
            "leader_old_year": old_year,
            "leader_membership_basis": "asof_cohort",
            "concentration_basis": "listed_company_disclosed_revenue_proxy",
            "valuation_membership_basis": "asof_cohort",
            "valuation_earnings_basis": "latest_annual_parent_net_profit",
            "hist_pe": hist_pe,
            "hist_pb": hist_pb,
            "hist_missing_years": hist_missing_years,
        }
        if extra_enabled:
            details.update({
                "window_years_10y": window_years_10y,
                "profit_by_year_10y": profit_by_year_10y,
                "profit_coverage_10y": profit_coverage_10y,
                "profit_10y_missing_growth_years": missing10,
                "profit_volatility_10y_note": (
                    "window target_year-9..target_year; 9 adjacent-year growth rates; "
                    "base year target_year-9; industry total profit = sum of available members' "
                    "net_profit; prior-year<=0 excluded and flagged nonpositive_profit_base"
                ),
                "leader_old_year_10y": old_year_10y,
                "leader_top3_old_year_10y": old_top_10,
            })
            details.update(extra_details)

        rows.append({
            "as_of_date": as_of_day.isoformat(),
            "mode": mode,
            "backtest_eligible": mode == "P",
            "cutoff": eff_cutoff.isoformat() if eff_cutoff is not None else None,
            "taxonomy": taxonomy,
            "taxonomy_version": version,
            "level": level,
            "industry_code": ind_code,
            "industry_name": ind_name,
            "n_stocks": n_members,
            "n_financial_valid": n_target_valid,
            "n_price_valid": n_price_valid,
            "metrics": {k: v.to_dict() for k, v in ordered_metrics.items()},
            "annual_metric_value_source_counts": dict(sorted(panel_source_counts.items())),
            "details": details,
            "warnings": (
                ["latest_restated_view", "backtest_eligible=false"]
                if mode == "L"
                else ["asof_uncertified_view", "backtest_eligible=false"]
                if asof_uncertified
                else []
            ),
            "formula_version": PANEL_FORMULA_VERSION,
        })

    warnings: list[str] = []
    if mode == "L":
        warnings.extend(["latest_restated_view", "backtest_eligible=false"])
    elif asof_uncertified:
        warnings.extend(["asof_uncertified_view", "backtest_eligible=false"])
        warnings.append("industry_labels_uncertified_asof_available_at_proxy")
    if mode in ("L", "A") and latest_only_used_fields:
        prefix = (
            "latest_restated_uses_not_mapped_derived_inputs:"
            if mode == "L"
            else "asof_uncertified_uses_not_mapped_derived_inputs:"
        )
        warnings.append(
            prefix
            + ",".join(sorted(latest_only_used_fields))
            + ";NON_PIT;NOT_backtest_eligible"
        )
    if unknown_codes:
        warnings.append(f"industry_unknown:{len(unknown_codes)}")
    result_payload = {
        "as_of_date": as_of_day.isoformat(),
        "mode": mode,
        "backtest_eligible": mode == "P",
        "cutoff": eff_cutoff.isoformat() if eff_cutoff is not None else None,
        "taxonomy": taxonomy,
        "level": level,
        "target_year": target_year,
        "lookback_years": lookback_years,
        "hurdle": hurdle,
        "hurdle_basis": hurdle_basis,
        "price_date": price_day.isoformat(),
        "n_universe_listed_asof": len(members) + len(unknown_codes),
        "n_industry_unknown": len(unknown_codes),
        "industry_unknown_codes": sorted(unknown_codes),
        "rows": rows,
        "warnings": warnings,
        "formula_version": PANEL_FORMULA_VERSION,
        "panel_notes": {
            "units": "ratios are decimals (0.10 == 10%); percentile is 0..100; HHI is 0..10000 points",
            "concentration_proxy": "listed-company disclosed revenue CR/HHI, not whole-industry share",
            "leader_membership_basis": "asof_cohort (disclosed approximation; no future classification)",
            "valuation_membership_basis": "asof_cohort; historical points use raw close x historical shares",
        },
    }
    if mode in ("L", "A"):
        # P payload stays byte-identical to the pre-fix code path (old P run
        # artifact reproducible); only the descriptive L/A outputs declare use.
        result_payload["non_pit_latest_only_derived_inputs"] = {
            "present": bool(latest_only_used_fields),
            "fields_stock_year_counts": dict(sorted(latest_only_used_fields.items())),
            "n_stocks": len(latest_only_stocks),
            "source": LATEST_ONLY_DERIVED_SOURCE,
            "policy": (
                "L latest-restated descriptive only; review_status=not_mapped derived inputs; NOT PIT; NOT backtest eligible"
                if mode == "L"
                else "A as-of uncertified descriptive only; review_status=not_mapped derived inputs; NOT PIT; NOT backtest eligible"
            ),
            "ledger": latest_only_manifest,
        }
        result_payload["panel_notes"]["latest_only_derived_inputs"] = (
            f"{mode} mode only: ROIC/capex/fcf may consume not_mapped derived fields "
            "interest_bearing_debt/capex from a separate non-PIT ledger; never in PIT snapshot/reads, never backtest eligible"
        )
        if asof_uncertified:
            result_payload["panel_notes"]["membership_basis"] = (
                "A: per-stock latest industry label with available_at <= as_of 15:00 cutoff "
                "(CSMAR Indcd; available_at = statutory-deadline or annual-report-visible proxy; "
                "certified=False, pit_verified=False); dynamic as-of membership, uncertified approximation, NOT PIT"
            )
    return result_payload
