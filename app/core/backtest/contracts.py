"""回测核心的数据合同、异常与纯哈希/日期工具。

只读/纯函数层：不读写正式库，不依赖 app.cli/web/schema。真实数据通过 ``BacktestData``
协议注入（见 ``data.py``／``staging.py``）；tests 使用 ``SyntheticBacktestData``。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

ENGINE_VERSION = "backtest_core_v1"
PANEL_FORMULA_VERSION = "industry_panel_v1"
NAV_METRICS_FORMULA_VERSION = "nav_metrics_v1"
RETURN_FORMULA_VERSION = "total_return_open_to_close_v1"
EVENT_STUDY_FORMULA_VERSION = "event_study_v1"
RIGHTS_POLICIES = ("decline", "subscribe")
GOOD_OUTCOME_KINDS = ("beat_benchmark", "positive", "annualized_above")
#: 财务观测口径（不得把快报/预告/季报当年报）。
OBSERVATION_KINDS: tuple[str, ...] = (
    "annual_report", "express_report", "forecast", "quarterly_report", "interim_report", "other", "unknown",
)
ANNUAL_OBSERVATION_KINDS: tuple[str, ...] = ("annual_report",)
#: L-only descriptive inputs: review_status=not_mapped derived fields kept in a
#: SEPARATE ledger for latest-restated (L) industry-panel description only.
#: They are never usable PIT candidates and never enter P/backtest reads.
LATEST_ONLY_DERIVED_SOURCE = "staging:financial_latest_only_not_mapped"
LATEST_ONLY_DERIVED_FIELDS: tuple[str, ...] = ("interest_bearing_debt", "capex")
#: 行业 available_at 可进入 P 认证的 basis（必须含真实公告证据；仅法定截止日不算）。
PIT_VERIFIED_INDUSTRY_BASES: tuple[str, ...] = (
    "max_statutory_and_announcement",
    "actual_announcement_verified",
    "announcement_verified",
)


class BacktestError(ValueError):
    """回测合同的基类错误（调用方应显式处理，不静默吞掉）。"""


class FutureDataError(BacktestError):
    """试图在没有 cutoff 的 PIT 查询里使用当前/latest 值。"""


class UncertifiedDataError(BacktestError):
    """要求认证数据但观测未通过认证。"""


class RuleError(BacktestError):
    """规则不合法或引用了不可回放字段。"""


class DataContractError(BacktestError):
    """数据行违反字段合同。"""


class RawPriceRequiredError(BacktestError):
    """试图把 qfq/hfq 价当作成交/收益事实。"""


class PolicyViolation(BacktestError):
    """违反冻结的时间/OOS/政策约束（例如在 OOS 窗上选参）。"""


def as_date(value: Any) -> dt.date | None:
    """宽容转 date；None/空串→None；非法抛 DataContractError。"""
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()[:10]
    try:
        return dt.date.fromisoformat(text)
    except ValueError as exc:
        raise DataContractError(f"invalid date: {value!r}") from exc


def as_datetime(value: Any) -> dt.datetime | None:
    """规范化成 naive 北京时间 datetime；date 输入按 00:00。"""
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time(0, 0))
    text = str(value).strip()
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            day = dt.date.fromisoformat(text[:10])
        except ValueError as exc:
            raise DataContractError(f"invalid datetime: {value!r}") from exc
        return dt.datetime.combine(day, dt.time(0, 0))
    return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed


def round_price(value: float) -> float:
    """交易所报价最小变动 0.01 元（四舍五入 half-up）。"""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def finite(value: Any, *, name: str = "value") -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise DataContractError(f"{name} not numeric: {value!r}") from exc
    if not math.isfinite(out):
        return None
    return out


def canonicalize(value: Any) -> Any:
    """JSON 可序列化 + 确定性顺序；用于 stable_hash。"""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DataContractError("non-finite float cannot be hashed")
        return 0.0 if value == 0 else value
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return canonicalize(dataclasses.asdict(value))
    if isinstance(value, Mapping):
        return {str(k): canonicalize(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [canonicalize(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((canonicalize(v) for v in value), key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
    if hasattr(value, "item"):  # numpy scalars
        return canonicalize(value.item())
    raise DataContractError(f"cannot canonicalize {type(value).__name__}: {value!r}")


def stable_hash(value: Any) -> str:
    text = json.dumps(canonicalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── 交易时段/交易日工具 ────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class TradingCalendar:
    dates: tuple[dt.date, ...]
    _idx: dict[dt.date, int] | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        ordered = tuple(sorted(set(self.dates)))
        if not ordered:
            raise DataContractError("trading calendar is empty")
        object.__setattr__(self, "dates", ordered)

    def __contains__(self, day: dt.date) -> bool:
        return day in self._index()

    def _index(self) -> dict[dt.date, int]:
        cached = self._idx
        if cached is None:
            cached = {d: i for i, d in enumerate(self.dates)}
            object.__setattr__(self, "_idx", cached)
        return cached

    def index(self, day: dt.date) -> int:
        return self._index()[day]

    def has(self, day: dt.date) -> bool:
        return day in self._index()

    def next_on_or_after(self, day: dt.date) -> dt.date:
        for d in self.dates:
            if d >= day:
                return d
        raise DataContractError(f"no trading day on/after {day}")

    def strictly_after(self, day: dt.date) -> dt.date:
        for d in self.dates:
            if d > day:
                return d
        raise DataContractError(f"no trading day after {day}")

    def on_or_before(self, day: dt.date) -> dt.date:
        for d in reversed(self.dates):
            if d <= day:
                return d
        raise DataContractError(f"no trading day on/before {day}")

    def between(self, start: dt.date | None = None, end: dt.date | None = None) -> list[dt.date]:
        return [d for d in self.dates if (start is None or d >= start) and (end is None or d <= end)]

    def shift(self, day: dt.date, n: int) -> dt.date | None:
        """从 day（须在日历）向后（n>0）或向前（n<0）移动 n 个交易日；越界 None。"""
        idx = self.index(day) + n
        if idx < 0 or idx >= len(self.dates):
            return None
        return self.dates[idx]


# ── 数据记录（只存事实；校验在 post_init 完成）────────────────────────
@dataclass(frozen=True, slots=True)
class PriceBar:
    stock_code: str
    trade_date: dt.date
    open: float
    high: float
    low: float
    close: float
    pre_close: float | None = None
    volume: float | None = None
    turnover: float | None = None
    tradestatus: int = 1  # 1=可交易；0=停牌（Baostock 口径）
    is_st: bool | None = None
    up_limit: float | None = None
    down_limit: float | None = None
    adjust: str = "raw"
    source: str = ""
    status_known: bool = True  # 逐行状态证据：True=is_st/tradestatus 已知；False=来源未知
    status_source: str = ""

    def __post_init__(self) -> None:
        code = str(self.stock_code).strip()
        if not code:
            raise DataContractError("PriceBar.stock_code empty")
        day = as_date(self.trade_date)
        if day is None:
            raise DataContractError("PriceBar.trade_date missing")
        adj = str(self.adjust or "raw").strip().lower()
        if adj not in ("raw", "none", "unadjusted", "3", ""):
            raise RawPriceRequiredError(
                f"raw prices only: {code} {day} adjust={self.adjust!r}; qfq/hfq is reference-only"
            )
        vals = {}
        for name in ("open", "high", "low", "close"):
            v = finite(getattr(self, name), name=name)
            if v is None or v <= 0:
                raise DataContractError(f"PriceBar {code} {day} invalid {name}={getattr(self, name)!r}")
            vals[name] = v
        if vals["high"] < vals["low"]:
            raise DataContractError(f"PriceBar {code} {day} high<low")
        object.__setattr__(self, "stock_code", code)
        object.__setattr__(self, "trade_date", day)
        for name, v in vals.items():
            object.__setattr__(self, name, v)
        for name in ("pre_close", "volume", "turnover", "up_limit", "down_limit"):
            object.__setattr__(self, name, finite(getattr(self, name), name=name))
        object.__setattr__(self, "status_known", bool(self.status_known))
        object.__setattr__(self, "tradestatus", 1 if int(self.tradestatus or 0) == 1 and self.status_known else 0)
        object.__setattr__(self, "adjust", "raw")

    @property
    def tradable(self) -> bool:
        return self.status_known and self.tradestatus == 1

    def raw_return_row(self) -> dict[str, Any]:
        """传给 app.core.total_return.compute_total_return_series 的原始价行。"""
        return {
            "stock_code": self.stock_code,
            "trade_date": self.trade_date,
            "close": self.close,
            "volume": self.volume,
            "tradestatus": self.tradestatus,
        }


@dataclass(frozen=True, slots=True)
class CorporateActionEvent:
    stock_code: str
    event_date: dt.date
    cash_per_share: float = 0.0
    bonus_per_share: float = 0.0
    transfer_per_share: float = 0.0
    rights_ratio: float | None = None
    rights_price: float | None = None
    share_event_class: str = "none"
    status: str = "complete"
    flags: tuple[str, ...] = ()
    xdxr_fenhong: float | None = None
    xdxr_songzhuangu: float | None = None
    announcement_date: dt.date | None = None
    evidence_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "stock_code", str(self.stock_code).strip())
        day = as_date(self.event_date)
        if day is None:
            raise DataContractError("CorporateActionEvent.event_date missing")
        object.__setattr__(self, "event_date", day)
        for name in (
            "cash_per_share", "bonus_per_share", "transfer_per_share",
            "rights_ratio", "rights_price", "xdxr_fenhong", "xdxr_songzhuangu",
        ):
            object.__setattr__(self, name, finite(getattr(self, name), name=name))
        for name in ("cash_per_share", "bonus_per_share", "transfer_per_share"):
            if getattr(self, name) is None:
                object.__setattr__(self, name, 0.0)
        flags = self.flags
        if isinstance(flags, str):
            flags = tuple(f for f in flags.split(";") if f)
        object.__setattr__(self, "flags", tuple(str(f) for f in flags))
        if self.announcement_date is not None:
            object.__setattr__(self, "announcement_date", as_date(self.announcement_date))

    def ledger_row(self) -> dict[str, Any]:
        """传给 total_return 的事件账本行（字段与 actions ledger 对齐）。"""
        return {
            "stock_code": self.stock_code,
            "event_date": self.event_date,
            "cash_per_share": self.cash_per_share,
            "bonus_per_share": self.bonus_per_share,
            "transfer_per_share": self.transfer_per_share,
            "rights_ratio": self.rights_ratio,
            "rights_price": self.rights_price,
            "share_event_class": self.share_event_class,
            "status": self.status,
            "flags": list(self.flags),
            "xdxr_fenhong": self.xdxr_fenhong,
            "xdxr_songzhuangu": self.xdxr_songzhuangu,
        }


@dataclass(frozen=True, slots=True)
class TerminalInfo:
    """退市/换股/吸收合并终局（来自 staging terminal_flags 或人工核实表）。"""

    stock_code: str
    settlement_status: str = "delist_settlement_missing"
    settlement_type: str | None = None  # cash_offer | swap_merger | missing
    offer_price: float | None = None
    swap_ratio: float | None = None
    successor_price: float | None = None
    cash_per_old_share: float | None = None
    successor_code: str | None = None
    evidence_id: str = ""

    def terminal_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "stock_code": self.stock_code,
            "settlement_status": self.settlement_status,
        }
        if self.settlement_type is not None:
            row["settlement_type"] = self.settlement_type
        for name in ("offer_price", "swap_ratio", "successor_price", "cash_per_old_share"):
            v = getattr(self, name)
            if v is not None:
                row[name] = v
        return row


@dataclass(frozen=True, slots=True)
class StatusInterval:
    stock_code: str
    kind: str  # st | listed | board | suspended
    effective_from: dt.date
    effective_to: dt.date | None = None  # 开区间截止（当日已不生效）
    value: Any = True
    available_at: dt.datetime | None = None
    source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "effective_from", as_date(self.effective_from))
        object.__setattr__(self, "effective_to", as_date(self.effective_to))
        if self.available_at is not None:
            object.__setattr__(self, "available_at", as_datetime(self.available_at))

    def covers(self, day: dt.date) -> bool:
        return self.effective_from <= day and (self.effective_to is None or day < self.effective_to)


@dataclass(frozen=True, slots=True)
class SecurityInfo:
    stock_code: str
    name: str = ""
    exchange: str = ""
    board: str | None = None  # main | chinext | star | bse | None
    listing_date: dt.date | None = None
    delisting_date: dt.date | None = None
    status_intervals: tuple[StatusInterval, ...] = ()
    instrument_type: str = "stock"
    source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "stock_code", str(self.stock_code).strip())
        if self.listing_date is not None:
            object.__setattr__(self, "listing_date", as_date(self.listing_date))
        if self.delisting_date is not None:
            object.__setattr__(self, "delisting_date", as_date(self.delisting_date))
        intervals = tuple(self.status_intervals)
        object.__setattr__(self, "status_intervals", intervals)

    def is_st_as_of(self, day: dt.date) -> bool:
        active = [
            iv for iv in self.status_intervals
            if iv.kind == "st" and iv.covers(day)
        ]
        if not active:
            return False
        latest = max(active, key=lambda iv: (iv.available_at or dt.datetime.min, iv.effective_from))
        return bool(latest.value)

    def is_listed_as_of(self, day: dt.date) -> bool:
        if self.listing_date is None:
            return False
        if self.listing_date > day:
            return False
        return not (self.delisting_date is not None and self.delisting_date <= day)


@dataclass(frozen=True, slots=True)
class FinancialObservation:
    """字段级 PIT 财务观测（与 financial_statement_version / 等价 staging 对齐）。"""

    stock_code: str
    statement: str
    report_date: dt.date
    field_name: str
    value: float | None
    available_at: dt.datetime
    version_key: str = ""
    announcement_id: str = ""
    revision_kind: str = "original"
    certified: bool = False
    unit: str | None = None
    period_start: dt.date | None = None
    period_end: dt.date | None = None
    version_order: int = 0
    source: str = ""
    raw_evidence_ref: str = ""
    observation_kind: str = "unknown"  # annual_report / express_report / forecast / quarterly_report / ...
    usable_pit_candidate: bool = True
    period_report_flag: str = "official_periodic_report"
    first_disclosure_status: str = "original_confirmed"
    review_status: str = "usable_pit_candidate"
    ambiguous_same_day: bool = False
    quarantine_reason: str = ""
    quarantine: bool = False
    #: CNINFO report-period mismatch flag (staging/DB column).  ``False`` means
    #: the revision's report period was explicitly verified; ``True``/``None``
    #: stay unverified and are quarantined for annual ``later_revision`` rows in
    #: the T1/L guard (C4 certified ledger may still restore them).
    cninfo_report_period_mismatch: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "stock_code", str(self.stock_code).strip())
        for name in ("report_date", "period_start", "period_end"):
            v = getattr(self, name)
            if v is not None:
                object.__setattr__(self, name, as_date(v))
        if self.report_date is None:
            raise DataContractError("FinancialObservation.report_date missing")
        avail = as_datetime(self.available_at)
        if avail is None:
            raise DataContractError("FinancialObservation.available_at missing")
        object.__setattr__(self, "available_at", avail)
        object.__setattr__(self, "value", finite(self.value, name="value"))
        object.__setattr__(self, "certified", bool(self.certified))
        object.__setattr__(self, "version_order", int(self.version_order or 0))
        kind = str(self.observation_kind or "unknown").strip().lower()
        if kind not in OBSERVATION_KINDS:
            raise DataContractError(f"unknown observation_kind: {self.observation_kind!r}; allowed {OBSERVATION_KINDS}")
        object.__setattr__(self, "observation_kind", kind)
        object.__setattr__(self, "usable_pit_candidate", bool(self.usable_pit_candidate))
        object.__setattr__(self, "period_report_flag", str(self.period_report_flag or "").strip().lower())
        object.__setattr__(self, "first_disclosure_status", str(self.first_disclosure_status or "").strip().lower())
        object.__setattr__(self, "review_status", str(self.review_status or "").strip().lower())
        object.__setattr__(self, "ambiguous_same_day", bool(self.ambiguous_same_day))
        object.__setattr__(self, "quarantine_reason", str(self.quarantine_reason or "").strip())
        object.__setattr__(self, "quarantine", bool(self.quarantine))
        mismatch = self.cninfo_report_period_mismatch
        if mismatch is not None:
            try:
                if mismatch != mismatch:  # NaN
                    mismatch = None
            except (TypeError, ValueError):
                pass
            if isinstance(mismatch, str):
                flag = mismatch.strip().lower()
                mismatch = True if flag in ("true", "1", "t", "yes") else (
                    False if flag in ("false", "0", "f", "no") else None
                )
            elif mismatch is not None:
                mismatch = bool(mismatch)
        object.__setattr__(self, "cninfo_report_period_mismatch", mismatch)

    @property
    def pit_candidate_usable(self) -> bool:
        """财务 PIT 候选可用性：仅 usable_pit_candidate、periodic 候选、非隔离/非歧义。

        task-39 起 period_report_flag 与 observation_kind 统一为四类
        （annual_report/quarterly_report/express_report/forecast）；旧 official/later 值
        保留兼容。unknown_frd_missing 是完整年报/季报但 FRD 缺失，task-39 已恢复为
        usable 候选，因此不再在这里排除；ambiguous_same_day 仍必须排除。
        """
        return bool(
            self.usable_pit_candidate
            and not self.quarantine
            and not self.quarantine_reason
            and not self.ambiguous_same_day
            and self.review_status == "usable_pit_candidate"
            and self.period_report_flag in (
                "official_periodic_report", "later_periodic_report",
                "annual_report", "quarterly_report", "express_report", "forecast",
            )
            and self.first_disclosure_status != "ambiguous_same_day"
        )

    def rank_key(self) -> tuple[dt.datetime, int, str]:
        return (self.available_at, self.version_order, self.version_key)


@dataclass(frozen=True, slots=True)
class IndustryObservation:
    """行业 membership 观察（taxonomy 独立，不混轴）。"""

    stock_code: str
    taxonomy: str
    taxonomy_version: str
    level1_code: str | None
    level1_name: str | None
    level2_code: str | None
    level2_name: str | None
    report_date: dt.date
    available_at: dt.datetime
    certified: bool = False
    source: str = ""
    membership_kind: str = "period_tag"  # period_tag | official_change_event
    effective_from: dt.date | None = None
    effective_to: dt.date | None = None
    available_at_precision: str = "date_only_conservative"
    disclosure_source: str = ""
    evidence_id: str = ""
    availability_basis: str = ""
    statutory_deadline: dt.date | None = None
    actual_announcement_at: dt.datetime | None = None
    announcement_evidence_ref: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "stock_code", str(self.stock_code).strip())
        object.__setattr__(self, "report_date", as_date(self.report_date))
        object.__setattr__(self, "available_at", as_datetime(self.available_at))
        if self.report_date is None or self.available_at is None:
            raise DataContractError("IndustryObservation report_date/available_at missing")
        for name in ("effective_from", "effective_to"):
            v = getattr(self, name)
            if v is not None:
                object.__setattr__(self, name, as_date(v))
        object.__setattr__(self, "certified", bool(self.certified))
        basis = str(self.availability_basis or "").strip().lower()
        object.__setattr__(self, "availability_basis", basis)
        if self.statutory_deadline is not None:
            object.__setattr__(self, "statutory_deadline", as_date(self.statutory_deadline))
        if self.actual_announcement_at is not None:
            object.__setattr__(self, "actual_announcement_at", as_datetime(self.actual_announcement_at))
        # 缺证据列不抛错（由 staging 逐行隔离；pit_verified=False）；但若给出矛盾时点则仍拒绝。
        if basis in PIT_VERIFIED_INDUSTRY_BASES and self.statutory_deadline is not None and self.actual_announcement_at is not None:
            if self.available_at < self.actual_announcement_at:
                raise DataContractError(
                    f"industry available_at {self.available_at} precedes actual announcement {self.actual_announcement_at}"
                )
            if self.available_at.date() < self.statutory_deadline:
                raise DataContractError(
                    f"industry available_at date {self.available_at.date()} precedes statutory deadline {self.statutory_deadline}"
                )

    @property
    def pit_verified(self) -> bool:
        """可进入 P 回测的行业观测：certified + 真实公告证据 basis + 三件证据齐全 + 时点一致。"""
        return bool(
            self.certified
            and self.availability_basis in PIT_VERIFIED_INDUSTRY_BASES
            and self.statutory_deadline is not None
            and self.actual_announcement_at is not None
            and str(self.announcement_evidence_ref or "").strip()
            and self.available_at >= self.actual_announcement_at
            and self.available_at.date() >= self.statutory_deadline
        )

    def code_for(self, level: str) -> tuple[str | None, str | None]:
        if level == "L1":
            return self.level1_code, self.level1_name
        if level == "L2":
            return self.level2_code, self.level2_name
        raise DataContractError(f"unknown industry level: {level!r}")

    def rank_key(self) -> tuple[dt.date, dt.datetime, dt.date, str]:
        return (
            self.report_date,
            self.available_at,
            self.effective_from or dt.date.min,
            self.evidence_id,
        )


@dataclass(frozen=True, slots=True)
class ShareObservation:
    stock_code: str
    effective_date: dt.date
    total_shares: float
    available_at: dt.datetime
    source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "stock_code", str(self.stock_code).strip())
        object.__setattr__(self, "effective_date", as_date(self.effective_date))
        object.__setattr__(self, "available_at", as_datetime(self.available_at))
        shares = finite(self.total_shares, name="total_shares")
        if shares is None or shares <= 0:
            raise DataContractError("ShareObservation total_shares must be positive")
        object.__setattr__(self, "total_shares", shares)


@dataclass(frozen=True, slots=True)
class BenchmarkPoint:
    benchmark_id: str
    trade_date: dt.date
    close: float
    open: float | None = None
    is_total_return: bool = False
    source: str = ""
    name: str = ""

    def __post_init__(self) -> None:
        day = as_date(self.trade_date)
        if day is None:
            raise DataContractError("BenchmarkPoint.trade_date missing")
        object.__setattr__(self, "trade_date", day)
        for name in ("open", "close"):
            v = finite(getattr(self, name), name=name)
            if v is None or v <= 0:
                raise DataContractError(f"BenchmarkPoint {self.benchmark_id} {day} invalid {name}")
            object.__setattr__(self, name, v)
        object.__setattr__(self, "is_total_return", bool(self.is_total_return))


@dataclass(frozen=True, slots=True)
class PanelMetric:
    """行业面板一个指标格：值 + 有效样本 + 缺失原因 + 公式版本。"""

    metric: str
    value: float | None
    unit: str
    n_effective: int
    n_total: int
    null_reason: str | None = None
    status: str = "ok"
    formula_version: str = PANEL_FORMULA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def median(values: list[float]) -> float | None:
    clean = sorted(v for v in values if math.isfinite(v))
    n = len(clean)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return clean[mid]
    return (clean[mid - 1] + clean[mid]) / 2.0


def mean(values: list[float]) -> float | None:
    clean = [v for v in values if math.isfinite(v)]
    return sum(clean) / len(clean) if clean else None


def stdev(values: list[float], *, ddof: int = 1) -> float | None:
    clean = [v for v in values if math.isfinite(v)]
    if len(clean) <= ddof:
        return None
    m = sum(clean) / len(clean)
    return math.sqrt(sum((v - m) ** 2 for v in clean) / (len(clean) - ddof))
