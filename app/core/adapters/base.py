"""数据源适配器基础协议

所有适配器必须实现此协议。适配器可替换（PRD 附录 A.1），
每次抓取保留溯源元数据（source, fetch_time, raw_hash, confidence）。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import deque
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field, model_validator

logger = logging.getLogger(__name__)

# ─── 数据类型枚举 ──────────────────────────────────────────────────

DataType = Literal[
    "stock_list",           # 当前上市股票全集
    "price_daily",          # 日线行情 (raw/qfq/hfq)
    "balance_sheet",        # 资产负债表
    "income_statement",     # 利润表
    "cash_flow",            # 现金流量表
    "dividends",            # 分红记录
    "xdxr",                 # 除权除息记录
    "announcements",        # 公告
    "listing_info",         # 上市信息 (ST/停牌/上市日期)
    "sw_industry",          # 申万行业分类（已废弃，仅保留兼容）
    "csrc_industry",        # CSRC（证监会）行业分类（当前口径）
    "trading_dates",        # 交易日历
    "company_profile",      # 公司资料（东财 F10 低频业务概览）
    "business_breakdown",   # 主营构成（东财 F10 低频业务概览）
    "treasury_yield_curve", # 财政部国债收益率曲线（独立低频基准域，P3）
    "share_capital_history", # 历史总股本链（CNINFO 主链 + 东财交叉校验，P4）
    "ipo_funding",       # IPO 首发募资（CNINFO 汇总，数据补全 2026-08-25）
    "placement_funding", # 增发/配股募资（东财 F10 BonusFinancing，数据补全 2026-08-25）
    "index_valuation",   # 指数估值历史（乐咕/申万主源 + 中证官网交叉，2026-08-25 建域）
    "buyback_funding",   # 股票回购/注销金额（东财回购明细，数据补全 2026-08-26）
    "hk_dividends",      # 港股分红事件（东财 datacenter，2026-09-04）
    "etf_daily",             # ETF 日线行情（同花顺官方 Financial-API，2026-09-05）
    "etf_snapshot",          # ETF 行情快照（同花顺官方 Financial-API，2026-09-05）
    "etf_profile",           # ETF 基本资料（同花顺官方 Financial-API，2026-09-05）
    "etf_track_percentile",  # ETF 跟踪指数 PE-TTM 五年分位历史（同花顺，2026-09-05）
]

AdjustType = Literal["raw", "qfq", "hfq"]
ConfidenceLevel = Literal["strict", "approximate", "missing"]

# 2026-11-12 契约 §1：适配器错误分类（单一真相，所有适配器/manager 共用）。
#
# 熔断判据（唯一实现在 AdapterManager._counts_toward_circuit）：
#   计入熔断 = error_kind == "source_unavailable"
#              OR (error_kind in ("none", "") AND error 非空 AND 无数据)
#              ↑ 后者是**未迁移适配器的兜底**：本轮只把 T1 归属适配器迁移到
#                明确分类，tdx/sina/ths/cninfo_funding/capital_history/
#                index_valuation 等仍返回"error 非空 + 空数据"；若一律不计，
#                真实源故障会被无限重捶，退化成"每只票白跑一轮"。
#   不计熔断 = legal_empty / source_unsupported / per_symbol_data_error /
#              deadline / truncated_ok（无论 error/reason 是否为空）
ErrorKind = Literal[
    "none",                  # 正常
    "legal_empty",           # 源正常，但没有数据（无分红历史、当日无公告…）
    "per_symbol_data_error", # 个别代码的数据格式问题（列缺失、单票解析失败）
    "source_unsupported",    # 源能力缺失（BSE 不支持、CNINFO 分红需 PDF 解析）
    "source_unavailable",    # 源真的不可用（网络/风控/5xx/超时/异常）→ 明确计入熔断
    "deadline",              # 调用方预算耗尽（出生即超时）→ 不计熔断
    "truncated_ok",          # 拿到部分数据且已标记截断（合法不完整）→ 不计熔断
]

#: 契约内明确计入熔断的 error_kind 集合（manager 只读这一份口径）。
#: 未迁移适配器的 "none"+error+空数据 兜底不在此集合，见
#: AdapterManager._counts_toward_circuit()（唯一判据实现）。
CIRCUIT_FAILURE_ERROR_KINDS: Final[frozenset[str]] = frozenset({"source_unavailable"})
# P0-1: cninfo_csrc 是 CSRC 行业适配器的独立源名（与 cninfo 公告/分红适配器区分）
SourceName = Literal["cninfo", "cninfo_csrc", "akshare_eastmoney", "tdx", "baostock", "tencent", "sina", "ths", "sws", "local_cache", "eastmoney_f10", "czb_mof", "cninfo_capital", "cninfo_funding", "legulegu", "csindex", "eastmoney_repurchase", "eastmoney_hk_dividend", "csmar"]
# 2026-09-17 Phase B1：新增 csmar 源名。
# 用途：CSMAR C17 学术数据包（额外资料/，商业授权、禁止对外分发）作为
# 历史期第三方核验与回填源。该包只提供财务三表与财务指标、不含行情，
# 时间截止 2025-03-31。写入必须带 source='csmar' 的 lineage，不得冒充免费源。
# 字段采用遵循"三色灯"规则（详见
# .planning/2026-09-17-datapackage-research/CSMAR_COLOR_VERDICT.md）：
# 公式一致才可采用；名称相同但公式不同，只做参考、不进主链。


# ─── 请求/响应模型 ──────────────────────────────────────────────────

class FetchRequest(BaseModel):
    """标准化的数据抓取请求"""
    data_type: DataType
    stock_codes: list[str] = Field(default_factory=list)  # 空列表=全市场
    start_date: str | None = None       # YYYY-MM-DD
    end_date: str | None = None         # YYYY-MM-DD
    fields: list[str] | None = None     # None=全部标准字段
    adjust: AdjustType = "raw"          # 仅 price_daily 使用
    extra_params: dict[str, Any] = Field(default_factory=dict)

    model_config = {"arbitrary_types_allowed": True}

    def deadline_exceeded(self) -> bool:
        deadline = self.extra_params.get("deadline_monotonic")
        return deadline is not None and time.monotonic() >= float(deadline)

    def remaining_seconds(self, default: float) -> float:
        deadline = self.extra_params.get("deadline_monotonic")
        if deadline is None:
            return default
        return max(0.0, min(default, float(deadline) - time.monotonic()))


class SourceMetadata(BaseModel):
    """每次抓取的溯源元数据。

    2026-11-12 契约 §1：新增 error_kind/reason/skipped_codes/missing_columns/
    truncated。全部带默认值，旧调用点（只传 source/fetch_time/hash/confidence/
    error）继续可用。
    """
    source: SourceName
    fetch_time: datetime
    raw_response_hash: str              # SHA256(raw_response)
    confidence: ConfidenceLevel
    api_version: str | None = None
    row_count: int = 0
    error: str | None = None
    #: 错误分类；默认 "none" 保证旧代码不炸，只有 "source_unavailable" 计入熔断。
    error_kind: ErrorKind = "none"
    #: 合法空/不支持/截断/超时的人读说明；日志必须用它，禁止打印字面 None。
    reason: str | None = None
    #: code → reason：源明确不支持的股票，不得拼进 error 字符串。
    skipped_codes: dict[str, str] = Field(default_factory=dict)
    #: 列名容错时缺失的标准字段名，供上层结构化披露。
    missing_columns: list[str] = Field(default_factory=list)
    #: 是否发生截断；error_kind="truncated_ok" 时强制为 True。
    truncated: bool = False

    @model_validator(mode="after")
    def _truncated_implies_truncated_ok_flag(self) -> SourceMetadata:
        """契约 §1：error_kind="truncated_ok" 必须同时 truncated=True。"""
        if self.error_kind == "truncated_ok" and not self.truncated:
            self.truncated = True
        return self


class FetchResult(BaseModel):
    """标准化的数据抓取结果"""
    data: list[dict[str, Any]]          # 标准化记录
    metadata: SourceMetadata
    raw_response: bytes | None = None   # 原始响应（用于归档）

    model_config = {"arbitrary_types_allowed": True}


# ─── 适配器协议 ─────────────────────────────────────────────────────

@runtime_checkable
class DataAdapter(Protocol):
    """数据源适配器协议

    每个适配器封装一个具体数据源（AKShare/CNINFO/TDX/BaoStock），
    将源特定的 API 调用转换为标准化的 FetchResult。
    """

    @property
    def name(self) -> SourceName:
        """适配器名称"""
        ...

    @property
    def supported_data_types(self) -> set[DataType]:
        """此适配器支持的数据类型集合"""
        ...

    @property
    def rate_limit_interval(self) -> float:
        """请求间隔（秒）"""
        ...

    def can_handle(self, request: FetchRequest) -> bool:
        """是否可以处理此请求"""
        ...

    def fetch(self, request: FetchRequest) -> FetchResult:
        """执行数据抓取，返回标准化结果"""
        ...


# ─── 限速等待计量（只读计数器，**不参与任何限速判据**）─────────────────────
#
# 为什么需要它（reports/199 §2 的现场）：价格阶段那行"耗时拆解"过去把
# "排队/限速"算成 `总 - 抓取 - 写库`，可抓取区间**本身就把 0.2s 间隔锁的
# sleep 包在里面**，于是这一项结构上永远是 0 —— 想知道的那一项恰好测不出来。
# 现在由 :meth:`BaseAdapter._wait_rate_limit` 在真正 sleep 的地方**如实记账**。
#
# 为什么是模块级一份、而不是按 adapter 实例分桶：一轮价格阶段会跨多个适配器
# 实例 + 两个线程池（``vd-price-request`` / ``vd-price-stock``），按实例分桶后
# "这一轮总共等了多久"还得遍历实例、还容易漏；调用方只要在阶段开始时
# :func:`reset_rate_limit_wait`、结束时 :func:`rate_limit_wait_seconds` 读一次。
# 代价是"同时跑两个不同阶段"时读数会混——价格步骤与其他步骤本来就是串行的
# （自动更新控制器加锁），所以按全局累计是安全的。
_RATE_LIMIT_WAIT_LOCK = threading.Lock()
_RATE_LIMIT_WAIT_TOTAL: float = 0.0


def reset_rate_limit_wait() -> None:
    """把"限速等待累计"归零（阶段开始时调用；幂等、线程安全）。"""
    global _RATE_LIMIT_WAIT_TOTAL
    with _RATE_LIMIT_WAIT_LOCK:
        _RATE_LIMIT_WAIT_TOTAL = 0.0


def rate_limit_wait_seconds() -> float:
    """自上次 :func:`reset_rate_limit_wait` 以来，所有线程在限速锁上**睡掉**的总秒数。

    语义是"各线程累加"：16 个线程各等 0.2s 就是 3.2s，所以它可以**大于**墙钟，
    与"抓取(墙钟)"是两个不同口径 —— 日志里必须标清楚，别让读数的人相加。
    """
    with _RATE_LIMIT_WAIT_LOCK:
        return _RATE_LIMIT_WAIT_TOTAL


def _record_rate_limit_wait(seconds: float) -> None:
    """把一次限速等待累加进模块级计数器（负数按 0 收口，绝不把总数写成负）。"""
    global _RATE_LIMIT_WAIT_TOTAL
    elapsed = max(float(seconds), 0.0)
    if elapsed <= 0:
        return
    with _RATE_LIMIT_WAIT_LOCK:
        _RATE_LIMIT_WAIT_TOTAL += elapsed


# ─── 基础适配器（提供通用功能） ─────────────────────────────────────

class BaseAdapter:
    """适配器基类，提供限流、哈希、元数据等通用功能"""

    _name: SourceName
    _supported: set[DataType]
    _rate_limit: float
    # P2修复: 改为实例属性（原为类属性，所有实例共享rate-limit时间戳）
    _last_request_time: float = 0.0  # 保留类属性作为默认值，实例会在__init__中覆盖

    def __init__(self, name: SourceName, supported: set[DataType], rate_limit: float = 1.0) -> None:
        self._name = name
        self._supported = supported
        self._rate_limit = rate_limit
        self._last_request_time: float = 0.0  # P2修复: 实例属性而非类属性
        self._rate_limit_lock = threading.Lock()
        self._response_durations: deque[float] = deque(maxlen=10)
        self._adaptive_rate_limit = rate_limit

    @property
    def name(self) -> SourceName:
        return self._name

    @property
    def supported_data_types(self) -> set[DataType]:
        return self._supported

    @property
    def rate_limit_interval(self) -> float:
        return self._adaptive_rate_limit

    def can_handle(self, request: FetchRequest) -> bool:
        return request.data_type in self._supported

    def _wait_rate_limit(self) -> None:
        """确保请求间隔不低于 rate_limit

        **限速行为一个字没改**（同一把实例锁、同一个 sleep、同一处
        ``_last_request_time`` 更新）；只是在真睡完之后把**实际睡掉的时长**记进
        模块级计数器（:func:`rate_limit_wait_seconds`），供价格阶段的耗时拆解
        单独报"限速等待"。记账放在锁外：计数器自己的锁与实例锁不会嵌套。
        """
        waited = 0.0
        with self._rate_limit_lock:
            elapsed = time.monotonic() - self._last_request_time
            if elapsed < self._adaptive_rate_limit:
                # 记"真的睡了多久"而不是"计划睡多久"：sleep 普遍会超时一两毫秒，
                # 一轮上万次请求按计划值记会系统性低估。
                sleep_started = time.monotonic()
                time.sleep(self._adaptive_rate_limit - elapsed)
                waited = time.monotonic() - sleep_started
            self._last_request_time = time.monotonic()
        if waited > 0:
            _record_rate_limit_wait(waited)

    def record_response_duration(self, seconds: float) -> None:
        """Adapt request spacing to recent source latency without changing config.

        Only the actual network request duration must be reported (excluding
        rate-limit queue waits), otherwise parallel load inflates the window
        and the spacing is permanently pushed upward. Escalation requires two
        long-tail responses within the recent window, not a single one.
        """
        with self._rate_limit_lock:
            self._response_durations.append(max(0.0, seconds))
            previous = self._adaptive_rate_limit
            window = list(self._response_durations)
            long_tails = sum(1 for duration in window if duration > 30)
            if seconds > 30 and long_tails >= 2:
                self._adaptive_rate_limit = (
                    0.5 if self._adaptive_rate_limit < 0.5 else 1.0
                )
            elif (
                len(window) == self._response_durations.maxlen
                and max(window) < 10
            ):
                self._adaptive_rate_limit = max(
                    self._rate_limit,
                    self._adaptive_rate_limit - 0.1,
                )
            if previous != self._adaptive_rate_limit:
                logger.warning(
                    "%s 自适应请求间隔 %.1fs -> %.1fs（近 %d 次长尾 %d）",
                    self._name,
                    previous,
                    self._adaptive_rate_limit,
                    len(window),
                    long_tails,
                )

    def _make_metadata(
        self,
        raw_response: bytes | str | None,
        row_count: int,
        confidence: ConfidenceLevel = "approximate",
        error: str | None = None,
        api_version: str | None = None,
        *,
        error_kind: ErrorKind = "none",
        reason: str | None = None,
        skipped_codes: dict[str, str] | None = None,
        missing_columns: list[str] | None = None,
        truncated: bool = False,
    ) -> SourceMetadata:
        """构建溯源元数据"""
        raw_bytes = b""
        if isinstance(raw_response, bytes):
            raw_bytes = raw_response
        elif isinstance(raw_response, str):
            raw_bytes = raw_response.encode("utf-8")

        raw_hash = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else hashlib.sha256(b"<empty>").hexdigest()

        return SourceMetadata(
            source=self._name,
            fetch_time=datetime.now(UTC),
            raw_response_hash=raw_hash,
            confidence=confidence,
            api_version=api_version,
            row_count=row_count,
            error=error,
            error_kind=error_kind,
            reason=reason,
            skipped_codes=dict(skipped_codes or {}),
            missing_columns=list(missing_columns or []),
            truncated=truncated,
        )

    def _make_result(
        self,
        data: list[dict[str, Any]],
        raw_response: bytes | str | None = None,
        confidence: ConfidenceLevel = "approximate",
        error: str | None = None,
        api_version: str | None = None,
        *,
        error_kind: ErrorKind = "none",
        reason: str | None = None,
        skipped_codes: dict[str, str] | None = None,
        missing_columns: list[str] | None = None,
        truncated: bool = False,
    ) -> FetchResult:
        """构建标准化结果"""
        metadata = self._make_metadata(
            raw_response=raw_response,
            row_count=len(data),
            confidence=confidence,
            error=error,
            api_version=api_version,
            error_kind=error_kind,
            reason=reason,
            skipped_codes=skipped_codes,
            missing_columns=missing_columns,
            truncated=truncated,
        )
        return FetchResult(
            data=data,
            metadata=metadata,
            raw_response=(
                raw_response if isinstance(raw_response, bytes)
                else raw_response.encode("utf-8") if isinstance(raw_response, str) else None
            ),
        )

    def _make_empty_result(
        self,
        reason: str,
        confidence: ConfidenceLevel = "missing",
        *,
        error_kind: ErrorKind = "source_unavailable",
    ) -> FetchResult:
        """构建"空结果 + error"（历史语义：空数据带说明=失败）。

        默认 ``error_kind="source_unavailable"`` 保持旧行为：调用
        ``_make_empty_result(reason)`` 的适配器仍被视作源不可用。已知是
        合法空/能力缺失/超时的调用方必须显式传 error_kind，或改用
        ``_make_legal_empty_result``。
        """
        metadata = self._make_metadata(
            raw_response=None,
            row_count=0,
            confidence=confidence,
            error=reason,
            error_kind=error_kind,
            reason=reason,
        )
        return FetchResult(data=[], metadata=metadata)

    def _make_legal_empty_result(
        self,
        reason: str,
        *,
        error_kind: ErrorKind = "legal_empty",
        confidence: ConfidenceLevel = "missing",
        skipped_codes: dict[str, str] | None = None,
        missing_columns: list[str] | None = None,
    ) -> FetchResult:
        """构建"合法空"结果：error 保持 None，人读说明写 reason。

        用于合法缺失/能力缺失/预算耗尽/截断：manager 不计熔断，日志禁止
        打印字面 None。
        """
        metadata = self._make_metadata(
            raw_response=None,
            row_count=0,
            confidence=confidence,
            error=None,
            error_kind=error_kind,
            reason=reason,
            skipped_codes=skipped_codes,
            missing_columns=missing_columns,
        )
        return FetchResult(data=[], metadata=metadata)

    def fetch(self, request: FetchRequest) -> FetchResult:
        """子类必须实现"""
        raise NotImplementedError(f"{self._name} 适配器未实现 fetch 方法")
