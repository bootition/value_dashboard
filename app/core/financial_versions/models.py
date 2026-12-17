"""字段级财报版本：输入/记录模型、校验、幂等键与可见时间解析。

时间语义（与项目其它 TIMESTAMP 一致：北京时间 naive wall-clock）
------------------------------------------------------------------
* ``available_at``：市场可见时间。带时区的 datetime 先换算到北京时间（``CN_TZ``），
  再存 naive；不带时区的 datetime 视为北京时间。
* ``cutoff``：``date`` 按该日**北京时间结束**（23:59:59.999999）解释；``datetime``
  精确比较。所有「今天」类调用只走 ``app.core.financial_period``（AGENTS R5）。
* 公告只知日期 → 见 :func:`resolve_availability`：取公告日后的下一个交易日 00:00，
  并标 ``available_precision='date_only_conservative'``。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, fields
from datetime import date, datetime, time
from typing import Any

from app.core.financial_period import CN_TZ

#: 与既有三张最新值投影表一一对应（statement 即表名）。
STATEMENTS: tuple[str, ...] = ("income_statement", "balance_sheet", "cash_flow")

#: revision_kind：original=原公告，correction=更正公告，restatement=重述，
#: supplement=补充/补丁，unknown=来源未知（不推断为更正）。
REVISION_KINDS: tuple[str, ...] = (
    "original",
    "correction",
    "restatement",
    "supplement",
    "unknown",
)
#: 会写 ``financial_revision_event`` 的 kind（与单纯抓取差异/来源未知分开）。
REVISION_EVENT_KINDS: frozenset[str] = frozenset({"correction", "restatement", "supplement"})

DEFAULT_STATEMENT_SCOPE = "consolidated"
PRECISION_DATETIME = "datetime"
PRECISION_DATE_ONLY_CONSERVATIVE = "date_only_conservative"

VERSION_TABLE = "financial_statement_version"
EVENT_TABLE = "financial_revision_event"

_SYMBOL_RE = re.compile(
    r"^(?:(?:SH|SZ|BJ)\.?)?(\d{6})(?:\.(?:SH|SZ|BJ))?$", re.IGNORECASE
)
_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# 基础规范化
# ---------------------------------------------------------------------------


def _clean_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_stock_code(raw: str) -> str:
    """把源代码（如 ``002714.SZ``）规范成现有三表 PK 使用的 6 位代码 ``002714``。

    原始写法由调用方另行保存在 ``source_symbol``（``resolve_version`` 自动补）。
    """
    text = str(raw or "").strip()
    match = _SYMBOL_RE.fullmatch(text)
    if match is None:
        raise ValueError(
            "stock_code 必须是 6 位数字（可带 SH/SZ/BJ 前后缀），"
            f"收到 {raw!r}"
        )
    return match.group(1)


def _coerce_date(value: Any, *, label: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{label}: 空日期")
        try:
            return date.fromisoformat(text)
        except ValueError:
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
            except ValueError as error:
                raise ValueError(f"{label}: 非法 ISO 日期 {value!r}") from error
    raise TypeError(f"{label}: 需要 date 或 ISO 字符串，收到 {type(value).__name__}")


def _to_beijing_naive(value: Any, *, label: str) -> datetime:
    """datetime → 北京时间 naive；带时区先换算，naive 视为北京时间。"""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{label}: 空时间")
        if len(text) == 10:
            raise ValueError(
                f"{label}: 只给日期时语义不明确，请传 datetime 或改用 announcement_date"
            )
        try:
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError(f"{label}: 非法 ISO 时间 {value!r}") from error
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(CN_TZ).replace(tzinfo=None)
        return value
    if isinstance(value, date):
        raise ValueError(
            f"{label}: 只给日期时语义不明确，请传 datetime 或改用 announcement_date"
        )
    raise TypeError(f"{label}: 需要 datetime 或 ISO 时间字符串，收到 {type(value).__name__}")


def normalize_cutoff(cutoff: date | datetime | str | None) -> datetime | None:
    """统一 as-of cutoff 到北京时间 naive datetime。

    * ``None`` → ``None``（``as_of_versions`` 解释为当前视图/最新已知）；
    * ``date``（或 ``YYYY-MM-DD`` 字符串）→ 该日北京时间 23:59:59.999999
      （「截至当日收盘」口径）；
    * ``datetime`` → 精确时刻；带时区先换算到北京时间。
    """
    if cutoff is None:
        return None
    if isinstance(cutoff, datetime):
        return _to_beijing_naive(cutoff, label="cutoff")
    if isinstance(cutoff, date):
        return datetime.combine(cutoff, time.max)
    if isinstance(cutoff, str):
        text = cutoff.strip()
        if not text:
            raise ValueError("cutoff: 空字符串")
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), time.max)
        return _to_beijing_naive(text, label="cutoff")
    raise TypeError(f"cutoff: 需要 date/datetime/ISO 字符串或 None，收到 {type(cutoff).__name__}")


def canonicalize_value(value: Any) -> tuple[float | None, str]:
    """返回 (存储用 float|None, 幂等键用规范 token)。NaN/Inf/布尔值拒绝。"""
    if value is None:
        return None, "<null>"
    if isinstance(value, bool):
        raise ValueError("value: 布尔值不是财务数值")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"value: 无法转为数值 {value!r}") from error
    if not math.isfinite(number):
        raise ValueError(f"value: 拒绝 NaN/Inf ({value!r})")
    if number == 0:
        number = 0.0
    return number, repr(number)


def _coerce_period_date(value: Any, *, label: str) -> date:
    return _coerce_date(value, label=label)


def next_trading_day(
    announcement_date: date | str,
    trading_dates: Iterable[date | str],
) -> date:
    """公告日之后**严格大于**公告日的第一个交易日；日历里没有就抛 ValueError。"""
    announced = _coerce_date(announcement_date, label="announcement_date")
    days = sorted({_coerce_date(item, label="trading_dates") for item in trading_dates})
    for day in days:
        if day > announced:
            return day
    raise ValueError(
        f"交易日历里没有 {announced.isoformat()} 之后的交易日，无法保守推断可见时间；"
        "请补 trading_dates 或显式传 available_at"
    )


def resolve_availability(
    *,
    announcement_date: date | datetime | str | None,
    available_at: date | datetime | str | None,
    trading_dates: Iterable[date | str] | None,
) -> tuple[datetime, str]:
    """决定一条版本的可见时间与精度。

    * 显式 ``available_at``（带时分秒，精确可知）→ 原样按北京时间存储，精度 datetime；
    * 否则必须有 ``announcement_date`` 与 ``trading_dates`` → 下一个交易日 00:00，
      精度 ``date_only_conservative``（不假设公告日当天可见）。
    """
    if available_at is not None:
        return (
            _to_beijing_naive(available_at, label="available_at"),
            PRECISION_DATETIME,
        )
    if announcement_date is None:
        raise ValueError("每条版本必须给 available_at（精确可见时间）或 announcement_date（仅日期）")
    announced = _coerce_date(announcement_date, label="announcement_date")
    if trading_dates is None:
        raise ValueError(
            "只有公告日期时必须有 trading_dates：可见时间保守取公告日后的下一个交易日 00:00；"
            "不允许默认公告日当天可用"
        )
    next_day = next_trading_day(announced, trading_dates)
    return datetime.combine(next_day, time.min), PRECISION_DATE_ONLY_CONSERVATIVE


def build_version_key(
    *,
    stock_code: str,
    statement: str,
    report_date: date,
    statement_scope: str,
    field_name: str,
    period_start: date | None,
    period_end: date | None,
    announcement_id: str | None,
    value: float | None,
    unit: str | None,
) -> str:
    """业务内容指纹（幂等键）：只含事实身份，不含 source / 抓取时间 / 证据位置。

    同一公告 + 同字段 + 同值 + 同期间/口径/单位 → 同一个 key（重复导入不新增版本）。
    """
    canonical_value, _ = canonicalize_value(value)
    payload = {
        "stock_code": stock_code,
        "statement": statement,
        "report_date": report_date.isoformat(),
        "statement_scope": statement_scope,
        "field_name": field_name,
        "period_start": period_start.isoformat() if period_start else None,
        "period_end": period_end.isoformat() if period_end else None,
        "announcement_id": announcement_id,
        "value": canonical_value,
        "unit": unit,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "fv_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_event_key(
    *,
    stock_code: str,
    statement: str,
    report_date: date,
    statement_scope: str,
    field_name: str,
    announcement_id: str | None,
    new_version_key: str,
) -> str:
    """公告更正事件的内容指纹（幂等键）。"""
    payload = {
        "stock_code": stock_code,
        "statement": statement,
        "report_date": report_date.isoformat(),
        "statement_scope": statement_scope,
        "field_name": field_name,
        "announcement_id": announcement_id,
        "new_version_key": new_version_key,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "frv_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 输入 / 解析结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FinancialVersionInput:
    """一条待写入的字段级财报版本（源适配器 → 版本仓的最小输入）。"""

    stock_code: str
    statement: str
    report_date: date | str
    field_name: str
    value: float | str | None
    announcement_id: str | None = None
    announcement_date: date | str | None = None
    #: 精确已知的市场可见时间（带时分秒）；与只给 announcement_date 二选一。
    available_at: datetime | str | None = None
    period_start: date | str | None = None
    period_end: date | str | None = None
    statement_scope: str = DEFAULT_STATEMENT_SCOPE
    unit: str | None = None
    source: str = "unknown"
    source_symbol: str | None = None
    #: 同 available_at 时的源定义版本次序（越大越新）；默认 0。
    source_version_order: int = 0
    revision_kind: str = "original"
    revision_reason: str | None = None
    previous_version_key: str | None = None
    raw_evidence_hash: str | None = None
    raw_evidence_ref: str | None = None
    normalization_rule: str | None = None
    pit_certified: bool = False


@dataclass(frozen=True, slots=True)
class ResolvedFinancialVersion:
    """校验 + 规范化后的版本（version_key / available_at 已确定）。"""

    version_key: str
    stock_code: str
    source_symbol: str | None
    statement: str
    report_date: date
    statement_scope: str
    field_name: str
    period_start: date | None
    period_end: date | None
    value: float | None
    unit: str | None
    announcement_id: str | None
    announcement_date: date | None
    available_at: datetime
    available_precision: str
    source: str
    source_version_order: int
    revision_kind: str
    revision_reason: str | None
    previous_version_key: str | None
    raw_evidence_hash: str | None
    raw_evidence_ref: str | None
    normalization_rule: str | None
    pit_certified: bool


def resolve_version(
    version: FinancialVersionInput,
    *,
    trading_dates: Iterable[date | str] | None = None,
) -> ResolvedFinancialVersion:
    """校验一条输入并解析幂等键 / 可见时间（不写库）。"""
    if not isinstance(version, FinancialVersionInput):
        raise TypeError(f"expected FinancialVersionInput, got {type(version).__name__}")

    raw_code = str(version.stock_code or "").strip()
    stock_code = normalize_stock_code(raw_code)
    source_symbol = _clean_optional_text(version.source_symbol)
    if source_symbol is None and raw_code != stock_code:
        source_symbol = raw_code

    statement = str(version.statement or "").strip().lower()
    if statement not in STATEMENTS:
        raise ValueError(f"statement 必须是 {STATEMENTS} 之一，收到 {version.statement!r}")

    field_name = str(version.field_name or "").strip()
    if not _FIELD_RE.fullmatch(field_name):
        raise ValueError(f"field_name 必须是合法 SQL 列名（字母/数字/下划线），收到 {version.field_name!r}")

    report_date = _coerce_date(version.report_date, label="report_date")
    statement_scope = _clean_optional_text(version.statement_scope) or DEFAULT_STATEMENT_SCOPE
    period_start = (
        _coerce_period_date(version.period_start, label="period_start")
        if version.period_start is not None
        else None
    )
    period_end = (
        _coerce_period_date(version.period_end, label="period_end")
        if version.period_end is not None
        else None
    )
    if period_start is not None and period_end is not None and period_start > period_end:
        raise ValueError(f"period_start {period_start} 晚于 period_end {period_end}")

    value, _ = canonicalize_value(version.value)
    unit = _clean_optional_text(version.unit)
    announcement_id = _clean_optional_text(version.announcement_id)
    announcement_date = (
        _coerce_date(version.announcement_date, label="announcement_date")
        if version.announcement_date is not None
        else None
    )
    available_at, available_precision = resolve_availability(
        announcement_date=announcement_date,
        available_at=version.available_at,
        trading_dates=trading_dates,
    )

    revision_kind = (_clean_optional_text(version.revision_kind) or "original").lower()
    if revision_kind not in REVISION_KINDS:
        raise ValueError(f"revision_kind 必须是 {REVISION_KINDS} 之一，收到 {version.revision_kind!r}")
    if revision_kind in REVISION_EVENT_KINDS and announcement_id is None:
        raise ValueError(f"revision_kind={revision_kind!r} 必须带 announcement_id（公告事件表主键之一）")

    source = _clean_optional_text(version.source) or "unknown"
    source_version_order = version.source_version_order
    if isinstance(source_version_order, bool) or not isinstance(source_version_order, int):
        raise TypeError("source_version_order 必须是整数")
    pit_certified = bool(version.pit_certified)

    version_key = build_version_key(
        stock_code=stock_code,
        statement=statement,
        report_date=report_date,
        statement_scope=statement_scope,
        field_name=field_name,
        period_start=period_start,
        period_end=period_end,
        announcement_id=announcement_id,
        value=value,
        unit=unit,
    )

    return ResolvedFinancialVersion(
        version_key=version_key,
        stock_code=stock_code,
        source_symbol=source_symbol,
        statement=statement,
        report_date=report_date,
        statement_scope=statement_scope,
        field_name=field_name,
        period_start=period_start,
        period_end=period_end,
        value=value,
        unit=unit,
        announcement_id=announcement_id,
        announcement_date=announcement_date,
        available_at=available_at,
        available_precision=available_precision,
        source=source,
        source_version_order=source_version_order,
        revision_kind=revision_kind,
        revision_reason=_clean_optional_text(version.revision_reason),
        previous_version_key=_clean_optional_text(version.previous_version_key),
        raw_evidence_hash=_clean_optional_text(version.raw_evidence_hash),
        raw_evidence_ref=_clean_optional_text(version.raw_evidence_ref),
        normalization_rule=_clean_optional_text(version.normalization_rule),
        pit_certified=pit_certified,
    )


# ---------------------------------------------------------------------------
# 记录 / 结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FinancialVersionRecord:
    """``financial_statement_version`` 一行（as-of / 历史查询的返回元素）。"""

    version_key: str
    stock_code: str
    source_symbol: str | None
    statement: str
    report_date: date
    statement_scope: str
    field_name: str
    period_start: date | None
    period_end: date | None
    value: float | None
    unit: str | None
    announcement_id: str | None
    announcement_date: date | None
    available_at: datetime
    available_precision: str
    ingested_at: datetime
    source: str
    source_version_order: int
    revision_kind: str
    previous_version_key: str | None
    raw_evidence_hash: str | None
    raw_evidence_ref: str | None
    normalization_rule: str | None
    pit_certified: bool

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> FinancialVersionRecord:
        return cls(**{field.name: row[field.name] for field in fields(cls)})


@dataclass(frozen=True, slots=True)
class RevisionEventRecord:
    """``financial_revision_event`` 一行（公告更正事件）。"""

    event_key: str
    stock_code: str
    statement: str
    report_date: date
    statement_scope: str
    field_name: str
    announcement_id: str
    announcement_date: date | None
    available_at: datetime
    previous_version_key: str | None
    new_version_key: str
    revision_kind: str
    reason: str | None
    evidence_ref: str | None
    recorded_at: datetime

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> RevisionEventRecord:
        return cls(**{field.name: row[field.name] for field in fields(cls)})


@dataclass(frozen=True, slots=True)
class VersionImportResult:
    """一次批量导入的结果（按业务版本计，不是按抓取次数计）。"""

    inserted_version_keys: tuple[str, ...] = ()
    existing_version_keys: tuple[str, ...] = ()
    inserted_event_keys: tuple[str, ...] = ()

    @property
    def inserted(self) -> int:
        return len(self.inserted_version_keys)

    @property
    def skipped(self) -> int:
        return len(self.existing_version_keys)

    @property
    def inserted_events(self) -> int:
        return len(self.inserted_event_keys)


@dataclass(frozen=True, slots=True)
class ProjectionResult:
    """显式投影结果：哪些字段真的被 UPDATE、写入值是什么。"""

    stock_code: str
    statement: str
    report_date: date
    updated_fields: tuple[str, ...]
    values: dict[str, float | None]
