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
        "note": "归母股东权益（不是 total_equity；值匹配 99.0%；total_equity 仅 19.8%）",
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
    df["revision_kind"] = np.where(df["version_order"] == 1, "original", "restatement")

    # 同公告日多公告（顺序只能按 announcement id 数值假设）
    day_counts = df.groupby(["version_group_key", "announcement_date"], sort=False)["announcement_id"].transform("nunique")
    df["same_announced_multiple_announcements"] = (day_counts > 1).astype(bool)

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
        "original_rows": int((df["version_order"] == 1).sum()),
        "restatement_rows": int((df["version_order"] > 1).sum()),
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
            "original_rows": int((norm["version_order"] == 1).sum()),
            "restatement_rows": int((norm["version_order"] > 1).sum()),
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
