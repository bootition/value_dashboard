"""AlphaPilot 免费 opendata ``financials/cn``（2014–2026）字段级观测规范化。

来源事实（docs/reports/211/212/213 与 2026-12-17 AlphaPilot opendata 实测）：

* 文件按**公告年**分：``financials/cn/2014..2026.parquet``，7 列
  ``symbol,item,start,end,value,announcement,announced``；27 个 item、5,279,510 行、
  5,477 只（`.SZ` / `.SS`；**没有 `.BJ`**）、最早 ``end=2009-12-31``、最早公告 2014-01-14。
* 同一 (symbol,item,start,end) 可有多条：**原定期报告 + 后续定期报告里的比较数**。
  ``announced`` 是「该值所在定期报告的公告日」，**不是**中间更正公告的生效日；
  AlphaPilot 不返回中间更正公告（603398 2024 三轮更正只返回两版；600518 更正公告
  1207936092 本身无行，重述值挂在 2019 年报 1207936073 下）。因此本模块只标
  ``original`` / ``restatement``，**绝不**凭 Alpha 单独标 ``correction``。
* ``financials/cn`` 还含业绩快报/预告（net_income_low/high 为预告区间；少量定期报告
  item 的公告日早于报告期 end，疑似预告/快报或元数据异常）。本模块用
  ``observation_kind='forecast'`` 标出预告区间；对定期报告 item 的
  ``announced <= period_end`` 行施加 **period_end 下限**（可见时间不早于报告期结束后
  下一交易日）并标 ``timing_flag='period_end_floor_applied'``，防止未来期数据泄露。

本模块是纯函数库（pandas + hashlib，不访问数据库/网络）；脚本
``scripts/prepare_alpha_history.py`` 负责读 parquet、读正式库（只读）做映射校验与交易日历、
落盘 staging。所有 staging 行 ``pit_certified=False``：``available_at`` 只是「AlphaPilot
可见的保守起点」，不是公告级 PIT 认证；完整更正生效时间仍需 CNINFO 公告时间轴/PDF。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

SOURCE = "alphapilot_opendata"
AVAILABLE_PRECISION = "date_only_conservative"
DEFAULT_UNIT = "CNY"

#: 每个 item 的安全映射。mapping_kind:
#:   exact       — 主表同名/同义单列，值匹配率高（见 summary 的 mapping_validation）
#:   conditional — ``revenue``：金融业→主表 revenue；非金融→total_operating_revenue（按 csrc_l1 判定）
#:   derived     — 无单列，公式由主表已有列推导；不直接写入 field_name
#:   unmapped    — 三张主表没有对应列（或只能靠多列硬拼，不做）
#:   forecast    — 业绩预告区间，不是三表事实
_FIN_REVENUE_RULE = (
    "csrc_l1 含 '金融' → revenue；否则 → total_operating_revenue；"
    "csrc_l1 缺失按非金融处理（主表 csrc_l1 缺 840 只）"
)

ITEM_MAPPING: dict[str, dict[str, Any]] = {
    # ── income_statement ────────────────────────────────────────────────
    "operating_income": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "operating_profit", "unit": "CNY", "derived_formula": None,
        "note": "营业利润（值匹配 98.6%）",
    },
    "net_income": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "parent_net_profit", "unit": "CNY", "derived_formula": None,
        "note": "归母净利润（不是 net_profit；值匹配 98.9%；net_profit 仅 20.8%）",
    },
    "pretax_income": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "total_profit", "unit": "CNY", "derived_formula": None,
        "note": "利润总额（值匹配 99.0%）",
    },
    "revenue": {
        "statement": "income_statement", "mapping_kind": "conditional",
        "field_name": None, "unit": "CNY", "derived_formula": None,
        "candidates": ["revenue", "total_operating_revenue"],
        "rule": _FIN_REVENUE_RULE,
        "note": "条件映射：非金融→total_operating_revenue、金融→revenue；"
                "差异行规则命中 88.3%，全量规则命中 98.76%（未认证，见 mapping_validation）",
    },
    "sga": {
        "statement": "income_statement", "mapping_kind": "derived",
        "field_name": None, "unit": "CNY",
        "derived_formula": "selling_expenses + administrative_expenses (missing→0)",
        "note": "销售+管理费用推导；主表两列都在时 98.5%，银行等缺拆分时仅 96.8% 且会漏；不直接导入",
    },
    "cost_of_revenue": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "cost_of_revenue", "unit": "CNY", "derived_formula": None,
        "note": "营业成本（值匹配 99.0%）",
    },
    "income_tax": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "income_tax", "unit": "CNY", "derived_formula": None,
        "note": "所得税费用（值匹配 99.2%）",
    },
    "interest_expense": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "interest_expense", "unit": "CNY", "derived_formula": None,
        "note": "利息费用（值匹配 99.3%；2026Q3 002714 两版本真实样本）",
    },
    "rnd": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "rd_expenses", "unit": "CNY", "derived_formula": None,
        "note": "研发费用（值匹配 99.7%）",
    },
    "recurring_net_income": {
        "statement": "income_statement", "mapping_kind": "exact",
        "field_name": "deducted_net_profit", "unit": "CNY", "derived_formula": None,
        "note": "扣除非经常性损益后的净利润（值匹配 99.5%）",
    },
    "net_interest_income": {
        "statement": "income_statement", "mapping_kind": "derived",
        "field_name": None, "unit": "CNY",
        "derived_formula": "interest_income - interest_expense",
        "note": "仅银行/金融；两列都有时 96.1%，缺列填 0 时 86.2%；不直接导入",
    },
    "net_fee_income": {
        "statement": "income_statement", "mapping_kind": "unmapped",
        "field_name": None, "unit": "CNY", "derived_formula": None,
        "note": "手续费及佣金净收入；主表无对应列，无拆分项可推导",
    },
    "net_income_low": {
        "statement": "income_statement", "mapping_kind": "forecast",
        "field_name": None, "unit": "CNY", "derived_formula": None,
        "note": "业绩预告净利润区间下限；不是三表实际值（observation_kind=forecast）",
    },
    "net_income_high": {
        "statement": "income_statement", "mapping_kind": "forecast",
        "field_name": None, "unit": "CNY", "derived_formula": None,
        "note": "业绩预告净利润区间上限；不是三表实际值（observation_kind=forecast）",
    },
    # ── balance_sheet ───────────────────────────────────────────────────
    "total_assets": {
        "statement": "balance_sheet", "mapping_kind": "exact",
        "field_name": "total_assets", "unit": "CNY", "derived_formula": None,
        "note": "资产总计（值匹配 99.0%）",
    },
    "total_liabilities": {
        "statement": "balance_sheet", "mapping_kind": "exact",
        "field_name": "total_liabilities", "unit": "CNY", "derived_formula": None,
        "note": "负债合计（值匹配 99.2%）",
    },
    "stockholders_equity": {
        "statement": "balance_sheet", "mapping_kind": "exact",
        "field_name": "total_equity_parent", "unit": "CNY", "derived_formula": None,
        "note": "归母股东权益，只映射 total_equity_parent；不得别名 total_equity（旧别名与主表总权益仅 20.2% 匹配）；"
                "真实 total_equity 用 normalized/derived_total_equity.parquet（assets-liabilities，99.1% 匹配）",
    },
    "current_assets": {
        "statement": "balance_sheet", "mapping_kind": "exact",
        "field_name": "total_current_assets", "unit": "CNY", "derived_formula": None,
        "note": "流动资产合计（值匹配 99.2%）",
    },
    "current_liabilities": {
        "statement": "balance_sheet", "mapping_kind": "exact",
        "field_name": "total_current_liabilities", "unit": "CNY", "derived_formula": None,
        "note": "流动负债合计（值匹配 99.3%）",
    },
    "cash": {
        "statement": "balance_sheet", "mapping_kind": "exact",
        "field_name": "monetary_funds", "unit": "CNY", "derived_formula": None,
        "note": "货币资金（值匹配 99.7%；cash_ending 仅 14.9%）",
    },
    "share_capital": {
        "statement": "balance_sheet", "mapping_kind": "exact",
        "field_name": "paid_in_capital", "unit": "CNY", "derived_formula": None,
        "note": "股本金额（值匹配 99.95%）",
    },
    "shares_outstanding": {
        "statement": "balance_sheet", "mapping_kind": "unmapped",
        "field_name": None, "unit": "shares", "derived_formula": None,
        "note": "总股本（股数）；三表无此列，属股本/身份域，不硬塞进 paid_in_capital",
    },
    "shareholders": {
        "statement": "balance_sheet", "mapping_kind": "unmapped",
        "field_name": None, "unit": "count", "derived_formula": None,
        "note": "股东户数；三表无此列",
    },
    "debt": {
        "statement": "balance_sheet", "mapping_kind": "unmapped",
        "field_name": None, "unit": "CNY", "derived_formula": None,
        "note": "有息负债；主表无单列；试拼 short/long loans+bonds+lease 最高仅 21.7%，不硬拼",
    },
    # ── cash_flow ───────────────────────────────────────────────────────
    "operating_cash_flow": {
        "statement": "cash_flow", "mapping_kind": "exact",
        "field_name": "cf_from_operating", "unit": "CNY", "derived_formula": None,
        "note": "经营活动产生的现金流量净额（值匹配 99.3%）",
    },
    "capex": {
        "statement": "cash_flow", "mapping_kind": "unmapped",
        "field_name": None, "unit": "CNY", "derived_formula": None,
        "note": "资本开支；三表无「购建长期资产支付的现金」列（cf_from_investing 不是它，匹配 0.01%）",
    },
    "dividends_interest_paid": {
        "statement": "cash_flow", "mapping_kind": "unmapped",
        "field_name": None, "unit": "CNY", "derived_formula": None,
        "note": "分配股利、利润或偿付利息支付的现金；三表无对应列",
    },
}

ITEM_MAPPING_ORDER: tuple[str, ...] = tuple(ITEM_MAPPING)
FORECAST_ITEMS: frozenset[str] = frozenset({"net_income_low", "net_income_high"})
IMPORTABLE_MAPPING_KINDS: frozenset[str] = frozenset({"exact", "conditional"})

NORMALIZED_COLUMNS: tuple[str, ...] = (
    "observation_key",
    "stock_code",
    "source_symbol",
    "statement",
    "item",
    "field_name",
    "mapping_kind",
    "observation_kind",
    "period_start",
    "period_end",
    "value",
    "unit",
    "announcement_id",
    "announcement_date",
    "available_at",
    "available_precision",
    "version_group_key",
    "version_order",
    "version_count",
    "previous_observation_key",
    "revision_kind",
    "value_changed_from_previous",
    "is_same_value_repeat",
    "is_latest_version",
    "timing_flag",
    "period_end_floor_applied",
    "same_announced_multiple_announcements",
    "ambiguous_same_day",
    "pit_certified",
    "source",
    "source_file",
    "source_sha256",
    "source_row_no",
)

_SYMBOL_RE = re.compile(r"^(\d{6})\.(SZ|SS|SH|BJ)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# mapping / symbol helpers
# ---------------------------------------------------------------------------


def mapping_table() -> list[dict[str, Any]]:
    """item → 主表字段的安全映射表（27 项，含推导公式/候选/说明）。"""
    rows: list[dict[str, Any]] = []
    for item in ITEM_MAPPING_ORDER:
        meta = ITEM_MAPPING[item]
        rows.append({
            "item": item,
            "statement": meta["statement"],
            "mapping_kind": meta["mapping_kind"],
            "field_name": meta.get("field_name"),
            "candidates": "|".join(meta.get("candidates") or []),
            "derived_formula": meta.get("derived_formula"),
            "rule": meta.get("rule"),
            "unit": meta.get("unit", DEFAULT_UNIT),
            "note": meta.get("note", ""),
        })
    return rows


def mapping_kind_for(item: str) -> str:
    return str(ITEM_MAPPING[item]["mapping_kind"])


def resolve_symbol(symbol: str) -> tuple[str, str]:
    """Alpha symbol → (6 位 stock_code, 源 symbol 原样)。仅接受 .SZ/.SS/.SH/.BJ。"""
    text = str(symbol).strip()
    match = _SYMBOL_RE.fullmatch(text)
    if not match:
        raise ValueError(f"非法 Alpha symbol: {symbol!r}（需 6 位 + .SZ/.SS/.BJ）")
    return match.group(1), text


def normalize_symbol(symbol: str) -> str:
    return resolve_symbol(symbol)[0]


def resolve_field_name(item: str, stock_code: str, financial_codes: set[str] | None = None) -> str | None:
    """返回可导入主表的 field_name；不可直接导入（derived/unmapped/forecast）为 None。"""
    meta = ITEM_MAPPING[item]
    kind = meta["mapping_kind"]
    if kind == "exact":
        return str(meta["field_name"])
    if kind == "conditional":
        return "revenue" if stock_code in (financial_codes or set()) else "total_operating_revenue"
    return None


# ---------------------------------------------------------------------------
# 交易日历 / available_at（保守：公告日后的下一个交易日 00:00）
# ---------------------------------------------------------------------------


def _to_day(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    return date.fromisoformat(text[:10])


def build_trading_calendar(
    price_dates: Iterable[date | datetime | str] = (),
    alpha_kline_dates: Iterable[date | datetime | str] = (),
) -> list[date]:
    """price_daily_raw 交易日 ∪ AlphaPilot kline 交易日（去重、升序）。"""
    days = {_to_day(x) for x in price_dates} | {_to_day(x) for x in alpha_kline_dates}
    return sorted(days)


def next_trading_day(day: date | datetime | str, trading_dates: Iterable[date]) -> date:
    """严格大于 ``day`` 的第一个交易日；日历截止仍无下一日则抛 ValueError。"""
    target = _to_day(day)
    for candidate in trading_dates:
        if candidate > target:
            return candidate
    raise ValueError(f"交易日历里没有 {target.isoformat()} 之后的交易日，无法计算保守 available_at")


def compute_available_at(
    dates: pd.Series,
    trading_dates: Iterable[date | datetime | str],
) -> pd.Series:
    """向量化 next_trading_day：dates → 下一个交易日 00:00（datetime64[ns], naive 北京）。"""
    calendar = np.array(sorted({_to_day(x) for x in trading_dates}), dtype="datetime64[D]")
    if len(calendar) == 0:
        raise ValueError("交易日历为空，无法计算 available_at")
    day_values = pd.to_datetime(dates).dt.normalize()
    arr = day_values.to_numpy(dtype="datetime64[D]")
    idx = np.searchsorted(calendar, arr, side="right")
    if int(idx.max(initial=0)) >= len(calendar):
        bad = day_values.iloc[int(idx.argmax())]
        raise ValueError(f"交易日历覆盖不到 {bad.date()} 之后的交易日（日历末日 {calendar[-1]}）")
    return pd.Series(pd.to_datetime(calendar[idx]), index=dates.index, name="available_at")


# ---------------------------------------------------------------------------
# observation / group keys
# ---------------------------------------------------------------------------


def _hash_tokens(tokens: pd.Series, prefix: str) -> pd.Series:
    digest = hashlib.blake2b
    return tokens.map(lambda text: f"{prefix}{digest(str(text).encode('utf-8'), digest_size=12).hexdigest()}")


def _date_token(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series).dt.strftime("%Y-%m-%d").fillna("")


def _value_token(series: pd.Series) -> pd.Series:
    return series.map(lambda value: repr(float(value)))


def make_observation_key(frame: pd.DataFrame) -> pd.Series:
    """业务内容指纹（幂等键）：stock_code|item|start|end|announcement|announced|value。"""
    tokens = (
        frame["stock_code"].astype(str) + "|" + frame["item"].astype(str) + "|"
        + _date_token(frame["period_start"]) + "|" + _date_token(frame["period_end"]) + "|"
        + frame["announcement_id"].astype(str) + "|" + _date_token(frame["announcement_date"])
        + "|" + _value_token(frame["value"])
    )
    return _hash_tokens(tokens, "ao_")


def make_version_group_key(frame: pd.DataFrame) -> pd.Series:
    """版本组 = (stock_code, item, period_start, period_end) 的确定性哈希。"""
    tokens = (
        frame["stock_code"].astype(str) + "|" + frame["item"].astype(str) + "|"
        + _date_token(frame["period_start"]) + "|" + _date_token(frame["period_end"])
    )
    return _hash_tokens(tokens, "ag_")


# ---------------------------------------------------------------------------
# 全量 normalize
# ---------------------------------------------------------------------------


def _prepare_raw(raw: pd.DataFrame) -> pd.DataFrame:
    required = {"symbol", "item", "start", "end", "value", "announcement", "announced"}
    missing = required - set(raw.columns)
    if missing:
        raise ValueError(f"AlphaPilot financials 缺列: {sorted(missing)}")
    df = raw.copy()
    df["symbol"] = df["symbol"].astype(str).str.strip()
    df["item"] = df["item"].astype(str).str.strip()
    if df["symbol"].isna().any() or (df["symbol"].str.len() == 0).any():
        raise ValueError("symbol 存在空值")
    if df["item"].isna().any() or (df["item"].str.len() == 0).any():
        raise ValueError("item 存在空值")
    df["end"] = pd.to_datetime(df["end"])
    df["announced"] = pd.to_datetime(df["announced"])
    df["start"] = pd.to_datetime(df["start"])
    df["value"] = pd.to_numeric(df["value"], errors="raise").astype("float64")
    if df["end"].isna().any() or df["announced"].isna().any():
        raise ValueError("end/announced 存在空值")
    if df["value"].isna().any() or not np.isfinite(df["value"]).all():
        raise ValueError("value 存在 null/NaN/Inf")
    bad_symbols = df.loc[~df["symbol"].str.fullmatch(_SYMBOL_RE), "symbol"].drop_duplicates()
    if len(bad_symbols):
        raise ValueError(f"非法 symbol 样本: {bad_symbols.head(10).tolist()}")
    bad_items = sorted(set(df["item"]) - set(ITEM_MAPPING))
    if bad_items:
        raise ValueError(f"未知 Alpha item: {bad_items}")
    df["announcement"] = df["announcement"].astype(str).str.strip()
    if not df["announcement"].str.fullmatch(r"\d+").all():
        raise ValueError("announcement 存在非数字编号")
    df["announcement_id"] = df["announcement"]
    return df


def normalize_observations(
    raw: pd.DataFrame,
    *,
    trading_dates: Iterable[date | datetime | str],
    financial_codes: set[str] | None = None,
    source_sha256_by_file: Mapping[str, str] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """把 AlphaPilot financials/cn 原始行规范化为字段级 observation staging。

    Returns ``(normalized_df, stats)``；``stats`` 含重复 observation 行数等（行数守恒可对账）。
    输出列见 :data:`NORMALIZED_COLUMNS`；所有行 ``pit_certified=False``。
    """
    df = _prepare_raw(raw)
    stats: dict[str, Any] = {"raw_rows": int(len(df))}

    # 源文件/行号/哈希（可选列；缺省也能运行）
    if "_source_file" in df.columns:
        df["source_file"] = df["_source_file"].astype(str)
    else:
        df["source_file"] = "financials/cn/unknown.parquet"
    if "_source_row_no" in df.columns:
        df["source_row_no"] = df["_source_row_no"].astype("int64")
    else:
        df["source_row_no"] = np.arange(len(df), dtype="int64")
    sha_map = dict(source_sha256_by_file or {})
    df["source_sha256"] = df["source_file"].map(sha_map).fillna("")

    # 身份
    resolved = df["symbol"].map(resolve_symbol)
    df["stock_code"] = resolved.map(lambda pair: pair[0])
    df["source_symbol"] = resolved.map(lambda pair: pair[1])
    df["statement"] = df["item"].map(lambda item: ITEM_MAPPING[item]["statement"])
    df["mapping_kind"] = df["item"].map(lambda item: ITEM_MAPPING[item]["mapping_kind"])
    df["unit"] = df["item"].map(lambda item: ITEM_MAPPING[item].get("unit", DEFAULT_UNIT))
    df["observation_kind"] = np.where(df["item"].isin(FORECAST_ITEMS), "forecast", "periodic_report")
    fin_codes = set(financial_codes or set())
    df["field_name"] = [
        resolve_field_name(item, code, fin_codes)
        for item, code in zip(df["item"].to_numpy(), df["stock_code"].to_numpy(), strict=True)
    ]
    df["field_name"] = df["field_name"].astype("object")

    df["period_start"] = df["start"]
    df["period_end"] = df["end"]
    df["announcement_date"] = df["announced"].dt.normalize()
    df["announcement_id"] = df["announcement_id"].astype(str)
    df["announcement_order"] = pd.to_numeric(df["announcement_id"], errors="raise").astype("int64")

    # 幂等键 / 版本组
    df["version_group_key"] = make_version_group_key(df)
    df["observation_key"] = make_observation_key(df)
    duplicate_rows = int(df.duplicated(subset=["observation_key"], keep="first").sum())
    stats["duplicate_observation_rows"] = duplicate_rows
    if duplicate_rows:
        df = df.drop_duplicates(subset=["observation_key"], keep="first").copy()

    # 排序：版本组内 announced 升序 → announcement 数值升序；同公告日多公告时用公告 ID 数值
    # 作为确定性的同日 tie-break（Alpha 没有时分秒，不能声称真实先后）。
    df = df.sort_values(
        ["version_group_key", "announcement_date", "announcement_order", "announcement_id"],
        kind="mergesort",
    ).reset_index(drop=True)

    grouped = df.groupby("version_group_key", sort=False)
    df["version_order"] = grouped.cumcount().astype("int64") + 1
    df["version_count"] = grouped["version_group_key"].transform("size").astype("int64")
    df["is_latest_version"] = df["version_order"] == df["version_count"]
    df["previous_observation_key"] = df["observation_key"].shift(1).where(df["version_order"] > 1)
    prev_value = df["value"].shift(1)
    is_later = df["version_order"] > 1
    df["value_changed_from_previous"] = (is_later & (df["value"] != prev_value)).fillna(False).astype(bool)
    df["is_same_value_repeat"] = (is_later & (df["value"] == prev_value)).fillna(False).astype(bool)
    # 同公告日多公告（顺序只能按 announcement id 数值假设）
    day_counts = df.groupby(["version_group_key", "announcement_date"], sort=False)["announcement_id"].transform("nunique")
    df["same_announced_multiple_announcements"] = (day_counts > 1).astype(bool)
    day_values = df.groupby(["version_group_key", "announcement_date"], sort=False)["value"].transform("nunique")
    df["ambiguous_same_day"] = ((day_counts > 1) & (day_values > 1)).astype(bool)
    # 同日多值桶无法证明先后：不叫 original/restatement，也不提供 previous 链。
    df.loc[df["ambiguous_same_day"], "previous_observation_key"] = None
    df["revision_kind"] = np.select(
        [df["ambiguous_same_day"], df["version_order"] == 1],
        ["ambiguous_same_day", "first_observed"],
        default="later_observed",
    )

    # 可见时间：公告日后的下一个交易日 00:00；定期报告 announced<=end 的异常行用 end 作下限
    announced_le_end = df["announcement_date"] <= df["period_end"]
    floor = announced_le_end & (df["observation_kind"] == "periodic_report")
    df["period_end_floor_applied"] = floor.astype(bool)
    effective = df["announcement_date"].where(~floor, df["period_end"])
    df["available_at"] = compute_available_at(effective, trading_dates)
    df["available_precision"] = AVAILABLE_PRECISION
    df["timing_flag"] = np.select(
        [df["observation_kind"] == "forecast", floor],
        ["forecast", "period_end_floor_applied"],
        default="ok",
    )
    df["pit_certified"] = False
    df["source"] = SOURCE

    # 统计（给 summary 用；不写进 parquet）
    stats.update({
        "unique_rows": int(len(df)),
        "groups": int(df["version_group_key"].nunique()),
        "multi_version_groups": int(
            (df.groupby("version_group_key", sort=False)["version_count"].first() > 1).sum()
        ),
        "first_observed_rows": int(((df["version_order"] == 1) & ~df["ambiguous_same_day"]).sum()),
        "later_observed_rows": int(((df["version_order"] > 1) & ~df["ambiguous_same_day"]).sum()),
        "ambiguous_same_day_rows": int(df["ambiguous_same_day"].sum()),
        "same_value_repeat_rows": int(df["is_same_value_repeat"].sum()),
        "value_changed_rows": int(df["value_changed_from_previous"].sum()),
        "period_end_floor_rows": int(df["period_end_floor_applied"].sum()),
        "forecast_rows": int((df["observation_kind"] == "forecast").sum()),
        "same_announced_multiple_announcements_rows": int(df["same_announced_multiple_announcements"].sum()),
        "source_files": int(df["source_file"].nunique()),
    })
    df = df[list(NORMALIZED_COLUMNS)].copy()
    return df, stats


def latest_versions(norm: pd.DataFrame) -> pd.DataFrame:
    """每个 (stock_code,item,period_start,period_end) 组的最新观测（version_order==version_count）。"""
    return norm.loc[norm["is_latest_version"]].copy()


# ---------------------------------------------------------------------------
# summary / validation
# ---------------------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()[:10]
    if isinstance(value, (date,)):
        return value.isoformat()
    return value


def summarize_normalized(norm: pd.DataFrame, stats: dict[str, Any] | None = None) -> dict[str, Any]:
    """行数 / 版本分布 / 缺口 / 时序异常汇总（JSON 可序列化）。"""
    stats = dict(stats or {})
    group_sizes = norm.groupby("version_group_key", sort=False)["version_order"].max()
    value_unique = norm.groupby("version_group_key", sort=False)["value"].nunique().reindex(group_sizes.index)
    multi_mask = group_sizes > 1
    patterns: dict[str, int] = {}
    for size, count in group_sizes.value_counts().sort_index().items():
        patterns[str(int(size))] = int(count)
    by_year = {
        str(int(year)): int(count)
        for year, count in norm["period_end"].dt.year.value_counts().sort_index().items()
    }
    latest = latest_versions(norm)
    latest_by_end_year = {
        str(int(year)): int(count)
        for year, count in latest["period_end"].dt.year.value_counts().sort_index().items()
    }
    item_counts = {
        str(k): int(v)
        for k, v in norm["item"].value_counts().reindex(ITEM_MAPPING_ORDER, fill_value=0).items()
    }
    item_latest = {
        str(k): int(v)
        for k, v in latest["item"].value_counts().reindex(ITEM_MAPPING_ORDER, fill_value=0).items()
    }
    item_multi_groups = {
        item: int((norm.loc[norm["item"] == item].groupby("version_group_key")["version_count"].first() > 1).sum())
        for item in ITEM_MAPPING_ORDER
    }
    # 同公告日多公告桶拆分（按 group+announced）
    same_day = norm.loc[norm["same_announced_multiple_announcements"]]
    if len(same_day):
        buckets = same_day.groupby(["version_group_key", "announcement_date"], sort=False)["value"].agg(["nunique", "size"])
        same_day_buckets = int(len(buckets))
        same_day_diff_value = int((buckets["nunique"] > 1).sum())
        same_day_same_value = int((buckets["nunique"] == 1).sum())
    else:
        same_day_buckets = same_day_diff_value = same_day_same_value = 0
    timing = {
        "ok_rows": int((norm["timing_flag"] == "ok").sum()),
        "period_end_floor_rows": int((norm["timing_flag"] == "period_end_floor_applied").sum()),
        "forecast_rows": int((norm["timing_flag"] == "forecast").sum()),
        "same_announced_multiple_announcements_rows": int(norm["same_announced_multiple_announcements"].sum()),
        "same_announced_buckets": same_day_buckets,
        "same_announced_diff_value_buckets": same_day_diff_value,
        "same_announced_same_value_buckets": same_day_same_value,
        "available_at_min": _jsonable(norm["available_at"].min()),
        "available_at_max": _jsonable(norm["available_at"].max()),
        "available_precision": AVAILABLE_PRECISION,
    }
    return {
        "totals": {
            "raw_rows": int(stats.get("raw_rows", len(norm))),
            "unique_rows": int(len(norm)),
            "duplicate_observation_rows": int(stats.get("duplicate_observation_rows", 0)),
            "groups": int(norm["version_group_key"].nunique()),
            "stock_codes": int(norm["stock_code"].nunique()),
            "symbols": int(norm["source_symbol"].nunique()),
            "items": int(norm["item"].nunique()),
            "period_end_min": _jsonable(norm["period_end"].min()),
            "period_end_max": _jsonable(norm["period_end"].max()),
            "announcement_date_min": _jsonable(norm["announcement_date"].min()),
            "announcement_date_max": _jsonable(norm["announcement_date"].max()),
            "period_end_year_counts": by_year,
            "latest_groups_by_period_end_year": latest_by_end_year,
            "suffix_counts": {
                "." + str(k): int(v) for k, v in norm["source_symbol"].str[-2:].value_counts().items()
            },
            "bj_rows": int(norm["source_symbol"].str.endswith(".BJ").sum()),
            "items_counts": item_counts,
            "items_latest_counts": item_latest,
            "items_multi_version_groups": item_multi_groups,
        },
        "versioning": {
            "group_size_distribution": patterns,
            "first_observed_rows": int(
                ((norm["version_order"] == 1) & ~norm["ambiguous_same_day"]).sum()
            ),
            "later_observed_rows": int(
                ((norm["version_order"] > 1) & ~norm["ambiguous_same_day"]).sum()
            ),
            "ambiguous_same_day_rows": int(norm["ambiguous_same_day"].sum()),
            "value_changed_rows": int(norm["value_changed_from_previous"].sum()),
            "same_value_repeat_rows": int(norm["is_same_value_repeat"].sum()),
            "multi_version_groups": int((group_sizes > 1).sum()),
            "groups_all_same_value": int((value_unique[multi_mask] == 1).sum()),
            "groups_with_value_change": int((value_unique[multi_mask] > 1).sum()),
            "correction_rows": 0,
            "revision_kinds": {
                str(k): int(v) for k, v in norm["revision_kind"].value_counts().items()
            },
            "ordering": "announced ASC, announcement_id numeric ASC（同日多公告只能按该编号假设先后）",
        },
        "timing": timing,
        "mapping_kind_counts": {
            str(k): int(v) for k, v in norm["mapping_kind"].value_counts().items()
        },
    }


#: 已知真实样本（docs/reports/213、financial-history-findings.md）。值按 AlphaPilot 原始 DP 精度。
_KNOWN_SAMPLES: dict[str, dict[str, Any]] = {
    "600518_2018": {
        "stock_code": "600518", "period_end": "2018-12-31",
        "values": {
            ("revenue", 0): 19356233375.88, ("revenue", 1): 17065079139.45,
            ("net_income", 0): 1135188498.44, ("net_income", 1): 374492320.97,
            ("operating_cash_flow", 0): -3191529576.31,
            ("operating_cash_flow", 1): 305616727.44,
            ("total_assets", 0): 74627937566.57, ("total_assets", 1): 73144484535.45,
        },
        "announcements": {"revenue": ("1206168292", "2019-04-30", "1207936073", "2020-06-18")},
        "note": "原 2018 年报 vs 2019 年报比较数（2020-06-18）；更正公告 1207936092 本身无行",
    },
    "603398_2024H1": {
        "stock_code": "603398", "period_end": "2024-06-30",
        "values": {
            ("revenue", 0): 435774272.85, ("revenue", 1): 213058709.20,
            ("net_income", 0): -154368971.29, ("net_income", 1): -217594412.96,
            ("operating_cash_flow", 0): -92105079.74,
            ("operating_cash_flow", 1): -82105079.74,
        },
        "note": "Alpha 仅 2 版（原 2024-08-30 + 2025-08-28 比较数）；真实更正公告 2025-03-01/04-30/08-28 未逐次返回",
    },
    "603398_2024Q3": {
        "stock_code": "603398", "period_end": "2024-09-30",
        "values": {
            ("revenue", 0): 486458962.48, ("revenue", 1): 250570744.01,
            ("net_income", 0): -243031633.83, ("net_income", 1): -308475640.21,
        },
        "note": "原 2024-10-30 + 2025-10-30 比较数；真实更正公告 2025-04-30/08-28 未逐次返回",
    },
    "002714_2026Q3": {
        "stock_code": "002714", "period_end": "2026-09-30",
        "values": {
            ("interest_expense", 0): 1686745877.51,
            ("interest_expense", 1): 1547080825.99,
        },
        "announcements": {"interest_expense": ("1225639870", "2026-10-30", "1225706704", "2026-12-04")},
        "note": "仅 interest_expense 有 2 版；其余 22 项仍原公告 2026-10-30",
    },
}


def check_known_samples(norm: pd.DataFrame) -> dict[str, Any]:
    """与 600518 2018 / 603398 2024 / 002714 2026 真实样本逐值核对。"""
    out: dict[str, Any] = {}
    for name, spec in _KNOWN_SAMPLES.items():
        sub = norm[(norm["stock_code"] == spec["stock_code"]) & (norm["period_end"] == pd.Timestamp(spec["period_end"]))]
        checks: list[dict[str, Any]] = []
        for (item, order), expected in spec["values"].items():
            rows = sub[(sub["item"] == item)].sort_values("version_order")
            actual = None
            announce = None
            avail = None
            if len(rows) > order:
                row = rows.iloc[order]
                actual = float(row["value"])
                announce = str(row["announcement_id"])
                avail = _jsonable(row["available_at"])
            ok = actual is not None and bool(np.isclose(actual, expected, rtol=1e-12, atol=1e-6))
            checks.append({
                "item": item, "version_index": order, "expected": expected,
                "actual": actual, "match": ok,
                "announcement_id": announce, "available_at": avail,
            })
        out[name] = {
            "stock_code": spec["stock_code"], "period_end": spec["period_end"],
            "note": spec.get("note", ""), "checks": checks,
            "all_match": all(c["match"] for c in checks),
            "rows_for_period": int(len(sub)),
            "items_for_period": int(sub["item"].nunique()),
            "multi_version_items": sorted(
                sub.groupby("item")["version_count"].first().loc[lambda s: s > 1].index.tolist()
            ),
        }
    return out


def _match_stats(alpha: pd.Series, main: pd.Series) -> dict[str, Any]:
    a = alpha.to_numpy(dtype="float64")
    b = main.to_numpy(dtype="float64")
    both = ~(np.isnan(a) | np.isnan(b))
    close = np.isclose(a[both], b[both], rtol=1e-6, atol=1e-6) if both.any() else np.array([], dtype=bool)
    exact = (a[both] == b[both]) if both.any() else np.array([], dtype=bool)
    n_compared = int(both.sum())
    n_close = int(close.sum())
    return {
        "overlap_rows": int(len(a)),
        "compared_rows": n_compared,
        "alpha_null_rows": int(np.isnan(a).sum()),
        "main_null_rows": int(np.isnan(b).sum()),
        "close_count": n_close,
        "close_rate": round(n_close / n_compared, 6) if n_compared else None,
        "mismatch_count": n_compared - n_close,
        "mismatch_rate": round(1 - n_close / n_compared, 6) if n_compared else None,
        "exact_count": int(exact.sum()),
        "exact_rate": round(int(exact.sum()) / n_compared, 6) if n_compared else None,
    }


def compare_latest_to_main(
    norm: pd.DataFrame,
    main_frames: Mapping[str, pd.DataFrame],
) -> dict[str, Any]:
    """最新观测（version_order==version_count） vs 当前主表；按可映射 item 报差异率。

    ``main_frames``：{"income_statement": df, "balance_sheet": df, "cash_flow": df}，
    df 需含 ``stock_code, report_date`` + 主表列（read-only 读出即可）。
    匹配口径：同 stock_code、report_date=period_end；rtol=1e-6, atol=1e-6。
    """
    latest = latest_versions(norm)
    by_item: dict[str, Any] = {}
    derived: dict[str, Any] = {}
    for item in ITEM_MAPPING_ORDER:
        meta = ITEM_MAPPING[item]
        kind = meta["mapping_kind"]
        sub = latest.loc[latest["item"] == item]
        if not len(sub):
            by_item[item] = {"mapping_kind": kind, "latest_rows": 0}
            continue
        statement = meta["statement"]
        table = main_frames.get(statement)
        if table is None:
            by_item[item] = {"mapping_kind": kind, "latest_rows": int(len(sub)), "error": "main table missing"}
            continue
        base_cols = ["stock_code", "report_date"]
        if kind == "exact":
            target = str(meta["field_name"])
            use_cols = base_cols + [target]
            merged = sub[["stock_code", "period_end", "value", "field_name"]].merge(
                table[use_cols], left_on=["stock_code", "period_end"], right_on=["stock_code", "report_date"], how="inner",
            )
            stats = _match_stats(merged["value"], merged[target])
            by_item[item] = {
                "mapping_kind": "exact", "field_name": target, "statement": statement,
                "latest_rows": int(len(sub)), **stats,
            }
        elif kind == "conditional":
            cand = list(meta.get("candidates") or [])
            use_cols = base_cols + cand
            merged = sub[["stock_code", "period_end", "value", "field_name"]].merge(
                table[use_cols], left_on=["stock_code", "period_end"], right_on=["stock_code", "report_date"], how="inner",
            )
            chosen = np.where(merged["field_name"].to_numpy() == "revenue", merged["revenue"].to_numpy(), merged["total_operating_revenue"].to_numpy())
            stats = _match_stats(merged["value"], pd.Series(chosen, index=merged.index))
            by_item[item] = {
                "mapping_kind": "conditional", "field_name": "revenue|total_operating_revenue",
                "statement": statement, "rule": meta.get("rule"),
                "latest_rows": int(len(sub)), **stats,
                "candidate_stats": {
                    col: _match_stats(merged["value"], merged[col]) for col in cand
                },
            }
        elif kind == "derived":
            merged = sub[["stock_code", "period_end", "value"]].merge(
                table, left_on=["stock_code", "period_end"], right_on=["stock_code", "report_date"], how="inner",
            )
            if item == "sga":
                calc = merged["selling_expenses"].fillna(0) + merged["administrative_expenses"].fillna(0)
                both_present = merged["selling_expenses"].notna() & merged["administrative_expenses"].notna()
                stats = _match_stats(merged["value"], calc)
                both_stats = _match_stats(merged.loc[both_present, "value"], calc.loc[both_present])
                derived[item] = {
                    "formula": meta["derived_formula"], "latest_rows": int(len(sub)),
                    "all_rows": stats, "both_component_columns_present": both_stats,
                }
            elif item == "net_interest_income":
                calc = merged["interest_income"].fillna(0) - merged["interest_expense"].fillna(0)
                both_present = merged["interest_income"].notna() & merged["interest_expense"].notna()
                stats = _match_stats(merged["value"], calc)
                both_stats = _match_stats(merged.loc[both_present, "value"], calc.loc[both_present])
                derived[item] = {
                    "formula": meta["derived_formula"], "latest_rows": int(len(sub)),
                    "all_rows": stats, "both_component_columns_present": both_stats,
                }
            else:
                derived[item] = {"formula": meta["derived_formula"], "latest_rows": int(len(sub))}
        else:
            by_item[item] = {
                "mapping_kind": kind, "latest_rows": int(len(sub)), "field_name": None,
                "note": meta.get("note", ""), "compared": False,
            }
    return {
        "method": {
            "alpha_side": "最新版本 = version_order == version_count（按 announced/announcement 排序）",
            "main_side": "当前三张主表（latest_restated）",
            "join": "stock_code 相同且 report_date == period_end",
            "tolerance": "np.isclose(rtol=1e-6, atol=1e-6)",
            "mismatch_rate": "1 - close_rate，分母为双方都非空的 compared_rows",
        },
        "by_item": by_item,
        "derived": derived,
        "note": "差异率反映 Alpha 最新观测与当前主表 latest_restated 的差异；"
                "可能来自主表口径/源差异、主表未同步 Alpha 的新更正、或 Alpha 自身版本不全。"
               "差异不等于 Alpha 错，也不等于主表错；仅作导入前审计。",
    }


# ---------------------------------------------------------------------------
# task-28 返工：独立审查 P0 修复（撤回认证 / 隔离异常 / 修时点泄漏 / 权益推导）
# ---------------------------------------------------------------------------

#: 经济含义上不允许为负的 item（出现负值 → quarantine 行级异常）。
NON_NEGATIVE_ITEMS: frozenset[str] = frozenset({
    "total_assets", "total_liabilities", "revenue", "cost_of_revenue",
    "current_assets", "current_liabilities", "cash", "share_capital",
    "rnd", "sga", "capex", "dividends_interest_paid",
    "shareholders", "shares_outstanding",
})
QUARANTINE_ABS_CAP = 1e15
QUARANTINE_RATIO_HIGH = 20.0
QUARANTINE_RATIO_LOW = 0.05
QUARANTINE_REL_DIFF = 0.15

CNINFO_EXTRA_COLUMNS: tuple[str, ...] = (
    "cninfo_matched", "cninfo_time_verified", "cninfo_announcement_date",
    "cninfo_announcement_at", "cninfo_title_kind", "cninfo_period_type",
    "cninfo_inferred_report_date", "cninfo_report_period_mismatch",
    "cninfo_revision_flag", "cninfo_report_kind", "cninfo_same_day_annual",
    "cninfo_earlier_annual", "cninfo_original_annual_exists",
    "cninfo_revision_only", "cninfo_announcement_date_mismatch",
    "report_context",
)

#: task-51 first_disclosure_status 允许值（root StagingData 白名单需同步）。
FIRST_DISCLOSURE_STATUS_VALUES: tuple[str, ...] = (
    "original_confirmed",
    "same_day_quarterly_prior_year",
    "later_quarterly_prior_year",
    "quarterly_prior_year_comparison",
    "first_observed_later_comparative",
    "first_observed_earlier_than_frd",
    "later_revision",
    "not_applicable_later_version",
    "cninfo_unverified",
    "ambiguous_same_day",
    "unknown_frd_missing",
)
REVISION_KIND_VALUES: tuple[str, ...] = (
    "first_observed", "later_observed", "restatement", "ambiguous_same_day",
)

REWORK_EXTRA_COLUMNS: tuple[str, ...] = (
    "ambiguous_same_day",
    "version_order_authoritative",
    "frd_announce_date",
    "first_disclosure_status",
    "period_report_flag",
    "period_report_basis",
    "announced_before_frd",
    "available_at_basis",
    "mapped_candidate",
    "quarantine",
    "quarantine_reason",
    "quarantine_group",
    "usable_pit_candidate",
    "review_status",
    *CNINFO_EXTRA_COLUMNS,
)


def _append_reason(reasons: pd.Series, mask: pd.Series, label: str) -> pd.Series:
    m = mask.fillna(False).to_numpy(dtype=bool)
    if not m.any():
        return reasons
    values = reasons.to_numpy(dtype=object)
    values[m] = np.where(values[m] == "", label, values[m] + ";" + label)
    return pd.Series(values, index=reasons.index, dtype="object")


def _ensure_ambiguous_columns(norm: pd.DataFrame) -> pd.DataFrame:
    """兼容旧 parquet：没有 ambiguous_same_day / 新 revision_kind 时按同一规则补齐。"""
    df = norm.copy()
    if "ambiguous_same_day" not in df.columns:
        day_counts = df.groupby(
            ["version_group_key", "announcement_date"], sort=False
        )["announcement_id"].transform("nunique")
        day_values = df.groupby(
            ["version_group_key", "announcement_date"], sort=False
        )["value"].transform("nunique")
        df["ambiguous_same_day"] = ((day_counts > 1) & (day_values > 1)).astype(bool)
    if "same_announced_multiple_announcements" not in df.columns:
        day_counts = df.groupby(
            ["version_group_key", "announcement_date"], sort=False
        )["announcement_id"].transform("nunique")
        df["same_announced_multiple_announcements"] = (day_counts > 1).astype(bool)
    amb = df["ambiguous_same_day"].astype(bool)
    df["previous_observation_key"] = df["previous_observation_key"].where(~amb)
    df["revision_kind"] = np.select(
        [amb, df["version_order"] == 1],
        ["ambiguous_same_day", "first_observed"],
        default="later_observed",
    )
    return df


def apply_review_rework(
    norm: pd.DataFrame,
    *,
    frd: pd.DataFrame,
    main_long: pd.DataFrame,
    trading_dates: Iterable[date | datetime | str],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """独立审查 task-28 P0 返工层（不静默改值，只加 flags / 可复核时间修正）。

    输入
    ----
    norm : 基础 normalized 观测（5,279,510 行；旧版或新版 revision_kind 均可）
    frd : ``financial_report_dates`` 投影：``stock_code, report_date, announce_date``
    main_long : ``stock_code, report_date, field_name, main_value``（仅映射字段）
    trading_dates : 交易日历（主表 price_daily_raw ∪ Alpha kline dates）

    新 flags
    --------
    mapped_candidate        exact/conditional + periodic + field_name 非空（不含任何认证含义）
    quarantine              值异常/group 污染/floor 泄漏/announced 早于 FRD → 不可用于 PIT
    quarantine_reason        分号分隔的可复算规则（见 QUARANTINE_*）
    quarantine_group         因同 (stock, period_end) 其他字段值异常而被保守连带隔离
    ambiguous_same_day       同组同公告日出现多个不同值；不定序、不进 usable
    usable_pit_candidate     mapped_candidate & ~quarantine & ~ambiguous & available_at &
                             FRD 存在 & announced >= FRD（**候选**，不是 certified）
    first_disclosure_status  original_confirmed（仅表示首个观测公告日==FRD 公告日）/
                             first_observed_later_comparative /
                             first_observed_earlier_than_frd / unknown_frd_missing /
                             not_applicable_later_version / ambiguous_same_day
    available_at_basis       announced_next_trading_day / frd_announce_date_override /
                             withheld_frd_missing
    revision_kind            first_observed / later_observed / ambiguous_same_day（不再用
                             original/restatement，不默认首行=原始首次披露）
    """
    df = _ensure_ambiguous_columns(norm)
    # 清理任何历史/外部误加的 certified 列（本层永不产生 certified）。
    if "certified" in df.columns:
        df = df.drop(columns=["certified"])
    # 幂等重跑：允许输入已经是修订版（带 frd/main_value 等）；先清掉旧派生列再重建。
    drop_old = [c for c in ("frd_announce_date", "main_value") if c in df.columns]
    if drop_old:
        df = df.drop(columns=drop_old)
    old_official_arr = None
    if "period_report_flag" in df.columns:
        old_vals = set(df["period_report_flag"].dropna().unique())
        old_scheme = {
            "official_periodic_report", "later_periodic_report",
            "fast_report_or_early", "unknown_frd_missing", "forecast",
        }
        if old_vals and old_vals <= old_scheme:
            old_official_arr = df["period_report_flag"].isin(
                ["official_periodic_report", "later_periodic_report"]
            ).to_numpy()
    stats: dict[str, Any] = {"input_rows": int(len(df))}

    # ---- FRD 公告日 ------------------------------------------------------
    if frd is None or len(frd) == 0:
        frd_view = pd.DataFrame({
            "stock_code": pd.Series(dtype="object"),
            "report_date": pd.Series(dtype="datetime64[ns]"),
            "announce_date": pd.Series(dtype="datetime64[ns]"),
        })
    else:
        frd_view = frd[["stock_code", "report_date", "announce_date"]].copy()
        frd_view["stock_code"] = frd_view["stock_code"].astype(str)
        frd_view["report_date"] = pd.to_datetime(frd_view["report_date"]).dt.normalize()
        frd_view["announce_date"] = pd.to_datetime(frd_view["announce_date"]).dt.normalize()
        frd_view = frd_view.drop_duplicates(["stock_code", "report_date"], keep="first")
    df = df.merge(
        frd_view.rename(columns={"announce_date": "frd_announce_date"}),
        left_on=["stock_code", "period_end"], right_on=["stock_code", "report_date"],
        how="left",
    )
    if "report_date" in df.columns:
        df = df.drop(columns=["report_date"])
    df["frd_announce_date"] = pd.to_datetime(df["frd_announce_date"]).dt.normalize()

    # ---- 主表当前值（只用于异常检测；不写回主表、不删除/修改 value）---------
    if main_long is None or len(main_long) == 0:
        main_view = pd.DataFrame({
            "stock_code": pd.Series(dtype="object"),
            "report_date": pd.Series(dtype="datetime64[ns]"),
            "field_name": pd.Series(dtype="object"),
            "main_value": pd.Series(dtype="float64"),
        })
    else:
        main_view = main_long[["stock_code", "report_date", "field_name", "main_value"]].copy()
        main_view["stock_code"] = main_view["stock_code"].astype(str)
        main_view["report_date"] = pd.to_datetime(main_view["report_date"]).dt.normalize()
        main_view["main_value"] = pd.to_numeric(main_view["main_value"], errors="coerce")
        main_view = main_view.drop_duplicates(["stock_code", "report_date", "field_name"], keep="first")
    df = df.merge(
        main_view, left_on=["stock_code", "period_end", "field_name"],
        right_on=["stock_code", "report_date", "field_name"], how="left",
    )
    if "report_date" in df.columns:
        df = df.drop(columns=["report_date"])
    df["main_value"] = pd.to_numeric(df["main_value"], errors="coerce")

    mapped = (
        df["mapping_kind"].isin(["exact", "conditional"])
        & df["field_name"].notna()
        & ~df["item"].isin(FORECAST_ITEMS)
    )
    df["mapped_candidate"] = mapped.astype(bool)
    value = df["value"].astype("float64")
    main_val = df["main_value"].astype("float64")
    abs_val = value.abs()
    main_abs = main_val.abs()
    ratio = abs_val / main_abs.where(main_abs > 0)
    rel_diff = (value - main_val).abs() / main_abs.clip(lower=1.0)

    flag_abs = abs_val > QUARANTINE_ABS_CAP
    flag_neg = (value < 0) & df["item"].isin(NON_NEGATIVE_ITEMS)
    flag_ratio = mapped & main_abs.notna() & (main_abs > 0) & (
        (ratio > QUARANTINE_RATIO_HIGH) | (ratio < QUARANTINE_RATIO_LOW)
    )
    # 旧版本与当前主表不同 = 历史重述本质，不能当异常；相对差异只判「最新版本 vs 当前主表」。
    is_latest = df["is_latest_version"].fillna(False).astype(bool)
    flag_diff = mapped & main_abs.notna() & (rel_diff > QUARANTINE_REL_DIFF) & is_latest
    # group 传播只由真正异常（|value|>1e15 / 负值 / 量级比极端）触发；
    # 最新版相对差异只 quarantine 该行本身，不连带整期。
    group_basis = (flag_abs | flag_neg | flag_ratio).fillna(False).astype(bool)
    value_row_flag = (group_basis | flag_diff).fillna(False).astype(bool)
    group_flag = group_basis.groupby(
        [df["stock_code"], df["period_end"]], sort=False
    ).transform("any").astype(bool)

    frd_present = df["frd_announce_date"].notna()
    floor = df["period_end_floor_applied"].fillna(False).astype(bool)
    announced_before_frd = frd_present & (df["announcement_date"] < df["frd_announce_date"])
    df["announced_before_frd"] = announced_before_frd.astype(bool)
    df["quarantine_group"] = (group_flag & ~group_basis).astype(bool)
    # 早公告/快报不再直接 quarantine（FRD 自身不可靠）；只 flag + period_report_flag 区分快报/年报。
    quarantine = value_row_flag | group_flag | floor
    df["quarantine"] = quarantine.astype(bool)

    # 可复算的隔离原因（不改 value；只标注）。
    reasons = pd.Series("", index=df.index, dtype="object")
    reasons = _append_reason(reasons, flag_abs, "abs_value_gt_1e15")
    reasons = _append_reason(reasons, flag_neg, "negative_nonnegative_item")
    reasons = _append_reason(reasons, flag_ratio, "value_ratio_vs_main_extreme")
    reasons = _append_reason(reasons, flag_diff, "relative_diff_vs_main_gt15pct")
    reasons = _append_reason(reasons, df["quarantine_group"], "group_contains_quarantined_row")
    reasons = _append_reason(reasons, floor, "period_end_floor_future_leak")
    df["quarantine_reason"] = reasons

    # ---- 时点：floor 泄漏行用 FRD 公告日重算 available_at；仍标 quarantine ----
    df["available_at_basis"] = "announced_next_trading_day"
    floor_with_frd = floor & frd_present
    floor_without_frd = floor & ~frd_present
    df.loc[floor_with_frd, "available_at_basis"] = "frd_announce_date_override"
    df.loc[floor_without_frd, "available_at_basis"] = "withheld_frd_missing"
    if floor_with_frd.any():
        overridden = compute_available_at(
            df.loc[floor_with_frd, "frd_announce_date"], trading_dates
        )
        df.loc[floor_with_frd, "available_at"] = overridden.to_numpy()
    if floor_without_frd.any():
        df.loc[floor_without_frd, "available_at"] = pd.NaT
    df["available_at"] = pd.to_datetime(df["available_at"])

    # ---- 首次披露语义（不默认首行=original）-------------------------------
    first = (df["version_order"] == 1) & ~df["ambiguous_same_day"]
    status = pd.Series("not_applicable_later_version", index=df.index, dtype="object")
    status.loc[df["ambiguous_same_day"]] = "ambiguous_same_day"
    status.loc[first & ~frd_present] = "unknown_frd_missing"
    eq = first & frd_present & (df["announcement_date"] == df["frd_announce_date"])
    later = first & frd_present & (df["announcement_date"] > df["frd_announce_date"])
    earlier = first & frd_present & (df["announcement_date"] < df["frd_announce_date"])
    status.loc[eq] = "original_confirmed"
    status.loc[later] = "first_observed_later_comparative"
    status.loc[earlier] = "first_observed_earlier_than_frd"
    df["first_disclosure_status"] = status

    # 定期报告类型（task-39）：不再依赖 FRD 单日期（FRD 缺失/错误曾把 781 个 annual
    # mapped 字段组整体丢掉）。按公告内实际字段丰富度 + 报告期末 + 是否早于 FRD 判定：
    #   forecast        业绩预告区间（net_income_low/high）
    #   express_report  业绩快报/摘要：<=10 个科目、含 net_income+revenue/operating_income，
    #                   但无 OCF/cost_of_revenue/income_tax/sga，且早于 FRD 或 FRD 缺失
    #   annual_report   其余 12-31 定期报告（包括 FRD 缺失、8 项资产负债表型年报）
    #   quarterly_report 其余 3/6/9 定期报告（含半年报）
    # 年报指标取 period_report_flag='annual_report'；express 仅作快报候选，不当年报。
    eq_frd = frd_present & (df["announcement_date"] == df["frd_announce_date"])
    early_frd = frd_present & (df["announcement_date"] < df["frd_announce_date"])
    later_frd = frd_present & (df["announcement_date"] > df["frd_announce_date"])
    grp_keys = ["stock_code", "period_end", "announcement_id"]
    ann_n = df.groupby(grp_keys, sort=False)["item"].transform("nunique")
    has_ni = df["item"].eq("net_income").groupby(
        [df["stock_code"], df["period_end"], df["announcement_id"]], sort=False
    ).transform("max").astype(bool)
    has_rev = df["item"].isin(["revenue", "operating_income"]).groupby(
        [df["stock_code"], df["period_end"], df["announcement_id"]], sort=False
    ).transform("max").astype(bool)
    has_ocf = df["item"].eq("operating_cash_flow").groupby(
        [df["stock_code"], df["period_end"], df["announcement_id"]], sort=False
    ).transform("max").astype(bool)
    has_cost = df["item"].eq("cost_of_revenue").groupby(
        [df["stock_code"], df["period_end"], df["announcement_id"]], sort=False
    ).transform("max").astype(bool)
    has_tax = df["item"].eq("income_tax").groupby(
        [df["stock_code"], df["period_end"], df["announcement_id"]], sort=False
    ).transform("max").astype(bool)
    has_sga = df["item"].eq("sga").groupby(
        [df["stock_code"], df["period_end"], df["announcement_id"]], sort=False
    ).transform("max").astype(bool)
    is_forecast_row = df["item"].isin(FORECAST_ITEMS)
    sparse_summary = (
        (ann_n <= 10) & has_ni & has_rev
        & ~has_ocf & ~has_cost & ~has_tax & ~has_sga
    )
    is_express = sparse_summary & ~is_forecast_row & (announced_before_frd | ~frd_present)
    is_december = df["period_end"].dt.month == 12
    kind = np.select(
        [is_forecast_row, is_express],
        ["forecast", "express_report"],
        default=np.where(is_december, "annual_report", "quarterly_report"),
    )
    # observation_kind 与 period_report_flag 统一为四类报告表单（task-39 口径）。
    df["observation_kind"] = kind
    df["period_report_flag"] = kind
    df["period_report_basis"] = np.select(
        [
            is_forecast_row,
            is_express & announced_before_frd,
            is_express & ~frd_present,
            eq_frd,
            later_frd,
            ~frd_present,
            early_frd,
        ],
        [
            "forecast_item",
            "sparse_summary_before_frd",
            "sparse_summary_frd_missing",
            "frd_match",
            "later_than_frd",
            "frd_missing_period_end",
            "rich_content_before_frd",
        ],
        default="period_end_month",
    )

    # ---- usable_pit_candidate（候选，不是 certified）-----------------------
    df["version_order_authoritative"] = (~df["ambiguous_same_day"]).astype(bool)
    usable = (
        df["mapped_candidate"]
        & ~df["quarantine"]
        & ~df["ambiguous_same_day"]
        & df["available_at"].notna()
    )
    df["usable_pit_candidate"] = usable.astype(bool)
    df["review_status"] = np.select(
        [
            ~df["mapped_candidate"],
            df["quarantine"],
            df["ambiguous_same_day"],
            df["usable_pit_candidate"],
        ],
        ["not_mapped", "quarantined", "ambiguous_same_day", "usable_pit_candidate"],
        default="mapped_not_usable_other",
    )
    # 明确不保留任何“certified”列（撤回认证）。
    df = df.drop(columns=["main_value"], errors="ignore")

    base_cols = [c for c in norm.columns if c in df.columns and c not in REWORK_EXTRA_COLUMNS]
    ordered = [
        *base_cols, "ambiguous_same_day", "version_order_authoritative",
        "frd_announce_date", "first_disclosure_status", "period_report_flag",
        "period_report_basis",
        "announced_before_frd", "available_at_basis",
        "mapped_candidate", "quarantine", "quarantine_reason", "quarantine_group",
        "usable_pit_candidate", "review_status",
    ]
    ordered = list(dict.fromkeys(ordered))
    df = df[ordered].copy()

    reclass: dict[str, Any] = {}
    if old_official_arr is not None and len(old_official_arr) == len(df):
        ann_mask = df["mapped_candidate"].to_numpy(dtype=bool) & (df["period_end"].dt.month.to_numpy() == 12)
        tmp = pd.DataFrame({
            "stock_code": df["stock_code"].to_numpy()[ann_mask],
            "period_end": df["period_end"].to_numpy()[ann_mask],
            "field_name": df["field_name"].to_numpy()[ann_mask],
            "old_ok": old_official_arr[ann_mask],
            "new_annual": (df["period_report_flag"].to_numpy() == "annual_report")[ann_mask],
        })
        if len(tmp):
            gg = tmp.groupby(["stock_code", "period_end", "field_name"], sort=False).agg(
                old_ok=("old_ok", "max"), new_annual=("new_annual", "max"),
            ).reset_index()
            old_lost = ~gg["old_ok"]
            restored = old_lost & gg["new_annual"]
            residual = old_lost & ~gg["new_annual"]
            reclass = {
                "annual_field_groups_total": int(len(gg)),
                "old_scheme_annual_field_groups_lost": int(old_lost.sum()),
                "old_scheme_annual_lost_stocks": int(gg.loc[old_lost, "stock_code"].nunique()),
                "new_annual_field_groups": int(gg["new_annual"].sum()),
                "restored_to_annual_field_groups": int(restored.sum()),
                "restored_to_annual_stocks": int(gg.loc[restored, "stock_code"].nunique()),
                "residual_express_only_field_groups": int(residual.sum()),
                "residual_express_only_stocks": int(gg.loc[residual, "stock_code"].nunique()),
                "old_official_but_now_nonannual_field_groups": int((gg["old_ok"] & ~gg["new_annual"]).sum()),
            }
    stats.update({
        "mapped_candidate_rows": int(df["mapped_candidate"].sum()),
        "usable_pit_candidate_rows": int(df["usable_pit_candidate"].sum()),
        "quarantine_rows": int(df["quarantine"].sum()),
        "quarantine_group_rows": int(df["quarantine_group"].sum()),
        "value_row_quarantine_rows": int(value_row_flag.sum()),
        "ambiguous_same_day_rows": int(df["ambiguous_same_day"].sum()),
        "floor_rows": int(floor.sum()),
        "floor_frd_override_rows": int(floor_with_frd.sum()),
        "floor_withheld_rows": int(floor_without_frd.sum()),
        "announced_before_frd_rows": int(announced_before_frd.sum()),
        "announced_before_frd_quarantined_rows": int((announced_before_frd & df["quarantine"]).sum()),
        "frd_missing_rows": int((~frd_present).sum()),
        "available_at_null_rows": int(df["available_at"].isna().sum()),
        "quarantine_rule_counts": {
            "abs_value_gt_1e15": int(flag_abs.sum()),
            "negative_nonnegative_item": int(flag_neg.sum()),
            "value_ratio_vs_main_extreme": int(flag_ratio.sum()),
            "relative_diff_vs_main_gt15pct": int(flag_diff.sum()),
            "group_contains_quarantined_row": int(df["quarantine_group"].sum()),
            "period_end_floor_future_leak": int(floor.sum()),
        },
        "period_report_flag_counts": {
            str(k): int(v) for k, v in df["period_report_flag"].value_counts().items()
        },
        "observation_kind_counts": {
            str(k): int(v) for k, v in df["observation_kind"].value_counts().items()
        },
        "period_report_basis_counts": {
            str(k): int(v) for k, v in df["period_report_basis"].value_counts().items()
        },
        "express_rows_usable": int((df["observation_kind"].eq("express_report") & df["usable_pit_candidate"]).sum()),
        "annual_rows_frd_missing": int((df["observation_kind"].eq("annual_report") & df["frd_announce_date"].isna()).sum()),
        "report_flag_reclassification": reclass,
        "first_disclosure_status_counts": {
            str(k): int(v) for k, v in df["first_disclosure_status"].value_counts().items()
        },
        "revision_kind_counts": {
            str(k): int(v) for k, v in df["revision_kind"].value_counts().items()
        },
        "review_status_counts": {
            str(k): int(v) for k, v in df["review_status"].value_counts().items()
        },
        "mapped_candidate_by_year": {
            str(int(y)): int(n)
            for y, n in df.loc[df["mapped_candidate"]].groupby(df["period_end"].dt.year).size().items()
        },
        "usable_pit_candidate_by_year": {
            str(int(y)): int(n)
            for y, n in df.loc[df["usable_pit_candidate"]].groupby(df["period_end"].dt.year).size().items()
        },
        "quarantine_by_year": {
            str(int(y)): int(n)
            for y, n in df.loc[df["quarantine"]].groupby(df["period_end"].dt.year).size().items()
        },
    })
    return df, stats


def apply_cninfo_semantics(
    revised: pd.DataFrame,
    cninfo: pd.DataFrame | None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """task-51：用 v55 ``announcement_timeline`` 重算报告期/首次披露/修订语义。

    输入 ``revised`` 为 ``apply_review_rework`` 的 task-39 输出（内容型年/季报/快报/预告分类）；
    ``cninfo`` 为 v55 时间轴投影（至少含 announcement_id, stock_code, announce_date,
    announcement_at, title_kind, period_type, inferred_report_date, title）。
    只加 CNINFO 审计列与重标语义；不改 value / quarantine / available_at / usable 的保守性。
    """
    df = revised.copy().reset_index(drop=True)
    df = df.drop(columns=[c for c in CNINFO_EXTRA_COLUMNS if c in df.columns], errors="ignore")
    n = len(df)
    alpha = df["observation_kind"].astype(str).to_numpy()
    old_status = df["first_disclosure_status"].fillna("").astype(str).to_numpy()
    old_rev = df["revision_kind"].fillna("").astype(str).to_numpy()
    ambiguous = df["ambiguous_same_day"].fillna(False).to_numpy(dtype=bool)
    vorder = df["version_order"].to_numpy()
    first_v = vorder == 1
    period_end = pd.to_datetime(df["period_end"]).dt.normalize()
    ann_date = pd.to_datetime(df["announcement_date"]).dt.normalize()

    if cninfo is None or len(cninfo) == 0:
        cn = pd.DataFrame(columns=[
            "announcement_id", "stock_code", "announce_date", "announcement_at",
            "title_kind", "period_type", "inferred_report_date", "title",
        ])
    else:
        cn = cninfo.copy()
        cn["announcement_id"] = cn["announcement_id"].astype(str)
        cn["stock_code"] = cn["stock_code"].astype(str)
        for c in ("announce_date", "inferred_report_date"):
            cn[c] = pd.to_datetime(cn[c], errors="coerce").dt.normalize()
        cn["title_kind"] = cn.get("title_kind", pd.Series("", index=cn.index)).fillna("").astype(str)
        cn["period_type"] = cn.get("period_type", pd.Series("", index=cn.index)).fillna("").astype(str)
        cn["title"] = cn.get("title", pd.Series("", index=cn.index)).fillna("").astype(str)
        cn["announcement_at"] = pd.to_datetime(cn["announcement_at"], errors="coerce")
        cn = cn.drop_duplicates("announcement_id", keep="first")

    # ---- 年报表存在性证据（只认真正年报；不含 period_excluded 修订版）--------
    ev = cn.loc[
        cn["period_type"].eq("annual")
        & cn["title_kind"].isin(["period_report", "other", "period_report_no_year"])
    ].copy()
    if len(ev):
        year = ev["title"].str.extract(r"(20\d{2})")[0]
        fallback = pd.to_datetime(year + "-12-31", errors="coerce")
        ev["report_date"] = ev["inferred_report_date"].where(ev["inferred_report_date"].notna(), fallback)
        ev = ev.loc[ev["report_date"].notna(), ["stock_code", "report_date", "announce_date"]]
        ev["report_date"] = pd.to_datetime(ev["report_date"]).dt.normalize()
        ev["announce_date"] = pd.to_datetime(ev["announce_date"]).dt.normalize()
        ev = ev.drop_duplicates()
        same_idx = pd.MultiIndex.from_frame(ev).get_indexer(
            pd.MultiIndex.from_arrays([df["stock_code"].astype(str), period_end, ann_date])
        )
        same_day = same_idx >= 0
        ev_min = ev.groupby(["stock_code", "report_date"])["announce_date"].min()
        min_idx = ev_min.index.get_indexer(
            pd.MultiIndex.from_arrays([df["stock_code"].astype(str), period_end])
        )
        min_dates = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
        valid = min_idx >= 0
        if valid.any():
            min_dates.loc[valid] = ev_min.to_numpy()[min_idx[valid]]
        earlier = valid & (min_dates.to_numpy() < ann_date.to_numpy())
    else:
        same_day = np.zeros(n, dtype=bool)
        earlier = np.zeros(n, dtype=bool)

    # ---- JOIN v55 时间轴 -------------------------------------------------
    cv = cn[[
        "announcement_id", "stock_code", "announce_date", "announcement_at",
        "title_kind", "period_type", "inferred_report_date",
    ]].rename(columns={
        "stock_code": "_cn_stock", "announce_date": "cninfo_announcement_date",
        "announcement_at": "cninfo_announcement_at", "title_kind": "cninfo_title_kind",
        "period_type": "cninfo_period_type", "inferred_report_date": "cninfo_inferred_report_date",
    })
    df = df.merge(cv, on="announcement_id", how="left", indicator="_cn_merge")
    matched = df["_cn_merge"].eq("both").to_numpy(dtype=bool)
    stock_mismatch = matched & (df["_cn_stock"].fillna("").astype(str).to_numpy() != df["stock_code"].astype(str).to_numpy())
    df = df.drop(columns=["_cn_merge", "_cn_stock"], errors="ignore")
    df["cninfo_matched"] = matched
    df["cninfo_time_verified"] = matched
    df["cninfo_announcement_date"] = pd.to_datetime(df["cninfo_announcement_date"]).dt.normalize()
    df["cninfo_inferred_report_date"] = pd.to_datetime(df["cninfo_inferred_report_date"]).dt.normalize()
    df["cninfo_title_kind"] = df["cninfo_title_kind"].fillna("")
    df["cninfo_period_type"] = df["cninfo_period_type"].fillna("")
    at = pd.to_datetime(df["cninfo_announcement_at"], errors="coerce")
    try:
        if getattr(at.dt, "tz", None) is not None:
            at = at.dt.tz_convert("Asia/Shanghai")
        elif at.notna().any():
            at = at.dt.tz_localize("Asia/Shanghai", ambiguous="NaT", nonexistent="NaT")
    except Exception:
        at = pd.to_datetime(df["cninfo_announcement_at"], errors="coerce")
    df["cninfo_announcement_at"] = at
    df["cninfo_same_day_annual"] = same_day
    df["cninfo_earlier_annual"] = earlier
    df["cninfo_original_annual_exists"] = same_day | earlier
    inf = df["cninfo_inferred_report_date"]
    mismatch = matched & inf.notna().to_numpy() & (inf.to_numpy() != period_end.to_numpy())
    df["cninfo_report_period_mismatch"] = mismatch
    date_mismatch = matched & df["cninfo_announcement_date"].notna().to_numpy() & (
        df["cninfo_announcement_date"].to_numpy() != ann_date.to_numpy()
    )
    df["cninfo_announcement_date_mismatch"] = date_mismatch
    # 公告时间是否晚于 available_at（北京时间 naive 比较）；理论应为 0。
    at_naive = at.dt.tz_localize(None) if getattr(at.dt, "tz", None) is not None else at
    avail = pd.to_datetime(df["available_at"])
    after_avail = matched & at_naive.notna().to_numpy() & (at_naive.to_numpy() > avail.to_numpy())

    title_kind = df["cninfo_title_kind"].astype(str).to_numpy()
    ptype = df["cninfo_period_type"].astype(str).to_numpy()
    is_expr = alpha == "express_report"
    is_fc = alpha == "forecast"
    is_ann = alpha == "annual_report"
    is_qtr = alpha == "quarterly_report"
    is_pe = matched & (title_kind == "period_excluded")
    is_qsq = np.isin(ptype, ["q1", "semi_annual", "q3"])
    is_annpt = ptype == "annual"

    new_kind = alpha.copy()
    new_status = old_status.copy()
    new_rev = old_rev.copy()
    report_context = np.full(n, "unmatched", dtype=object)
    cninfo_kind = np.full(n, "unmatched", dtype=object)
    report_context[is_expr] = "express_report"
    report_context[is_fc] = "forecast"
    cninfo_kind[is_expr] = "express_report"
    cninfo_kind[is_fc] = "forecast"

    m_ann = matched & is_ann
    m_qtr = matched & is_qtr
    # 正常 annual（排除修订版 / 季报比较数 / 年报报告期错配）
    m_norm_ann = m_ann & ~is_pe & ~is_qsq & ~(is_annpt & mismatch)
    report_context[m_norm_ann] = "annual_report"
    cninfo_kind[m_norm_ann] = "annual_report"
    for tk, ctx in (
        ("other", "annual_report_title_other"),
        ("period_report_no_year", "annual_report_no_year"),
        ("correction_related", "correction_related_other"),
    ):
        mm = m_norm_ann & (title_kind == tk)
        report_context[mm] = ctx
        cninfo_kind[mm] = ctx
    # 正常 quarterly（含季报的 period_report / other / no_year；period_excluded 另处理）
    m_norm_qtr = m_qtr & ~is_pe
    report_context[m_norm_qtr] = "quarterly_report"
    cninfo_kind[m_norm_qtr] = "quarterly_report"
    for tk, ctx in (
        ("other", "quarterly_report_title_other"),
        ("period_report_no_year", "quarterly_report_no_year"),
        ("correction_related", "correction_related_other"),
    ):
        mm = m_norm_qtr & (title_kind == tk)
        report_context[mm] = ctx
        cninfo_kind[mm] = ctx

    # 正常年度报告（CNINFO 验证为 period_report/other全文/no_year 的年度报告，且非修订/
    # 非季报比较数/报告期一致）：无论 Alpha version_order 是否因前置快报而为 2，年报本身
    # 就是 original（例：000001 2019 快报 order1 + 年报 order2；300962 等）。
    normal_ann_verified = (
        m_norm_ann & ~ambiguous
        & np.isin(title_kind, ["period_report", "other", "period_report_no_year"])
    )
    new_status[normal_ann_verified] = "original_confirmed"

    # ---- A. period_excluded：修订版/更新后/更正版本 → 后续修订，不是首次 ----
    pe_ann = is_pe & is_ann
    pe_qtr = is_pe & is_qtr
    m_pe = pe_ann | pe_qtr
    new_status[m_pe] = "later_revision"
    new_rev[m_pe] = "restatement"
    # period_excluded 且 CNINFO 报告期是 q1/semi/q3 → 季报（上年比较数）修订
    new_kind[pe_ann & is_qsq] = "quarterly_report"
    report_context[pe_ann & is_qsq] = "comparison_in_quarterly"
    cninfo_kind[pe_ann & is_qsq] = "quarterly_prior_year_revision"
    report_context[pe_ann & ~is_qsq] = "annual_revision"
    cninfo_kind[pe_ann & ~is_qsq] = "annual_revision"
    report_context[pe_qtr] = "quarterly_revision"
    cninfo_kind[pe_qtr] = "quarterly_revision"

    # ---- B. Alpha annual_report × CNINFO q1/semi/q3：季报中的上年比较数 ------
    m_comp = m_ann & is_qsq & ~is_pe
    new_kind[m_comp] = "quarterly_report"
    report_context[m_comp] = "comparison_in_quarterly"
    cninfo_kind[m_comp] = "quarterly_prior_year"
    comp_status = np.where(
        same_day, "same_day_quarterly_prior_year",
        np.where(earlier, "later_quarterly_prior_year", "quarterly_prior_year_comparison"),
    )
    mm = m_comp & ~ambiguous & first_v
    new_status[mm] = comp_status[mm]
    mm2 = m_comp & ~ambiguous & ~first_v
    new_status[mm2] = "not_applicable_later_version"

    # ---- C. period_type=annual 但 inferred_report_date != period_end --------
    m_mm = m_ann & is_annpt & mismatch & ~is_pe
    report_context[m_mm] = "annual_period_mismatch"
    cninfo_kind[m_mm] = "annual_period_mismatch"
    new_status[m_mm & ~ambiguous & first_v] = "first_observed_later_comparative"
    new_status[m_mm & ~ambiguous & ~first_v] = "not_applicable_later_version"
    new_rev[m_mm & ~ambiguous & first_v] = "later_observed"
    new_rev[m_mm & ~ambiguous & ~first_v] = "restatement"
    new_rev[m_mm & ambiguous] = "ambiguous_same_day"

    # ---- 通用守卫：original_confirmed 仅留给 CNINFO 验证为正常年/季报的行 ----
    allowed_orig = (
        matched & ~is_pe & ~mismatch
        & np.isin(title_kind, ["period_report", "other", "period_report_no_year"])
        & ((is_ann & ~is_qsq) | is_qtr)
    )
    bad_orig = matched & (new_status == "original_confirmed") & ~allowed_orig
    new_status[bad_orig] = "first_observed_later_comparative"
    bad_rev = bad_orig & ~ambiguous
    new_rev[bad_rev] = np.where(vorder[bad_rev] > 1, "restatement", "later_observed")

    # ---- D. unmatched：不再凭 FRD 相等授 original_confirmed -----------------
    is_periodic = is_ann | is_qtr
    m_un = (~matched) & is_periodic
    report_context[m_un] = "unmatched"
    cninfo_kind[m_un] = "unmatched"
    m_un_over = m_un & ~ambiguous & (new_status != "not_applicable_later_version")
    new_status[m_un_over] = "cninfo_unverified"
    # 快报/预告未匹配：不改变其报告类型/时点语义，但同样不能凭 FRD 相等保留 original_confirmed。
    m_fc_orig = (~matched) & (is_expr | is_fc) & (new_status == "original_confirmed")
    new_status[m_fc_orig] = "cninfo_unverified"

    df["observation_kind"] = new_kind
    df["period_report_flag"] = new_kind
    df["first_disclosure_status"] = new_status
    df["revision_kind"] = new_rev
    df["report_context"] = report_context
    df["cninfo_report_kind"] = cninfo_kind
    df["cninfo_revision_flag"] = is_pe
    df["cninfo_revision_only"] = is_pe & is_ann & ~(same_day | earlier)

    # ---- 审计（只读统计，不改值/不改 available_at/quarantine）---------------
    def _counts(arr: np.ndarray, mask: np.ndarray | None = None) -> dict[str, int]:
        s = pd.Series(arr) if mask is None else pd.Series(arr[mask])
        return {str(k): int(v) for k, v in s.value_counts().items()}

    old_orig = old_status == "original_confirmed"
    pe_ann_rows = matched & is_ann & is_pe
    pe_qtr_rows = matched & is_qtr & is_pe
    comp_rows = matched & is_ann & is_qsq
    comp_pr_rows = comp_rows & (title_kind == "period_report")
    mm_rows = m_mm
    un_ann = (~matched) & is_ann
    un_qtr = (~matched) & is_qtr
    floor_bool = df["period_end_floor_applied"].fillna(False).to_numpy(dtype=bool)
    audit: dict[str, Any] = {
        "matched_rows": int(matched.sum()),
        "unmatched_rows": int((~matched).sum()),
        "matched_announcement_ids": int(df.loc[matched, "announcement_id"].nunique()),
        "matched_stocks": int(df.loc[matched, "stock_code"].nunique()),
        "unmatched_by_kind": _counts(alpha, ~matched),
        "matched_by_kind_before": _counts(alpha, matched),
        "announcement_date_mismatch_rows": int(date_mismatch.sum()),
        "announcement_after_available_rows": int(after_avail.sum()),
        "cninfo_stock_code_mismatch_rows": int(stock_mismatch.sum()),
        "report_period_mismatch_rows": int(mismatch.sum()),
        "annual_report_period_mismatch_rows": int((mismatch & is_ann).sum()),
        "annual_report_total_before": int(is_ann.sum()),
        "annual_report_total_after": int((new_kind == "annual_report").sum()),
        "annual_moved_to_quarterly_rows": int((is_ann & (new_kind == "quarterly_report")).sum()),
        "original_confirmed_before": int(old_orig.sum()),
        "original_confirmed_after": int((new_status == "original_confirmed").sum()),
        "original_confirmed_removed": int(old_orig.sum() - (new_status == "original_confirmed").sum()),
        "observation_kind_counts_after": _counts(new_kind),
        "first_disclosure_status_counts_after": _counts(new_status),
        "revision_kind_counts_after": _counts(new_rev),
        "report_context_counts": _counts(report_context),
        "cninfo_report_kind_counts": _counts(cninfo_kind),
        "period_excluded": {
            "annual_rows": int(pe_ann_rows.sum()),
            "annual_ids": int(df.loc[pe_ann_rows, "announcement_id"].nunique()),
            "annual_stocks": int(df.loc[pe_ann_rows, "stock_code"].nunique()),
            "annual_original_confirmed_before": int((pe_ann_rows & old_orig).sum()),
            "annual_status_after": _counts(new_status, pe_ann_rows),
            "annual_revision_kind_after": _counts(new_rev, pe_ann_rows),
            "annual_revision_only_rows": int((pe_ann_rows & df["cninfo_revision_only"].to_numpy(dtype=bool)).sum()),
            "quarterly_rows": int(pe_qtr_rows.sum()),
            "quarterly_original_confirmed_before": int((pe_qtr_rows & old_orig).sum()),
            "quarterly_status_after": _counts(new_status, pe_qtr_rows),
            "all_rows": int(m_pe.sum()),
            "all_original_confirmed_before": int((m_pe & old_orig).sum()),
        },
        "quarterly_prior_year": {
            "alpha_annual_rows_all_titlekinds": int(comp_rows.sum()),
            "alpha_annual_rows_period_report_only": int(comp_pr_rows.sum()),
            "original_confirmed_before": int((comp_rows & old_orig).sum()),
            "original_confirmed_before_period_report_only": int((comp_pr_rows & old_orig).sum()),
            "status_after": _counts(new_status, comp_rows),
            "status_after_period_report_only": _counts(new_status, comp_pr_rows),
            "revision_kind_after": _counts(new_rev, comp_rows),
            "same_day_annual_rows": int((comp_rows & same_day).sum()),
            "earlier_annual_rows": int((comp_rows & earlier & ~same_day).sum()),
            "no_annual_rows": int((comp_rows & ~same_day & ~earlier).sum()),
            "stocks": int(df.loc[comp_rows, "stock_code"].nunique()),
        },
        "annual_period_mismatch": {
            "rows": int(mm_rows.sum()),
            "ids": int(df.loc[mm_rows, "announcement_id"].nunique()),
            "stocks": int(df.loc[mm_rows, "stock_code"].nunique()),
            "original_confirmed_before": int((mm_rows & old_orig).sum()),
            "status_after": _counts(new_status, mm_rows),
            "revision_kind_after": _counts(new_rev, mm_rows),
        },
        "quarterly_period_mismatch": {
            "rows": int((matched & is_qtr & ~is_pe & mismatch).sum()),
            "original_confirmed_before": int((matched & is_qtr & ~is_pe & mismatch & old_orig).sum()),
            "status_after": _counts(new_status, matched & is_qtr & ~is_pe & mismatch),
        },
        "other_annual_fulltext": {
            "rows": int((m_ann & (title_kind == "other")).sum()),
            "status_after": _counts(new_status, m_ann & (title_kind == "other")),
            "no_year_rows": int((m_ann & (title_kind == "period_report_no_year")).sum()),
            "no_year_status_after": _counts(new_status, m_ann & (title_kind == "period_report_no_year")),
        },
        "normal_annual": {
            "rows": int(m_norm_ann.sum()),
            "original_confirmed_after": int((m_norm_ann & (new_status == "original_confirmed")).sum()),
            "restored_original_rows": int((normal_ann_verified & ~old_orig).sum()),
            "status_after": _counts(new_status, m_norm_ann),
        },
        "unmatched_periodic": {
            "annual_rows": int(un_ann.sum()),
            "annual_ids": int(df.loc[un_ann, "announcement_id"].nunique()),
            "annual_status_after": _counts(new_status, un_ann),
            "quarterly_rows": int(un_qtr.sum()),
            "quarterly_ids": int(df.loc[un_qtr, "announcement_id"].nunique()),
            "quarterly_status_after": _counts(new_status, un_qtr),
        },
        "unmatched_express_forecast_original_cleared": int(m_fc_orig.sum()),
        "floor": {
            "rows": int(floor_bool.sum()),
            "matched_rows": int((floor_bool & matched).sum()),
            "unmatched_rows": int((floor_bool & ~matched).sum()),
            "quarantined_rows": int((floor_bool & df["quarantine"].to_numpy(dtype=bool)).sum()),
            "kind_after": _counts(new_kind, floor_bool),
            "status_after": _counts(new_status, floor_bool),
        },
        "status_violations": int((~np.isin(new_status, list(FIRST_DISCLOSURE_STATUS_VALUES))).sum()),
        "revision_violations": int((~np.isin(new_rev, list(REVISION_KIND_VALUES))).sum()),
    }
    return df, audit


DERIVED_EQUITY_COLUMNS: tuple[str, ...] = (
    "observation_key", "stock_code", "statement", "item", "field_name",
    "mapping_kind", "observation_kind", "period_start", "period_end", "value", "unit",
    "announcement_id", "announcement_date", "available_at", "available_precision",
    "version_group_key", "version_order", "version_count", "previous_observation_key",
    "revision_kind", "value_changed_from_previous", "is_same_value_repeat",
    "is_latest_version", "timing_flag", "period_end_floor_applied",
    "same_announced_multiple_announcements", "ambiguous_same_day",
    "version_order_authoritative", "frd_announce_date", "first_disclosure_status",
    "period_report_flag", "period_report_basis", "announced_before_frd",
    "available_at_basis", "mapped_candidate", "quarantine", "quarantine_reason",
    "quarantine_group", "usable_pit_candidate", "review_status",
    "derivation", "derived_from_observation_keys", "source", "pit_certified",
    "source_file", "source_sha256", "source_row_no",
)


def derive_total_equity(revised: pd.DataFrame) -> pd.DataFrame:
    """由**同一公告版本**的 total_assets − total_liabilities 推导真实 total_equity。

    不把 stockholders_equity（归母）冒充 total_equity；仅当同一
    (stock_code, period_end, announcement_id) 下资产与负债都存在时生成一行。
    任一源行被 quarantine / ambiguous 时，派生行也标 quarantine/ambiguous 且
    usable_pit_candidate=False；不修改源行值。
    """
    keep = [
        "observation_key", "stock_code", "period_end", "announcement_id",
        "announcement_date", "value", "available_at", "quarantine",
        "quarantine_reason", "usable_pit_candidate", "ambiguous_same_day",
        "frd_announce_date", "first_disclosure_status", "period_report_flag",
        "period_report_basis", "announced_before_frd", "available_at_basis",
        "revision_kind", "version_order", "version_count", "is_latest_version",
        "timing_flag", "period_end_floor_applied", "observation_kind",
        "same_announced_multiple_announcements", "source_file", "source_sha256",
        "source_row_no", "quarantine_group", "available_precision",
    ]
    assets = revised.loc[revised["item"] == "total_assets", keep].copy()
    liab = revised.loc[revised["item"] == "total_liabilities", keep].copy()
    if not len(assets) or not len(liab):
        return pd.DataFrame(columns=list(DERIVED_EQUITY_COLUMNS))
    merged = assets.merge(
        liab, on=["stock_code", "period_end", "announcement_id"],
        suffixes=("_a", "_l"), how="inner",
    )
    if not len(merged):
        return pd.DataFrame(columns=list(DERIVED_EQUITY_COLUMNS))
    value = (merged["value_a"] - merged["value_l"]).astype("float64")
    quarantine = (merged["quarantine_a"] | merged["quarantine_l"]).astype(bool)
    ambiguous = (merged["ambiguous_same_day_a"] | merged["ambiguous_same_day_l"]).astype(bool)
    usable = (
        merged["usable_pit_candidate_a"] & merged["usable_pit_candidate_l"]
        & ~quarantine & ~ambiguous
        & merged["available_at_a"].notna() & merged["available_at_l"].notna()
    )
    reason = (
        merged["quarantine_reason_a"].fillna("") + ";"
        + merged["quarantine_reason_l"].fillna("")
    ).str.strip(";").str.replace(";;", ";", regex=False)
    available_at = merged[["available_at_a", "available_at_l"]].max(axis=1)
    out = pd.DataFrame({
        "stock_code": merged["stock_code"],
        "statement": "balance_sheet",
        "item": "total_equity_derived",
        "field_name": "total_equity",
        "mapping_kind": "derived_equity_identity",
        "observation_kind": merged["observation_kind_a"],
        "period_start": pd.NaT,
        "period_end": merged["period_end"],
        "value": value,
        "unit": "CNY",
        "announcement_id": merged["announcement_id"],
        "announcement_date": merged["announcement_date_a"],
        "available_at": available_at,
        "available_precision": merged["available_precision_a"],
        "version_order": merged["version_order_a"],
        "version_count": merged["version_count_a"],
        "revision_kind": merged["revision_kind_a"],
        "is_latest_version": merged["is_latest_version_a"],
        "timing_flag": merged["timing_flag_a"],
        "period_end_floor_applied": merged["period_end_floor_applied_a"],
        "same_announced_multiple_announcements": merged["same_announced_multiple_announcements_a"],
        "ambiguous_same_day": ambiguous,
        "version_order_authoritative": ~ambiguous,
        "frd_announce_date": merged["frd_announce_date_a"],
        "first_disclosure_status": merged["first_disclosure_status_a"],
        "period_report_flag": merged["period_report_flag_a"],
        "period_report_basis": merged["period_report_basis_a"],
        "announced_before_frd": merged["announced_before_frd_a"],
        "available_at_basis": merged["available_at_basis_a"],
        "mapped_candidate": True,
        "quarantine": quarantine,
        "quarantine_reason": reason,
        "quarantine_group": merged["quarantine_group_a"] | merged["quarantine_group_l"],
        "usable_pit_candidate": usable.astype(bool),
        "review_status": np.select(
            [quarantine, ambiguous, usable],
            ["quarantined", "ambiguous_same_day", "usable_pit_candidate"],
            default="mapped_not_usable_other",
        ),
        "derivation": "total_assets - total_liabilities",
        "derived_from_observation_keys": merged["observation_key_a"] + "|" + merged["observation_key_l"],
        "source": "alphapilot_opendata_derived",
        "pit_certified": False,
        "source_file": merged["source_file_a"],
        "source_sha256": merged["source_sha256_a"],
        "source_row_no": merged["source_row_no_a"],
    })
    out["observation_key"] = _hash_tokens(
        out["stock_code"].astype(str) + "|total_equity|" + _date_token(out["period_end"])
        + "|" + out["announcement_id"].astype(str) + "|" + _value_token(out["value"]),
        "ao_eq_",
    )
    out["version_group_key"] = _hash_tokens(
        out["stock_code"].astype(str) + "|total_equity_derived|" + _date_token(out["period_end"]),
        "ag_eq_",
    )
    out = out.sort_values(["version_group_key", "announcement_date", "announcement_id"], kind="mergesort")
    grouped = out.groupby("version_group_key", sort=False)
    out["version_order"] = grouped.cumcount().astype("int64") + 1
    out["version_count"] = grouped["version_group_key"].transform("size").astype("int64")
    out["is_latest_version"] = out["version_order"] == out["version_count"]
    out["previous_observation_key"] = out["observation_key"].shift(1).where(out["version_order"] > 1)
    prev_value = out["value"].shift(1)
    out["value_changed_from_previous"] = ((out["version_order"] > 1) & (out["value"] != prev_value)).fillna(False).astype(bool)
    out["is_same_value_repeat"] = ((out["version_order"] > 1) & (out["value"] == prev_value)).fillna(False).astype(bool)
    return out[list(DERIVED_EQUITY_COLUMNS)].reset_index(drop=True)
