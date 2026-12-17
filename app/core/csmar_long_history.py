"""CSMAR C17 本地附件（1990–2014）A 股 as-reported 年度字段观测与版本 staging。

来源事实（task-29 实测，2026-12-17）：

* ``FS_Combas.dta``（资产负债表）/``FS_Comins.dta``（利润表）/``FS_Comscfd.dta``
  （现金流量表直接法）是 CSMAR 年度/季度报表库：``Accper`` 为 ``YYYY-12-31`` 的行是
  当年年报原始报表数；``Accper`` 为次年 ``YYYY-01-01`` 的行是**次年年度报告中的期初/比较数
  （第一层重述）**。只取 ``Typrep='A'``（合并报表）的 A 股代码（排除 200/900 B 股等）。
* ``FAR_Finidx.dta`` 的 ``Annodt`` 是年报公布日（date-only）。本模块：
  - 原始 12-31 值：``containing_report_date = YYYY-12-31``，可见时间 = 该报告期 FAR Annodt
    后的下一交易日 00:00（保守，date-only）；**不用主库旧 declare_date**。
  - 01-01 比较行：归属报告期 = 上一年 12-31；包含它的年度报告 = 该 01-01 所在年份的
    ``YYYY-12-31``；可见时间 = 该报告 FAR Annodt 后的下一交易日。若 Annodt 缺失则
    ``timing_certified=False``，不认证。
  - ``IfCorrect=1`` / ``DeclareDate`` 是**更正事件标识/日期**，不是原始值的首见时间；版本表另
    生成 ``correction_value_unknown`` 事件（值未知，不认证）。
* 与主库对照：同一 (stock, statement, field, period_end) 比较主库值 vs 原始 12-31 / 01-01
  比较行，分类 ``close_only`` / ``open_only_restated`` / ``both_equal`` / ``neither`` /
  ``main_missing``；``open_only_restated`` 且主库 declare_date 早于比较行报告日 → 前视 flag；
  ``neither`` → quarantine flag。不写主库。
* CNINFO 2001 年报摘要（000001，2002-04-18 20:44，announcementId=573581）实锤 1999/2000
  的"调整前/调整后"值：1999 有第三层（原始 → 2000 年报比较 → 2001 年报再调整），2000 有两层
  （原始 → 2001 年报调整）。本模块把已人工核对的三层写入版本链，其余不臆造。
* 所有 staging 行 ``pit_certified=False``（来源级认证待 root/公告级复核）；``timing_certified``
  仅表示 Annodt 存在且已按下一交易日保守换算，不等于公告级认证。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from app.core.alpha_financial_history import compute_available_at

SOURCE = "csmar_c17_long_history"
AVAILABLE_PRECISION = "date_only_conservative"
DEFAULT_UNIT = "CNY"
STAGING_PIT_CERTIFIED = False

#: A 股代码前缀（排除 200/900 B 股、430/830/831/832/920 等非 A 股）。
A_SHARE_PREFIXES: tuple[str, ...] = (
    "000", "001", "002", "003", "300", "301", "600", "601", "603", "605", "688", "689",
)

STATEMENT_FILES: dict[str, str] = {
    "balance_sheet": "FS_Combas.dta",
    "income_statement": "FS_Comins.dta",
    "cash_flow": "FS_Comscfd.dta",
}

#: (statement, field) → 源列/列号/口径/主库对应列。列号为 DTA 中 1-based 列位置（已用
#: pyreadstat metadataonly 实测）。年度口径：只取 12-31 原始行与 01-01 比较行。
FIELD_MAPPING: dict[str, dict[str, dict[str, Any]]] = {
    "balance_sheet": {
        "total_assets": {
            "source_file": "FS_Combas.dta", "column": "A001000000", "column_index": 81,
            "label": "资产总计", "main_table": "balance_sheet", "main_column": "total_assets",
            "note": "资产总计；12-31 原始行=当年年报值，01-01 比较行=次年重述期初值",
        },
        "total_liabilities": {
            "source_file": "FS_Combas.dta", "column": "A002000000", "column_index": 135,
            "label": "负债合计", "main_table": "balance_sheet", "main_column": "total_liabilities",
            "note": "负债合计",
        },
        "total_equity": {
            "source_file": "FS_Combas.dta", "column": "A003000000", "column_index": 153,
            "label": "所有者权益合计", "main_table": "balance_sheet", "main_column": "total_equity",
            "note": "所有者权益合计（含少数股东权益）；不是 FAR A300000",
        },
        "total_equity_parent": {
            "source_file": "FS_Combas.dta", "column": "A003100000", "column_index": 151,
            "label": "归属于母公司所有者权益合计", "main_table": "balance_sheet",
            "main_column": "total_equity_parent",
            "note": "归母权益；FAR A300000 对应此列（000531 1995 实测）",
        },
    },
    "income_statement": {
        "total_operating_revenue": {
            "source_file": "FS_Comins.dta", "column": "B001100000", "column_index": 7,
            "label": "营业总收入", "main_table": "income_statement",
            "main_column": "total_operating_revenue",
            "note": "营业总收入；银行等金融企业口径与主营收入不同，主库对照 neither 较多",
        },
        "revenue": {
            "source_file": "FS_Comins.dta", "column": "B001101000", "column_index": 8,
            "label": "营业收入", "main_table": "income_statement", "main_column": "revenue",
            "note": "营业收入；银行等常为空",
        },
        "operating_profit": {
            "source_file": "FS_Comins.dta", "column": "B001300000", "column_index": 57,
            "label": "营业利润", "main_table": "income_statement",
            "main_column": "operating_profit", "note": "营业利润",
        },
        "total_profit": {
            "source_file": "FS_Comins.dta", "column": "B001000000", "column_index": 63,
            "label": "利润总额", "main_table": "income_statement", "main_column": "total_profit",
            "note": "利润总额",
        },
        "income_tax": {
            "source_file": "FS_Comins.dta", "column": "B002100000", "column_index": 64,
            "label": "减：所得税费用", "main_table": "income_statement",
            "main_column": "income_tax", "note": "所得税费用（列名带'减：'）",
        },
        "net_profit": {
            "source_file": "FS_Comins.dta", "column": "B002000000", "column_index": 67,
            "label": "净利润", "main_table": "income_statement", "main_column": "net_profit",
            "note": "净利润（含少数股东损益）",
        },
        "parent_net_profit": {
            "source_file": "FS_Comins.dta", "column": "B002000101", "column_index": 70,
            "label": "归属于母公司所有者的净利润", "main_table": "income_statement",
            "main_column": "parent_net_profit", "note": "归母净利润",
        },
    },
    "cash_flow": {
        "operating_cash_flow_net": {
            "source_file": "FS_Comscfd.dta", "column": "C001000000", "column_index": 41,
            "label": "经营活动产生的现金流量净额", "main_table": "cash_flow",
            "main_column": "cf_from_operating",
            "note": "经营活动产生的现金流量净额；FS_Comscfd 仅 1998 年起有 12-31 行",
        },
    },
}

FIELD_ORDER: tuple[tuple[str, str], ...] = tuple(
    (statement, field)
    for statement, fields in FIELD_MAPPING.items()
    for field in fields
)

#: 主库对照映射（可用于 summary 的字段级主库对照）。字段名与主表列一一对应。
MAIN_COMPARISON: dict[str, dict[str, tuple[str, str]]] = {
    statement: {
        field: (spec["main_table"], spec["main_column"])
        for field, spec in fields.items()
    }
    for statement, fields in FIELD_MAPPING.items()
}

#: CNINFO 2001 年报摘要（公告时间 2002-04-18 20:44，CSMAR Annodt 2002-04-19；
#: 保守用 2002-04-19，available_at=2002-04-22）的"前三年主要会计数据"表。
#: 源：cninfo/000001_2001_summary_cninfo.html / .txt（announcementId=573581）。
CNINFO_ANNODT = "2002-04-19"
CNINFO_ANN_ID = "573581"
CNINFO_EVIDENCE_REF = "cninfo/000001_2001_summary_cninfo.html"
CNINFO_2001_SUMMARY_ROWS: tuple[dict[str, Any], ...] = (
    # 1999 调整前 / 调整后（2001 年报里的"1999年"两列）
    {"stock_code": "000001", "period_end": "1999-12-31", "statement": "balance_sheet",
     "field_name": "total_assets", "pre_value": 45868972050.0, "adjusted_value": 42734638211.0,
     "cninfo_label": "1999年 调整前 45868972050 / 调整后 42734638211 总资产"},
    {"stock_code": "000001", "period_end": "1999-12-31", "statement": "balance_sheet",
     "field_name": "total_equity", "pre_value": 2900830706.0, "adjusted_value": -36152055.0,
     "cninfo_label": "1999年 调整前 2900830706 / 调整后 -36152055 股东权益"},
    {"stock_code": "000001", "period_end": "1999-12-31", "statement": "income_statement",
     "field_name": "net_profit", "pre_value": 555191092.0, "adjusted_value": 105149665.0,
     "cninfo_label": "1999年 调整前 555191092 / 调整后 105149665 净利润"},
    # 2000 调整前 / 调整后（2001 年报里的"2000年"两列）
    {"stock_code": "000001", "period_end": "2000-12-31", "statement": "balance_sheet",
     "field_name": "total_assets", "pre_value": 67227499769.0, "adjusted_value": 66006167607.0,
     "cninfo_label": "2000年 调整前 67227499769 / 调整后 66006167607 总资产"},
    {"stock_code": "000001", "period_end": "2000-12-31", "statement": "balance_sheet",
     "field_name": "total_equity", "pre_value": 4738883655.0, "adjusted_value": 3517551493.0,
     "cninfo_label": "2000年 调整前 4738883655 / 调整后 3517551493 股东权益"},
    {"stock_code": "000001", "period_end": "2000-12-31", "statement": "income_statement",
     "field_name": "net_profit", "pre_value": 506551785.0, "adjusted_value": 462975563.0,
     "cninfo_label": "2000年 调整前 506551785 / 调整后 462975563 净利润"},
)

#: 2001 年报把 1999 年再调整到新值（本地 CSMAR 01-01 行只保留第一层，不保留这一层）。
#: 只补 000001 1999 三个字段的已人工核对第三层；2000 的 adjusted 值等于 01-01 比较行，
#: 不重复造层，只在版本行上标 cninfo_verification。
CNINFO_VERIFIED_LAYERS: tuple[dict[str, Any], ...] = tuple(
    {
        "stock_code": row["stock_code"], "period_end": row["period_end"],
        "statement": row["statement"], "field_name": row["field_name"],
        "value": row["adjusted_value"], "announcement_date": CNINFO_ANNODT,
        "announcement_id": CNINFO_ANN_ID, "evidence_ref": CNINFO_EVIDENCE_REF,
        "cninfo_label": row["cninfo_label"],
    }
    for row in CNINFO_2001_SUMMARY_ROWS
    if row["period_end"] == "1999-12-31"
)

OBSERVATION_COLUMNS: tuple[str, ...] = (
    "observation_key", "version_group_key", "stock_code", "source_symbol", "statement",
    "field_name", "period_start", "period_end", "source_accper", "row_kind",
    "containing_report_date", "value", "unit", "typrep", "source_file", "source_column",
    "source_column_index", "source_column_label", "source_row_no", "announcement_date",
    "announcement_source", "available_at", "available_precision", "if_correct",
    "correction_date", "correction_dates", "correction_date_count", "timing_status",
    "timing_certified", "certification_status", "pit_certified", "source",
    "main_value", "main_declare_date", "main_compare_status", "main_lookahead_flag",
    "quarantine_flag", "main_declare_before_original_announce",
)

VERSION_COLUMNS: tuple[str, ...] = (
    "version_key", "version_group_key", "stock_code", "statement", "field_name", "period_end",
    "version_order", "version_count", "version_kind", "value", "value_known",
    "announcement_date", "announcement_id", "available_at", "available_precision",
    "source", "source_file", "source_column", "source_column_index", "source_row_no",
    "evidence_ref", "correction_date", "value_changed_from_previous", "is_latest_version",
    "is_latest_known_version", "main_compare_status", "main_lookahead_flag",
    "quarantine_flag", "cninfo_verification", "cninfo_evidence_ref",
    "timing_certified", "pit_certified", "certification_status", "notes",
)

COMPARISON_COLUMNS: tuple[str, ...] = (
    "version_group_key", "stock_code", "statement", "field_name", "period_end",
    "original_value", "original_announcement_date", "comparative_open_value",
    "comparative_announcement_date", "comparative_if_correct",
    "comparative_correction_date", "main_value", "main_declare_date",
    "main_compare_status", "main_lookahead_flag", "quarantine_flag",
    "main_declare_before_original_announce",
)

#: 主库对照的金额容差：1 元（float 表示误差；实测同源值完全相等，远小于 1 元）。
VALUE_TOLERANCE = 1.0


def mapping_table() -> list[dict[str, Any]]:
    """字段映射（含源文件、DTA 列名、1-based 列号、标签、主库列、口径说明）。"""
    rows: list[dict[str, Any]] = []
    for statement, fields in FIELD_MAPPING.items():
        for field_name, spec in fields.items():
            rows.append({
                "statement": statement, "field_name": field_name,
                "main_table": spec["main_table"], "main_column": spec["main_column"],
                "source_file": spec["source_file"], "source_column": spec["column"],
                "source_column_index": spec["column_index"], "label": spec["label"],
                "unit": DEFAULT_UNIT, "note": spec["note"],
            })
    return rows


def is_a_share_code(code: str) -> bool:
    """A 股 6 位代码判定：只接受 A 股前缀，排除 200/900 B 股与其他板块。"""
    text = str(code).strip().zfill(6)
    return text.isdigit() and text[:3] in A_SHARE_PREFIXES


def normalize_stock_code(code: Any) -> str:
    """证券代码规范化为 6 位字符串（保留前导零）。"""
    return str(code).strip().zfill(6)


def _to_day(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _hash_tokens(tokens: pd.Series, prefix: str) -> pd.Series:
    digest = hashlib.blake2b
    return tokens.map(
        lambda text: f"{prefix}{digest(str(text).encode('utf-8'), digest_size=12).hexdigest()}"
    )


def _date_token(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series).dt.strftime("%Y-%m-%d").fillna("")


def _value_token(series: pd.Series) -> pd.Series:
    return series.map(lambda v: "" if pd.isna(v) else repr(float(v)))


def make_version_group_key(frame: pd.DataFrame) -> pd.Series:
    """版本组 = (stock_code, statement, field_name, period_end)。"""
    tokens = (
        frame["stock_code"].astype(str) + "|" + frame["statement"].astype(str) + "|"
        + frame["field_name"].astype(str) + "|" + _date_token(frame["period_end"])
    )
    return _hash_tokens(tokens, "cg_")


def make_observation_key(frame: pd.DataFrame) -> pd.Series:
    """观测幂等键：组 + row_kind + 源行号 + 源日期 + 值（保留原值不改）。"""
    tokens = (
        frame["version_group_key"].astype(str) + "|" + frame["row_kind"].astype(str) + "|"
        + frame["source_accper"].astype(str).str[:10] + "|"
        + frame["source_row_no"].astype(str) + "|" + _value_token(frame["value"])
    )
    return _hash_tokens(tokens, "co_")


def make_version_key(frame: pd.DataFrame) -> pd.Series:
    tokens = (
        frame["version_group_key"].astype(str) + "|" + frame["version_kind"].astype(str) + "|"
        + _date_token(frame["announcement_date"]) + "|" + _value_token(frame["value"])
        + "|" + frame["source_row_no"].astype(str) + "|" + frame["announcement_id"].astype(str)
        + "|" + frame["evidence_ref"].astype(str)
    )
    return _hash_tokens(tokens, "cv_")


def _parse_correction_dates(value: Any) -> list[str]:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return []
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat"}:
        return []
    return re.findall(r"\d{4}-\d{2}-\d{2}", text)


def build_annodt_map(far: pd.DataFrame) -> dict[tuple[str, str], date]:
    """从 FAR_Finidx 建 (6位代码, YYYY-MM-DD) → 年报公布日（date）映射。"""
    df = far.copy()
    lower = {str(c).strip().lower(): c for c in df.columns}
    code_col = lower.get("stkcd") or lower.get("stock_code")
    date_col = lower.get("accper") or lower.get("report_date")
    ann_col = lower.get("annodt")
    if not code_col or not date_col or not ann_col:
        raise ValueError("FAR 需要 Stkcd/Accper/Annodt（或 stock_code/report_date/annodt）列")
    out: dict[tuple[str, str], date] = {}
    for code, report_date, annodt in zip(
        df[code_col], df[date_col], df[ann_col], strict=True,
    ):
        if pd.isna(annodt) or str(annodt).strip() == "":
            continue
        day = _to_day(report_date)
        ann = _to_day(annodt)
        out[(normalize_stock_code(code), day.isoformat())] = ann
    return out


def _prepare_source(statement: str, raw: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """校验并抽取所需源列；返回小写列 frame 与 column 顺序。"""
    mapping = FIELD_MAPPING[statement]
    if raw is None or len(raw.columns) == 0:
        raise ValueError(f"{statement} 源表为空/缺列")
    lower = {str(c).strip().lower(): c for c in raw.columns}
    required_meta = ["stkcd", "accper", "typrep", "ifcorrect", "declaredate"]
    missing = [c for c in required_meta if c not in lower]
    for spec in mapping.values():
        if spec["column"].lower() not in lower:
            missing.append(spec["column"])
    if missing:
        raise ValueError(f"{statement} 缺源列: {sorted(set(missing))}")
    selected: dict[str, Any] = {}
    for col in required_meta:
        selected[col] = raw[lower[col]]
    for spec in mapping.values():
        selected[spec["column"].lower()] = raw[lower[spec["column"].lower()]]
    if "_source_row_no" in raw.columns:
        selected["_source_row_no"] = raw["_source_row_no"]
    return pd.DataFrame(selected), [spec["column"].lower() for spec in mapping.values()]


def normalize_statement(
    statement: str,
    raw: pd.DataFrame,
    annodt_map: Mapping[tuple[str, str], date],
    *,
    trading_dates: Iterable[date | datetime | str],
    year_min: int = 1990,
    year_max: int = 2014,
    a_share_only: bool = True,
    source_file: str | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """把单个报表表的年度原始 12-31 行 + 01-01 比较行拆成字段级观测。

    保留原值不改；只为非空字段生成观测；日期全部走 FAR Annodt（未见日期→NaT/不认证）。
    """
    mapping = FIELD_MAPPING[statement]
    src_file = source_file or STATEMENT_FILES[statement]
    df, _ = _prepare_source(statement, raw)
    if "_source_row_no" not in df.columns:
        df["_source_row_no"] = np.arange(len(df), dtype="int64")
    stats: dict[str, Any] = {"raw_rows": int(len(df))}

    df["code"] = df["stkcd"].map(normalize_stock_code)
    df["typrep_norm"] = df["typrep"].astype(str).str.strip().str.upper()
    raw_accper = pd.to_datetime(df["accper"], errors="coerce").dt.normalize()
    month = raw_accper.dt.month
    day = raw_accper.dt.day
    role = np.select(
        [(month == 12) & (day == 31), (month == 1) & (day == 1)],
        ["original_period_end", "comparative_opening"],
        default="other",
    )
    df["row_kind"] = role
    df["source_accper"] = raw_accper
    df["period_end"] = raw_accper.where(role == "original_period_end")
    opening_mask = role == "comparative_opening"
    df.loc[opening_mask, "period_end"] = raw_accper[opening_mask] - pd.Timedelta(days=1)
    df["period_start"] = pd.to_datetime(
        df["period_end"].dt.year.astype("Int64").astype(str) + "-01-01", format="%Y-%m-%d", errors="coerce"
    )
    df["containing_report_date"] = pd.to_datetime(
        raw_accper.dt.year.astype("Int64").astype(str) + "-12-31", format="%Y-%m-%d", errors="coerce"
    )

    in_annual_role = df["row_kind"].isin(["original_period_end", "comparative_opening"])
    is_typrep_a = df["typrep_norm"].eq("A")
    is_a = df["code"].map(is_a_share_code).astype(bool) if a_share_only else pd.Series(True, index=df.index)
    in_years = df["period_end"].dt.year.between(year_min, year_max)

    stats.update({
        "typrep_not_a": int((~is_typrep_a).sum()),
        "non_a_share": int((~is_a).sum()),
        "non_annual_dates": int((~in_annual_role).sum()),
        "out_of_year_range": int((in_annual_role & ~in_years).sum()),
    })
    keep = in_annual_role & is_typrep_a & is_a & in_years
    work = df.loc[keep].copy()
    stats["kept_raw_rows"] = int(len(work))
    stats["original_rows"] = int((work["row_kind"] == "original_period_end").sum())
    stats["comparative_rows"] = int((work["row_kind"] == "comparative_opening").sum())
    stats["unique_stocks"] = int(work["code"].nunique())

    # 更正事件日期（可能多条，逗号分隔）；IfCorrect=1 或 DeclareDate 有日期都算标识
    parsed_dates: list[list[str]] = []
    for value in work["declaredate"]:
        parsed_dates.append(_parse_correction_dates(value))
    work["_correction_dates_list"] = parsed_dates
    work["correction_dates"] = [",".join(x) for x in parsed_dates]
    work["correction_date_count"] = [len(x) for x in parsed_dates]
    work["correction_date"] = [
        pd.Timestamp(x[0]) if x else pd.NaT for x in parsed_dates
    ]
    ifc_raw = pd.to_numeric(work["ifcorrect"], errors="coerce").fillna(0).astype(int) == 1
    work["if_correct"] = (ifc_raw | (work["correction_date_count"] > 0)).astype(bool)

    # 可见时间：原始 12-31 用本期报告 Annodt；01-01 比较行用所在年度（下一期）报告 Annodt
    ann_pairs = zip(work["code"], work["containing_report_date"].dt.strftime("%Y-%m-%d"), strict=True)
    ann_values = [annodt_map.get((code, day_text)) for code, day_text in ann_pairs]
    work["announcement_date"] = pd.Series(ann_values, index=work.index, dtype="datetime64[ns]")
    work["announcement_source"] = "far_finidx_annodt"
    work["available_at"] = pd.Series(pd.NaT, index=work.index, dtype="datetime64[ns]")
    valid_ann = work["announcement_date"].notna()
    if valid_ann.any():
        work.loc[valid_ann, "available_at"] = compute_available_at(
            work.loc[valid_ann, "announcement_date"], trading_dates
        ).to_numpy()
    work["available_precision"] = AVAILABLE_PRECISION
    work["timing_status"] = np.where(valid_ann, "ok", "annodt_missing")
    work["timing_certified"] = valid_ann
    work["certification_status"] = np.where(
        ~valid_ann, "annodt_missing_uncertified",
        np.where(work["row_kind"] == "original_period_end",
                 "as_reported_period_end_far_annodt",
                 "next_year_comparative_far_annodt"),
    )
    work["pit_certified"] = STAGING_PIT_CERTIFIED
    work["source"] = SOURCE
    work["source_file"] = src_file

    # 字段拆分：逐个映射列生成长表（只保留非空数值；不改值）
    parts: list[pd.DataFrame] = []
    field_nonnull: dict[str, int] = {}
    for field_name, spec in mapping.items():
        column = spec["column"].lower()
        values = pd.to_numeric(work[column], errors="coerce")
        finite = values.notna() & np.isfinite(values.to_numpy(dtype="float64", na_value=np.nan))
        field_nonnull[field_name] = int(finite.sum())
        if not finite.any():
            continue
        part = pd.DataFrame({
            "stock_code": work.loc[finite, "code"].to_numpy(),
            "source_symbol": work.loc[finite, "code"].to_numpy(),
            "statement": statement,
            "field_name": field_name,
            "period_start": work.loc[finite, "period_start"].to_numpy(),
            "period_end": work.loc[finite, "period_end"].to_numpy(),
            "source_accper": work.loc[finite, "source_accper"].to_numpy(),
            "row_kind": work.loc[finite, "row_kind"].to_numpy(),
            "containing_report_date": work.loc[finite, "containing_report_date"].to_numpy(),
            "value": values.loc[finite].astype("float64").to_numpy(),
            "unit": DEFAULT_UNIT,
            "typrep": "A",
            "source_file": src_file,
            "source_column": spec["column"],
            "source_column_index": spec["column_index"],
            "source_column_label": spec["label"],
            "source_row_no": work.loc[finite, "_source_row_no"].astype("int64").to_numpy(),
            "announcement_date": work.loc[finite, "announcement_date"].to_numpy(),
            "announcement_source": work.loc[finite, "announcement_source"].to_numpy(),
            "available_at": work.loc[finite, "available_at"].to_numpy(),
            "available_precision": AVAILABLE_PRECISION,
            "if_correct": work.loc[finite, "if_correct"].astype(bool).to_numpy(),
            "correction_date": work.loc[finite, "correction_date"].to_numpy(),
            "correction_dates": work.loc[finite, "correction_dates"].to_numpy(),
            "correction_date_count": work.loc[finite, "correction_date_count"].astype("int64").to_numpy(),
            "timing_status": work.loc[finite, "timing_status"].to_numpy(),
            "timing_certified": work.loc[finite, "timing_certified"].astype(bool).to_numpy(),
            "certification_status": work.loc[finite, "certification_status"].to_numpy(),
            "pit_certified": STAGING_PIT_CERTIFIED,
            "source": SOURCE,
        })
        parts.append(part)

    if parts:
        obs = pd.concat(parts, ignore_index=True)
    else:
        obs = pd.DataFrame(columns=["stock_code", "statement", "field_name", "period_end", "value"])
    obs["version_group_key"] = make_version_group_key(obs)
    obs["observation_key"] = make_observation_key(obs)
    obs = obs.sort_values(
        ["stock_code", "statement", "field_name", "period_end", "row_kind", "source_row_no"],
        kind="mergesort",
    ).reset_index(drop=True)

    stats["field_nonnull"] = field_nonnull
    stats["observations"] = int(len(obs))
    stats["corrections_flag_rows"] = int(work["if_correct"].sum())
    stats["corrections_flag_close_rows"] = int(
        ((work["row_kind"] == "original_period_end") & work["if_correct"]).sum()
    )
    stats["multiple_correction_date_rows"] = int((work["correction_date_count"] > 1).sum())
    stats["year_row_counts"] = {
        str(int(y)): int(n) for y, n in work.groupby(work["period_end"].dt.year).size().items()
    }
    stats["year_stock_counts"] = {
        str(int(y)): int(n) for y, n in work.groupby(work["period_end"].dt.year)["code"].nunique().items()
    }
    return obs, stats


def _prepare_main_frame(frame: pd.DataFrame, value_col: str) -> pd.DataFrame:
    out = frame.copy()
    out["stock_code"] = out["stock_code"].map(normalize_stock_code)
    out["period_end"] = pd.to_datetime(out["report_date"]).dt.strftime("%Y-%m-%d")
    out[value_col] = pd.to_numeric(out[value_col], errors="coerce")
    return out[["stock_code", "period_end", value_col]].drop_duplicates(
        subset=["stock_code", "period_end"], keep="first"
    )


def _prepare_metadata(metadata: pd.DataFrame | None) -> pd.DataFrame:
    if metadata is None or len(metadata.columns) == 0:
        return pd.DataFrame(columns=["stock_code", "period_end", "main_declare_date"])
    out = metadata.copy()
    out["stock_code"] = out["stock_code"].map(normalize_stock_code)
    out["period_end"] = pd.to_datetime(out["report_date"]).dt.strftime("%Y-%m-%d")
    out["main_declare_date"] = pd.to_datetime(out.get("declare_date"), errors="coerce").dt.normalize()
    return out[["stock_code", "period_end", "main_declare_date"]].drop_duplicates(
        subset=["stock_code", "period_end"], keep="first"
    )


def build_main_comparison(
    obs: pd.DataFrame,
    main_tables: Mapping[str, pd.DataFrame] | None,
    main_metadata: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """按 (stock, statement, field, period_end) 比较字段级观测与主库值。"""
    main_tables = dict(main_tables or {})
    md = _prepare_metadata(main_metadata)
    base = obs.groupby("version_group_key", as_index=False).agg(
        stock_code=("stock_code", "first"), statement=("statement", "first"),
        field_name=("field_name", "first"), period_end=("period_end", "first"),
    )
    orig = obs.loc[obs["row_kind"] == "original_period_end"].groupby("version_group_key", as_index=False).agg(
        original_value=("value", "first"), original_announcement_date=("announcement_date", "first"),
    )
    comp = obs.loc[obs["row_kind"] == "comparative_opening"].groupby("version_group_key", as_index=False).agg(
        comparative_open_value=("value", "first"),
        comparative_announcement_date=("announcement_date", "first"),
        comparative_if_correct=("if_correct", "first"),
        comparative_correction_date=("correction_date", "first"),
    )
    group = base.merge(orig, on="version_group_key", how="left").merge(
        comp, on="version_group_key", how="left"
    )
    group["period_end"] = pd.to_datetime(group["period_end"]).dt.strftime("%Y-%m-%d")

    out_parts: list[pd.DataFrame] = []
    for statement, fields in MAIN_COMPARISON.items():
        for field_name, (table_name, main_column) in fields.items():
            sub = group.loc[
                (group["statement"] == statement) & (group["field_name"] == field_name)
            ].copy()
            if sub.empty:
                continue
            mt = main_tables.get(table_name)
            sub["main_value"] = np.nan
            sub["main_declare_date"] = pd.NaT
            if mt is not None and len(mt.columns) and main_column in mt.columns:
                prepared = _prepare_main_frame(mt, main_column).rename(columns={main_column: "main_value"})
                sub = sub.drop(columns=["main_value"], errors="ignore")
                sub = sub.merge(prepared, on=["stock_code", "period_end"], how="left")
                sub["main_value"] = pd.to_numeric(sub["main_value"], errors="coerce")
            else:
                sub["main_value"] = np.nan
            if len(md):
                sub = sub.drop(columns=["main_declare_date"], errors="ignore")
                sub = sub.merge(md, on=["stock_code", "period_end"], how="left")
            else:
                sub["main_declare_date"] = pd.NaT

            o = sub["original_value"]
            c = sub["comparative_open_value"]
            m = sub["main_value"]
            has_o = o.notna()
            has_c = c.notna()
            has_m = m.notna()
            eq_o = has_m & has_o & ((m - o).abs() <= VALUE_TOLERANCE)
            eq_c = has_m & has_c & ((m - c).abs() <= VALUE_TOLERANCE)
            conditions = [
                ~has_m,
                has_o & has_c & eq_o & eq_c,
                has_o & has_c & eq_o & ~eq_c,
                has_o & has_c & ~eq_o & eq_c,
                has_o & ~has_c & eq_o,
                ~has_o & has_c & eq_c,
                (has_o | has_c) & has_m,
            ]
            choices = [
                "main_missing", "both_equal", "close_only", "open_only_restated",
                "close_only", "open_only_restated", "neither",
            ]
            sub["main_compare_status"] = np.select(conditions, choices, default="not_comparable")
            sub["main_lookahead_flag"] = (
                (sub["main_compare_status"] == "open_only_restated")
                & sub["main_declare_date"].notna()
                & sub["comparative_announcement_date"].notna()
                & (sub["main_declare_date"] < sub["comparative_announcement_date"])
            )
            sub["quarantine_flag"] = sub["main_compare_status"] == "neither"
            sub["main_declare_before_original_announce"] = (
                sub["main_declare_date"].notna()
                & sub["original_announcement_date"].notna()
                & (sub["main_declare_date"] < sub["original_announcement_date"])
            )
            out_parts.append(sub)

    if not out_parts:
        return pd.DataFrame(columns=list(COMPARISON_COLUMNS))
    comparison = pd.concat(out_parts, ignore_index=True)
    comparison["period_end"] = pd.to_datetime(comparison["period_end"]).dt.strftime("%Y-%m-%d")
    return comparison[list(COMPARISON_COLUMNS)].sort_values(
        ["stock_code", "statement", "field_name", "period_end"], kind="mergesort"
    ).reset_index(drop=True)


def attach_comparison_flags(frame: pd.DataFrame, comparison: pd.DataFrame) -> pd.DataFrame:
    """把字段级主库分类/flags 按 version_group_key 挂到观测或版本行。"""
    cols = [
        "main_value", "main_declare_date", "main_compare_status", "main_lookahead_flag",
        "quarantine_flag", "main_declare_before_original_announce",
    ]
    if comparison is None or len(comparison.columns) == 0:
        out = frame.copy()
        for c in cols:
            if c not in out.columns:
                out[c] = np.nan if c in ("main_value", "main_declare_date") else False
        return out
    out = frame.merge(
        comparison[["version_group_key"] + cols], on="version_group_key", how="left", suffixes=("", "_cmp")
    )
    for c in ("main_lookahead_flag", "quarantine_flag", "main_declare_before_original_announce"):
        out[c] = out[c].astype("boolean").fillna(False).astype(bool)
    out["main_compare_status"] = out["main_compare_status"].fillna("main_missing")
    return out


def build_versions(
    obs: pd.DataFrame,
    *,
    trading_dates: Iterable[date | datetime | str],
    cninfo_layers: Iterable[Mapping[str, Any]] | None = None,
) -> pd.DataFrame:
    """生成 original → restatement → correction/cninfo 的字段级版本链。"""
    trading = list(trading_dates)
    cninfo_layers = list(CNINFO_VERIFIED_LAYERS if cninfo_layers is None else cninfo_layers)

    base_cols = [
        "version_group_key", "stock_code", "statement", "field_name", "period_end", "value",
        "announcement_date", "available_at", "source", "source_file", "source_column",
        "source_column_index", "source_row_no", "timing_certified",
    ]
    orig = obs.loc[obs["row_kind"] == "original_period_end", base_cols].copy()
    orig["version_kind"] = "original"
    orig["value_known"] = True
    orig["announcement_id"] = ""
    orig["evidence_ref"] = orig["source_file"].astype(str) + ":" + orig["source_row_no"].astype(str)
    orig["correction_date"] = pd.NaT
    orig["notes"] = "当年年报原始 12-31 值；可见时间=FAR Annodt 当年/次年下一交易日"
    orig["certification_status"] = np.where(
        orig["timing_certified"].astype(bool), "as_reported_period_end_far_annodt",
        "annodt_missing_uncertified",
    )
    orig["pit_certified"] = STAGING_PIT_CERTIFIED

    comp = obs.loc[obs["row_kind"] == "comparative_opening", base_cols].copy()
    comp["version_kind"] = "restatement_comparative"
    comp["value_known"] = True
    comp["announcement_id"] = ""
    comp["evidence_ref"] = comp["source_file"].astype(str) + ":" + comp["source_row_no"].astype(str)
    comp["correction_date"] = pd.NaT
    comp["notes"] = "次年 01-01 期初/比较数，第一层重述；可见时间=所在年度(下一期)年报 Annodt 下一交易日"
    comp["certification_status"] = np.where(
        comp["timing_certified"].astype(bool), "next_year_comparative_far_annodt",
        "annodt_missing_uncertified",
    )
    comp["pit_certified"] = STAGING_PIT_CERTIFIED

    # 更正事件：IfCorrect/DeclareDate 生成未知值事件，不把 DeclareDate 当原始值可见时间
    corr_src = obs.loc[obs["if_correct"].astype(bool) & obs["correction_dates"].astype(str).str.len().gt(0)].copy()
    corr_rows: list[dict[str, Any]] = []
    seen_events: set[tuple[str, str]] = set()
    if len(corr_src):
        for _, row in corr_src.iterrows():
            for date_text in str(row["correction_dates"]).split(","):
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
                    continue
                event_key = (str(row["version_group_key"]), date_text)
                if event_key in seen_events:
                    continue
                seen_events.add(event_key)
                corr_rows.append({
                    "version_group_key": row["version_group_key"],
                    "stock_code": row["stock_code"], "statement": row["statement"],
                    "field_name": row["field_name"], "period_end": row["period_end"],
                    "value": np.nan, "value_known": False, "announcement_id": "",
                    "announcement_date": pd.Timestamp(date_text),
                    "source": "FS_IfCorrect+DeclareDate", "source_file": row["source_file"],
                    "source_column": row["source_column"],
                    "source_column_index": row["source_column_index"],
                    "source_row_no": row["source_row_no"],
                    "evidence_ref": f"{row['source_file']}:{row['source_row_no']}:{row['source_column']}",
                    "correction_date": pd.Timestamp(date_text),
                    "notes": "IfCorrect=1 的差错更正公告日；更正后数值未知、不认证",
                    "certification_status": "correction_event_value_unknown",
                    "pit_certified": STAGING_PIT_CERTIFIED, "timing_certified": False,
                })
    if corr_rows:
        corr = pd.DataFrame(corr_rows)
        corr["available_at"] = compute_available_at(corr["announcement_date"], trading).to_numpy()
        corr["version_kind"] = "correction_value_unknown"
    else:
        corr = pd.DataFrame(columns=list(orig.columns))

    if cninfo_layers:
        cn = pd.DataFrame(cninfo_layers)
        cn["version_group_key"] = make_version_group_key(cn)
        cn["version_kind"] = "restatement_cninfo"
        cn["value_known"] = True
        cn["source"] = "cninfo_annual_summary_html"
        cn["source_file"] = cn["evidence_ref"]
        cn["source_column"] = ""
        cn["source_column_index"] = 0
        cn["source_row_no"] = 0
        cn["correction_date"] = pd.NaT
        cn["notes"] = cn["cninfo_label"] if "cninfo_label" in cn.columns else "CNINFO 已核验重述层"
        cn["certification_status"] = "cninfo_annual_summary_verified"
        cn["pit_certified"] = STAGING_PIT_CERTIFIED
        cn["timing_certified"] = True
        cn["announcement_date"] = pd.to_datetime(cn["announcement_date"]).dt.normalize()
        cn["available_at"] = compute_available_at(cn["announcement_date"], trading).to_numpy()
        cn = cn.rename(columns={"announcement_id": "announcement_id"})
    else:
        cn = pd.DataFrame(columns=list(orig.columns))

    versions = pd.concat([orig, comp, cn, corr], ignore_index=True, sort=False)
    versions["value"] = pd.to_numeric(versions["value"], errors="coerce")
    versions["value_known"] = versions["value_known"].astype(bool)
    versions["period_end"] = pd.to_datetime(versions["period_end"]).dt.normalize()
    versions["available_at"] = pd.to_datetime(versions["available_at"])
    versions["announcement_date"] = pd.to_datetime(versions["announcement_date"])
    versions["pit_certified"] = versions["pit_certified"].fillna(STAGING_PIT_CERTIFIED).astype(bool)
    versions["timing_certified"] = versions["timing_certified"].fillna(False).astype(bool)
    versions["announcement_id"] = versions["announcement_id"].fillna("").astype(str)

    # CNINFO 核对注记：原始/比较行若与 2001 摘要的调整前/调整后一致，仅标注，不重复造层
    versions["cninfo_verification"] = ""
    versions["cninfo_evidence_ref"] = ""
    for row in CNINFO_2001_SUMMARY_ROWS:
        match_key = (
            versions["stock_code"].eq(row["stock_code"])
            & versions["statement"].eq(row["statement"])
            & versions["field_name"].eq(row["field_name"])
            & versions["period_end"].eq(pd.Timestamp(row["period_end"]))
        )
        pre = match_key & versions["version_kind"].eq("original") & versions["value"].notna() & (
            (versions["value"] - row["pre_value"]).abs() <= VALUE_TOLERANCE
        )
        if row["period_end"] == "2000-12-31":
            adj = match_key & versions["version_kind"].eq("restatement_comparative") & versions["value"].notna() & (
                (versions["value"] - row["adjusted_value"]).abs() <= VALUE_TOLERANCE
            )
            if adj.any():
                versions.loc[adj, "cninfo_verification"] = "matches_cninfo_2001_summary_adjusted"
                versions.loc[adj, "cninfo_evidence_ref"] = CNINFO_EVIDENCE_REF
                versions.loc[adj, "announcement_id"] = CNINFO_ANN_ID
        if pre.any():
            versions.loc[pre, "cninfo_verification"] = "matches_cninfo_2001_summary_pre_adjust"
            versions.loc[pre, "cninfo_evidence_ref"] = CNINFO_EVIDENCE_REF
    is_cninfo_layer = versions["version_kind"].eq("restatement_cninfo")
    if is_cninfo_layer.any():
        versions.loc[is_cninfo_layer, "cninfo_verification"] = "cninfo_2001_summary_adjusted_layer"
        versions.loc[is_cninfo_layer, "cninfo_evidence_ref"] = CNINFO_EVIDENCE_REF

    kind_order = {
        "original": 0, "restatement_comparative": 1, "restatement_cninfo": 2,
        "correction_value_unknown": 3,
    }
    versions["_kind_order"] = versions["version_kind"].map(kind_order).fillna(9).astype(int)
    versions["_avail_sort"] = versions["available_at"].fillna(pd.Timestamp("2100-01-01"))
    versions = versions.sort_values(
        ["version_group_key", "_avail_sort", "_kind_order", "version_kind", "source_row_no"],
        kind="mergesort",
    ).reset_index(drop=True)
    versions["version_key"] = make_version_key(versions)
    grouped = versions.groupby("version_group_key", sort=False)
    versions["version_order"] = grouped.cumcount().astype("int64") + 1
    versions["version_count"] = grouped["version_group_key"].transform("size").astype("int64")
    versions["previous_version_key"] = versions["version_key"].shift(1).where(versions["version_order"] > 1)
    prev_value = versions["value"].shift(1)
    is_later = versions["version_order"] > 1
    both_known = is_later & versions["value_known"] & prev_value.notna()
    versions["value_changed_from_previous"] = (
        both_known & ((versions["value"] - prev_value).abs() > VALUE_TOLERANCE)
    ).fillna(False).astype(bool)
    versions["is_latest_version"] = versions["version_order"] == versions["version_count"]
    latest_known = versions.loc[versions["value_known"]].groupby("version_group_key")["version_order"].transform("max")
    versions["is_latest_known_version"] = versions["value_known"] & (
        versions["version_order"] == latest_known.reindex(versions.index).fillna(0)
    )

    keep_cols = list(VERSION_COLUMNS) + ["previous_version_key", "cninfo_label"]
    for c in keep_cols:
        if c not in versions.columns:
            versions[c] = np.nan
    versions = versions[keep_cols].reset_index(drop=True)
    return versions


def build_long_history(
    raw_by_statement: Mapping[str, pd.DataFrame],
    far: pd.DataFrame,
    *,
    trading_dates: Iterable[date | datetime | str],
    main_tables: Mapping[str, pd.DataFrame] | None = None,
    main_metadata: pd.DataFrame | None = None,
    cninfo_layers: Iterable[Mapping[str, Any]] | None = None,
    year_min: int = 1990,
    year_max: int = 2014,
    a_share_only: bool = True,
) -> dict[str, Any]:
    """主入口：三张 FS 表 + FAR Annodt → 字段观测、版本链、主库对照与统计。"""
    annodt_map = build_annodt_map(far)
    obs_parts: list[pd.DataFrame] = []
    stats: dict[str, Any] = {}
    for statement in FIELD_MAPPING:
        raw = raw_by_statement.get(statement)
        if raw is None:
            stats[statement] = {"skipped": True, "reason": "source table not provided"}
            continue
        obs_part, st_stats = normalize_statement(
            statement, raw, annodt_map, trading_dates=trading_dates,
            year_min=year_min, year_max=year_max, a_share_only=a_share_only,
        )
        if len(obs_part):
            obs_parts.append(obs_part)
        stats[statement] = st_stats

    if obs_parts:
        obs = pd.concat(obs_parts, ignore_index=True, sort=False)
    else:
        obs = pd.DataFrame(columns=list(OBSERVATION_COLUMNS))
    obs = obs.drop_duplicates(subset=["observation_key"], keep="first").reset_index(drop=True)

    comparison = build_main_comparison(obs, main_tables, main_metadata)
    obs = attach_comparison_flags(obs, comparison)
    versions = build_versions(obs, trading_dates=trading_dates, cninfo_layers=cninfo_layers)
    versions = attach_comparison_flags(versions, comparison)

    for c in OBSERVATION_COLUMNS:
        if c not in obs.columns:
            obs[c] = np.nan
    obs = obs[list(OBSERVATION_COLUMNS)].copy()
    versions = versions[list(VERSION_COLUMNS) + ["previous_version_key", "cninfo_label"]].copy()
    return {
        "observations": obs, "versions": versions, "comparison": comparison,
        "stats": stats, "annodt_map": annodt_map,
    }


def _stock_year_flags(comparison: pd.DataFrame) -> dict[str, Any]:
    if comparison is None or len(comparison) == 0:
        return {
            "lookahead_stock_years": [], "quarantine_stock_years": [],
            "lookahead_stock_year_count_by_statement": {},
            "quarantine_stock_year_count_by_statement": {},
            "main_missing_stock_year_count": 0,
            "main_missing_stock_year_count_by_statement": {},
        }
    g = comparison.groupby(["stock_code", "period_end"], as_index=False).agg(
        lookahead=("main_lookahead_flag", "any"), quarantine=("quarantine_flag", "any"),
        main_missing=("main_compare_status", lambda s: bool((s == "main_missing").any())),
    )
    la = g.loc[g["lookahead"], ["stock_code", "period_end"]].sort_values(["period_end", "stock_code"])
    q = g.loc[g["quarantine"], ["stock_code", "period_end"]].sort_values(["period_end", "stock_code"])
    by_stmt: dict[str, Any] = {
        "lookahead_stock_year_count_by_statement": {},
        "quarantine_stock_year_count_by_statement": {},
        "main_missing_stock_year_count_by_statement": {},
    }
    for st in ("balance_sheet", "income_statement", "cash_flow"):
        sub = comparison.loc[comparison["statement"] == st]
        if sub.empty:
            by_stmt["lookahead_stock_year_count_by_statement"][st] = 0
            by_stmt["quarantine_stock_year_count_by_statement"][st] = 0
            by_stmt["main_missing_stock_year_count_by_statement"][st] = 0
            continue
        gs = sub.groupby(["stock_code", "period_end"], as_index=False).agg(
            lookahead=("main_lookahead_flag", "any"), quarantine=("quarantine_flag", "any"),
            main_missing=("main_compare_status", lambda s: bool((s == "main_missing").any())),
        )
        by_stmt["lookahead_stock_year_count_by_statement"][st] = int(gs["lookahead"].sum())
        by_stmt["quarantine_stock_year_count_by_statement"][st] = int(gs["quarantine"].sum())
        by_stmt["main_missing_stock_year_count_by_statement"][st] = int(gs["main_missing"].sum())
    return {
        "lookahead_stock_year_count": int(len(la)),
        "quarantine_stock_year_count": int(len(q)),
        "lookahead_stock_years": [f"{r.stock_code}:{r.period_end}" for r in la.itertuples()],
        "quarantine_stock_years": [f"{r.stock_code}:{r.period_end}" for r in q.itertuples()],
        "main_missing_stock_year_count": int(g["main_missing"].sum()),
        **by_stmt,
    }


def summarize_long_history(result: Mapping[str, Any]) -> dict[str, Any]:
    """构建 summary 核心部分（可 JSON 序列化）；script 再附加文件哈希等。"""
    obs = result["observations"]
    versions = result["versions"]
    comparison = result["comparison"]
    stats = result["stats"]

    years = sorted({int(y) for y in obs["period_end"].dt.year.dropna().unique()}) if len(obs) else []
    coverage_by_year: dict[str, Any] = {}
    for y in years:
        sub = obs.loc[obs["period_end"].dt.year == y]
        fields_sub = sub.groupby(["statement", "field_name"]).agg(
            rows=("value", "size"), stocks=("stock_code", "nunique")
        )
        coverage_by_year[str(y)] = {
            "stocks": int(sub["stock_code"].nunique()),
            "original_rows": int((sub["row_kind"] == "original_period_end").sum()),
            "observations": int(len(sub)),
            "fields": {
                f"{st}.{f}": {"rows": int(r.rows), "stocks": int(r.stocks)}
                for (st, f), r in fields_sub.iterrows()
            },
        }

    status_counts = comparison.groupby("main_compare_status").size().to_dict() if len(comparison) else {}
    lookahead_field_counts: dict[str, int] = {}
    quarantine_field_counts: dict[str, int] = {}
    main_missing_original_field_counts: dict[str, int] = {}
    main_missing_comparative_only_field_counts: dict[str, int] = {}
    main_missing_original_sy = 0
    main_missing_comparative_only_sy = 0
    if len(comparison):
        dcl_missing = comparison["main_declare_date"].isna()
        open_only = comparison["main_compare_status"].eq("open_only_restated")
        neither = comparison["main_compare_status"].eq("neither")
        mm_mask = comparison["main_compare_status"].eq("main_missing")
        has_orig = comparison["original_value"].notna()
        for (st, field), n in comparison.loc[
            comparison["main_lookahead_flag"].astype(bool)
        ].groupby(["statement", "field_name"]).size().items():
            lookahead_field_counts[f"{st}.{field}"] = int(n)
        for (st, field), n in comparison.loc[neither].groupby(
            ["statement", "field_name"]
        ).size().items():
            quarantine_field_counts[f"{st}.{field}"] = int(n)
        for (st, field), n in comparison.loc[mm_mask & has_orig].groupby(
            ["statement", "field_name"]
        ).size().items():
            main_missing_original_field_counts[f"{st}.{field}"] = int(n)
        for (st, field), n in comparison.loc[mm_mask & ~has_orig].groupby(
            ["statement", "field_name"]
        ).size().items():
            main_missing_comparative_only_field_counts[f"{st}.{field}"] = int(n)
        main_missing_original_sy = int(
            len(comparison.loc[mm_mask & has_orig, ["stock_code", "period_end"]].drop_duplicates())
        )
        main_missing_comparative_only_sy = int(
            len(comparison.loc[mm_mask & ~has_orig, ["stock_code", "period_end"]].drop_duplicates())
        )
        dcl_missing_sy = comparison.loc[dcl_missing, ["stock_code", "period_end"]].drop_duplicates()
        open_only_missing_sy = comparison.loc[
            open_only & dcl_missing, ["stock_code", "period_end"]
        ].drop_duplicates()
        extra_main = {
            "main_declare_missing_groups": int(dcl_missing.sum()),
            "main_declare_missing_stock_year_count": int(len(dcl_missing_sy)),
            "open_only_restated_with_main_declare_groups": int((open_only & ~dcl_missing).sum()),
            "open_only_restated_without_main_declare_groups": int((open_only & dcl_missing).sum()),
            "open_only_restated_without_main_declare_stock_year_count": int(len(open_only_missing_sy)),
            "neither_with_main_declare_groups": int((neither & ~dcl_missing).sum()),
            "neither_without_main_declare_groups": int((neither & dcl_missing).sum()),
        }
    else:
        extra_main = {
            "main_declare_missing_groups": 0,
            "main_declare_missing_stock_year_count": 0,
            "open_only_restated_with_main_declare_groups": 0,
            "open_only_restated_without_main_declare_groups": 0,
            "open_only_restated_without_main_declare_stock_year_count": 0,
            "neither_with_main_declare_groups": 0,
            "neither_without_main_declare_groups": 0,
        }
    field_status_counts: dict[str, dict[str, int]] = {}
    if len(comparison):
        grouped = comparison.groupby(["statement", "field_name", "main_compare_status"]).size()
        for (st, f, status), n in grouped.items():
            field_status_counts.setdefault(f"{st}.{f}", {})[status] = int(n)
    v_counts = versions.groupby("version_kind").size().to_dict() if len(versions) else {}
    multi_groups = versions.groupby("version_group_key")["version_count"].first() if len(versions) else pd.Series(dtype=int)
    changed = int(versions["value_changed_from_previous"].sum()) if len(versions) else 0
    stock_year = _stock_year_flags(comparison)
    corr_obs = obs.loc[obs["if_correct"].astype(bool)]
    corr_close = corr_obs.loc[corr_obs["row_kind"] == "original_period_end"]

    summary: dict[str, Any] = {
        "source": SOURCE,
        "generated_from": "local CSMAR C17 DTA (FS_Combas/FS_Comins/FS_Comscfd/FAR_Finidx)",
        "scope": {"year_min": 1990, "year_max": 2014, "a_share_only": True,
                  "typrep": "A (合并报表)", "annual_dates": "12-31 原始行 + 01-01 比较行"},
        "observations": {
            "rows": int(len(obs)), "stocks": int(obs["stock_code"].nunique()),
            "period_min": str(obs["period_end"].min().date()) if len(obs) else None,
            "period_max": str(obs["period_end"].max().date()) if len(obs) else None,
            "original_rows": int((obs["row_kind"] == "original_period_end").sum()),
            "comparative_rows": int((obs["row_kind"] == "comparative_opening").sum()),
            "if_correct_rows": int(corr_obs.shape[0]),
            "if_correct_close_rows": int(corr_close.shape[0]),
            "timing_certified_rows": int(obs["timing_certified"].astype(bool).sum()),
            "timing_uncertified_rows": int((~obs["timing_certified"].astype(bool)).sum()),
            "timing_uncertified_stocks": int(obs.loc[~obs["timing_certified"].astype(bool), "stock_code"].nunique()),
            "pit_certified_rows": int(obs["pit_certified"].astype(bool).sum()),
        },
        "statement_stats": stats,
        "coverage_by_year": coverage_by_year,
        "versions": {
            "rows": int(len(versions)),
            "by_kind": {k: int(v) for k, v in v_counts.items()},
            "groups": int(versions["version_group_key"].nunique()),
            "multi_version_groups": int((multi_groups > 1).sum()),
            "single_version_groups": int((multi_groups == 1).sum()),
            "changed_from_previous_rows": changed,
            "latest_version_rows": int(versions["is_latest_version"].sum()),
            "correction_events": int((versions["version_kind"] == "correction_value_unknown").sum()),
            "cninfo_verified_layers": int((versions["version_kind"] == "restatement_cninfo").sum()),
            "cninfo_annotated_rows": int(versions["cninfo_verification"].fillna("").astype(str).str.len().gt(0).sum()),
        },
        "main_comparison": {
            "groups": int(len(comparison)),
            "status_counts": {str(k): int(v) for k, v in status_counts.items()},
            "field_status_counts": field_status_counts,
            "lookahead_field_counts": lookahead_field_counts,
            "quarantine_field_counts": quarantine_field_counts,
            "main_missing_original_field_counts": main_missing_original_field_counts,
            "main_missing_comparative_only_field_counts": main_missing_comparative_only_field_counts,
            "main_missing_original_stock_year_count": main_missing_original_sy,
            "main_missing_comparative_only_stock_year_count": main_missing_comparative_only_sy,
            "lookahead_groups": int(comparison["main_lookahead_flag"].astype(bool).sum()) if len(comparison) else 0,
            "quarantine_groups": int(comparison["quarantine_flag"].astype(bool).sum()) if len(comparison) else 0,
            "main_declare_before_original_groups": int(comparison["main_declare_before_original_announce"].astype(bool).sum()) if len(comparison) else 0,
            **extra_main,
            **stock_year,
        },
        "date_policy": {
            "original_period_end": "FAR Annodt(report_date=YYYY-12-31) → 下一交易日 00:00",
            "comparative_opening": "FAR Annodt(report_date=(YYYY+1)-12-31) → 下一交易日 00:00（01-01 行所在报告年度）",
            "correction": "IfCorrect=1 / DeclareDate 仅生成 correction_value_unknown 事件；不改变原始值 available_at",
            "main_old_declare_date": "不用于本 staging；主库 declare_date 仅用于前视对照",
            "available_precision": AVAILABLE_PRECISION,
            "pit_certified": STAGING_PIT_CERTIFIED,
        },
        "known_samples": check_known_samples(result),
        "field_mapping": mapping_table(),
        "limitations": [
            "1990–1993 覆盖仅为当时上市池（1990 年 10 只 A 股、1991 年 14 只、1992 年 55 只、1993 年 181 只）",
            "FS_Comins 原始 12-31 行 1990/1991 比 FS_Combas 少 1 只；营业收入字段在银行等可为空",
            "FS_Comscfd 仅 1998 年起有 12-31 行；经营现金流字段 1990–1997 无值",
            "本地 01-01 行只保留下一期年报第一层重述；更晚层（如 2001 年报再调整 1999）不保留，仅 CNINFO 已核验的 000001 1999 三字段补层",
            "IfCorrect=1 的更正数值未知；DeclareDate 仅作为事件日期，不能当原始值可见时间",
            "pit_certified 全为 False：FAR Annodt 与主库 declare_date 交叉一致 12,337/12,433，但仍非公告级原始证据",
            "主库 neither 并非必然主库错（如 000507 1994 无对应 CSMAR 重述行，可能来自其他 vintage）；必须 quarantine 待公告核对",
            "主库对照已纳入所有年度 12-31 行（report_type NULL/'annual'/'年报' 等，排除季度/半年）；main_declare_date 仅取 report_metadata.declare_date（1990–2014 共 34,222 个 12-31 只·年），部分主库年度行无 report_metadata → lookahead 无法确认，见 open_only_restated_without_main_declare_* 计数",
        ],
    }
    return summary


def check_known_samples(result: Mapping[str, Any]) -> dict[str, Any]:
    """核对 000001 1999/2000 三层、000507 1994 quarantine 等硬样本。"""
    obs = result["observations"]
    versions = result["versions"]
    comparison = result["comparison"]

    def _group(stock: str, statement: str, field: str, period_end: str):
        key = make_version_group_key(pd.DataFrame([{
            "stock_code": stock, "statement": statement, "field_name": field,
            "period_end": period_end,
        }])) .iloc[0]
        return key

    checks: dict[str, Any] = {}
    for name, stock, statement, field, period_end in [
        ("000001_1999_total_assets", "000001", "balance_sheet", "total_assets", "1999-12-31"),
        ("000001_1999_net_profit", "000001", "income_statement", "net_profit", "1999-12-31"),
        ("000001_1999_income_tax", "000001", "income_statement", "income_tax", "1999-12-31"),
        ("000001_2000_total_assets", "000001", "balance_sheet", "total_assets", "2000-12-31"),
        ("000001_2000_net_profit", "000001", "income_statement", "net_profit", "2000-12-31"),
        ("000507_1994_total_assets", "000507", "balance_sheet", "total_assets", "1994-12-31"),
    ]:
        key = _group(stock, statement, field, period_end)
        v = versions.loc[versions["version_group_key"] == key].sort_values("version_order")
        c = comparison.loc[comparison["version_group_key"] == key]
        o = obs.loc[obs["version_group_key"] == key]
        checks[name] = {
            "version_group_key": key,
            "versions": [
                {
                    "version_order": int(r.version_order), "version_kind": r.version_kind,
                    "value": None if pd.isna(r.value) else float(r.value),
                    "value_known": bool(r.value_known),
                    "announcement_date": None if pd.isna(r.announcement_date) else str(r.announcement_date.date()),
                    "available_at": None if pd.isna(r.available_at) else str(r.available_at.date()),
                    "announcement_id": r.announcement_id or "",
                    "cninfo_verification": r.cninfo_verification if isinstance(r.cninfo_verification, str) else "",
                }
                for r in v.itertuples()
            ],
            "original_available_at": next(
                (str(r.available_at.date()) for r in o.itertuples()
                 if r.row_kind == "original_period_end" and not pd.isna(r.available_at)), None
            ),
            "comparative_available_at": next(
                (str(r.available_at.date()) for r in o.itertuples()
                 if r.row_kind == "comparative_opening" and not pd.isna(r.available_at)), None
            ),
            "main_value": None if len(c) == 0 or pd.isna(c.iloc[0]["main_value"]) else float(c.iloc[0]["main_value"]),
            "main_declare_date": None if len(c) == 0 or pd.isna(c.iloc[0]["main_declare_date"]) else str(c.iloc[0]["main_declare_date"].date()),
            "main_compare_status": None if len(c) == 0 else c.iloc[0]["main_compare_status"],
            "main_lookahead_flag": bool(c.iloc[0]["main_lookahead_flag"]) if len(c) else False,
            "quarantine_flag": bool(c.iloc[0]["quarantine_flag"]) if len(c) else False,
            "max_version_count": int(v["version_count"].max()) if len(v) else 0,
        }
    return checks
