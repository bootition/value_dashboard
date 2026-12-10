"""增量价格步骤的管道编排（reports/140 §2.5 拆分的第 4 块）。

## 这个模块是什么

`IncrementalUpdater._update_prices_incremental`（502 行）是全仓最难搬的一块：它同时
做**选股、抓取、攒批、落盘、降级判定、待重算标记**六件事，内嵌 3 个线程池
（request / stock / 主线程写库）与一套自适应并发，SQL 二十余条。搬走后
`update.py` 里只留同名薄委托，签名 / 返回值 / 异常 / 日志通道一字不改。

## 怎么切的

不是把 502 行整体平移到一个函数里（那只是把一堵墙挪个位置），而是按**关注点**
切成三段，每段都只经由显式入参拿状态：

1. :func:`_plan_price_scope` —— **选谁**。读取本地水位、待重拉 qfq 集合、
   研究优先名单，跑"缺口 + 血缘"那条目标集 SQL，算出每只股票自己的增量窗口、
   本轮 xdxr 全历史重拉集合与 `raw_full_refetch` 开关，产出 :class:`PriceScope`。
   两个 `skipped` 早退（`no_stock_meta` / `prices_up_to_date`）原样保留。
2. :func:`_run_price_pipeline` —— **怎么抓、怎么攒、什么时候落盘**。两个
   `ThreadPoolExecutor`、连续流水线（`fill_pipeline`）、自适应并发升降、
   `_PriceReplaceBuffer` 攒批与 `finally` 排空都在这里；结束（或异常）后把
   计数与证据装进 :class:`PricePipelineOutcome`。
3. :func:`_finalize_price_step` —— **怎么结算**。清待重拉集合、qfq 滞后降级
   `partial(qfq_lagged)`、写 `tech_recompute_pending` / `technical_pending`、
   拼 step 报告。
4. :func:`update_prices_incremental` —— 只有十来行的编排，把上面三段串起来。

## 边界（本模块不做什么）

- **不 import `app.core.update`**（会成循环依赖）。状态一律经由 `owner`
  显式读写（鸭子类型，不 import `IncrementalUpdater`）。
- **不自己打日志实例**：`logger` 由调用方注入，仍是 `app.core.update` 那一个
  logger 对象，日志通道（名字 / 级别 / 文案）与搬移前完全一致。
- **不自己看时钟**：`clock` 由调用方注入。搬移前 `time.monotonic()` 全部来自
  `update.time`，而 `tests/regression/test_price_batch_flush.py` 用
  `monkeypatch.setattr(update_module, "time", ...)` 跳表；注入成
  `lambda: time.monotonic()` 后这套 monkeypatch 语义逐字保留
  （`_PriceReplaceBuffer` 的时钟判据同样走这个 `clock`）。
- **`source_error_kind` 也只有一份实现**：契约 §1 的分类在 `update.py`，这里
  以入参接收，不复制第二份。

## 行为零变更怎么保证

搬移是**机械变换**：原文逐行切段，只做 `self.` → `owner.`、`time.monotonic(`
→ `clock(`、`_source_error_kind(` → `source_error_kind(` 这几个替换，并把三个
段间共享的局部量改成经 `PriceScope` / `PricePipelineOutcome` 传递。SQL 字面量、
日志文案、超时/退避/并发度公式、`_persist_price_batch` 的调用形态、`finally`
排空顺序全部原样。回归网：
``tests/regression/test_price_batch_flush.py``（攒批判据）、
``test_price_full_history_batch.py``（全历史替换 + finally 排空）、
``test_incremental_price_lineage.py``（增量血缘 SQL）、
``test_qfq_refetch_pending.py`` / ``test_qfq_recompute_trigger.py``（待重拉与重算
触发）、``test_incremental_update_scope.py``（范围收缩）。

## 2026-11-20 追加：三个 qfq 探针也搬到这里

`update.py` 行数棘轮（``tests/regression/test_update_structure.py``）红了，
按测试文档指示走"搬函数出去 + 原地薄委托"的正路，把**纯价格域**的三个探针
原样搬来（函数体逐字未改，只做 `self.` → `owner.`、`logger` 改入参）：

* :func:`qfq_lag_summary` ← `IncrementalUpdater._qfq_lag_summary`（85 行）
* :func:`qfq_watermarks` ← `IncrementalUpdater._qfq_watermarks`（28 行）
* :func:`qfq_lag_watermarks` ← `IncrementalUpdater._qfq_lag_watermarks`（43 行）

它们与已在这里的 :func:`raw_bars_beyond_qfq` / :func:`qfq_raw_watermarks` /
:func:`load_qfq_catchup_attempts` / :func:`defer_qfq_source_lag` 是同一套
"qfq 相对 raw 水位"判据，放在一起才看得出全貌。`IncrementalUpdater` 上的
同名方法仍是逐行薄委托，方法数不变（`test_update_structure.py` /
`test_update_step_inventory.py` 与既有 qfq 回归共同守这一层）。
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from app.core.adapters.base import (
    FetchRequest,
    rate_limit_wait_seconds,
    reset_rate_limit_wait,
)
from app.core.financial_period import cn_today
from app.core.update_parts.prices import PriceReplaceBuffer
from app.core.update_parts.retry import (
    mark_write_failed_kind,
    schedule_retry_backoff,
)

__all__ = [
    "PricePipelineOutcome",
    "PriceScope",
    "run_qfq_only_cycle",
    "update_prices_incremental",
]


@dataclass(slots=True)
class PriceScope:
    """本轮价格增量更新的"范围判定"结果（选股 + 窗口 + 重拉开关）。

    这是 :func:`_plan_price_scope` 唯一的出口：后半段（抓取管道与结算）只读
    这些字段，不再自己去查库、猜窗口。字段语义与搬移前的同名局部量一一对应。
    """

    target_stocks: list[dict]
    priority_codes: set[str]
    pending_qfq_codes: list[str]
    pending_set: set[str]
    pending_in_targets: set[str]
    target_date: str
    fallback_start: str
    end_date: str
    xdxr_codes: set[str]
    raw_full_refetch: bool
    # qfq 侧的"整段重拉（DELETE+INSERT）"语义。普通轮里它 == ``raw_full_refetch``；
    # qfq-only 轮把 ``raw_full_refetch`` 强制关掉（本轮不整段替换 raw），但
    # **必须**保留 qfq 这一半（2026-12-08 复审 P1-7）：`price_full_refetch_on_stale`
    # 是数据修复开关，qfq 全历史替换被连带降级成 upsert 会把复权序列写坏。
    qfq_full_refetch: bool = False
    # 本轮因"源侧 qfq 还没发"（gap < price_qfq_lag_bars 且本交易日已尝试满）
    # 被**延迟**的股票：既不抓取、也不算失败、不降级 partial、不写待重算名单。
    deferred_codes: list[str] = field(default_factory=list)
    # 候选裁决的逐条计数（为什么延迟 / 为什么没延迟），供报告与日志自证。
    defer_reasons: dict[str, int] = field(default_factory=dict)
    # `--qfq-only` 轮（唯一目的就是补 qfq）：**不重抓**已达标（`latest_raw_date
    # >= end_date` 且血缘齐备）的 raw —— 2026-12-08 现场：raw 已达标时整轮仍
    # raw+qfq 双发 → 5,575 只 × 2 请求 ≈ 37 分钟，而有 2 轮纯粹是为补 qfq 起的。
    # ⚠️ 它**不是**"raw 一个字节都不碰"：raw 有缺口/血缘缺失的股票仍要抓 raw
    # （否则 raw 缺口永远补不上，见 `fetch_one` 的 P1-3 注释）。它只关掉 raw 的
    # 整段重拉（`raw_full_refetch` → 删一行都不删）。
    qfq_only: bool = False


# ─── 价格阶段耗时拆解（reports/199 §2）──────────────────────────────────────
#
# 现场：价格阶段吞吐 11-28 4.80 → 11-30 3.33 → 12-01 2.60 req/s，上限 5.00。
# 源侧（现场直连腾讯 150ms/请求、并发 8/16 能跑 50/109 req/s）与限速
# （0.2s 间隔锁，日志无"自适应间隔上调"）都已排除，但**瓶颈是抓取 / 写库 /
# 排队限速，旧日志分不出来**——逐请求日志已降 DEBUG（reports/197 §4）。
# 所以这里只加"计量"，**不动任何业务逻辑、并发度与限速**。
#
# ## 2026-12 修复：旧口径是**假的**（两轮实测）
#
# 旧日志：``总 2388.4s = 抓取 64202.0s (99%) + 写库 585.1s (1%) + 排队/限速 0.0s (0%)``。
# 三处都说不通：
#
# * ``抓取`` 是 **27 个线程累加**的"线程·秒"，比总时长还大 26 倍，``99%`` 没有意义；
# * ``排队/限速`` 结构上**永远是 0**：它就是 ``总 - 抓取 - 写库`` 收口出来的残差，
#   而限速等待本来就发生在抓取区间**内部** —— 我们最想知道的那一项恰好测不出来；
# * 三档之和与 ``总`` 不可比，读者会得出"抓取占了 99% 的时间"这个错结论。
#
# 新口径（三类互斥、都与墙钟可比）：
#   抓取(墙钟) = 所有 fetch 区间的**并集**；写库(墙钟) = 写库区间的并集；
#   两者交集单列成"重叠"；其余归"其它(调度/GC)"。
#   于是 ``抓取 + 写库 - 重叠 + 其它 == 总`` 严格成立，百分比都以总为分母。
#   限速等待由 ``app/core/adapters/base.py`` 在真正 sleep 的地方累计，单独报一行，
#   并**显式标注重叠**（它落在抓取区间内，百分比不可相加）。

#: 价格主适配器限速间隔的兜底值（秒）：``config/default.yaml`` 的
#: ``rate_limit_interval.tencent: 0.2``，即 ``TencentAdapter.__init__(rate_limit=0.2)``。
#: ``BaseAdapter._wait_rate_limit`` 用一把实例级锁按这个间隔串行发请求，
#: 故理论上限 = 1 / 0.2 = **5.00 req/s**（与 reports/199 §2 的口径一致）。
#: 运行时优先读管理器里已加载的真实配置，读不到才用这个常量。
_PRICE_RATE_LIMIT_SECONDS_FALLBACK = 0.2


class PhaseWallClock(NamedTuple):
    """一次 :meth:`PricePhaseTimer.snapshot` 的结果（口径见 :class:`PricePhaseTiming`）。"""

    fetch_wall: float
    fetch_thread: float
    write_wall: float
    overlap: float
    fetch_requests: int


@dataclass(frozen=True, slots=True)
class PricePhaseTiming:
    """价格阶段耗时拆解的**快照**（纯数据，格式化见 :func:`_format_phase_breakdown`）。

    * ``fetch_wall_seconds``：**墙钟**。所有 ``fetch`` 调用区间 ``[进入, 离开]``
      的并集（:func:`merge_intervals`）—— 并发 27 个线程也不会超过总时长。
    * ``fetch_thread_seconds``：各线程耗时**累加**（旧版那个 64202.0s）。只作为
      括号里的参考量：它是"一共花了多少线程·秒"，不是占比分母。
    * ``rate_limit_wait_seconds``：所有线程在 ``BaseAdapter._wait_rate_limit``
      里**真的睡掉**的秒数（``app/core/adapters/base.py`` 的模块级计数器）。
      **它已经含在 ``fetch_wall_seconds`` 里面**（等待就发生在 fetch 区间内）。
    * ``write_wall_seconds``：写库（批次事务 + 收尾排空）区间的墙钟并集。
    * ``overlap_seconds``：抓取墙钟与写库墙钟的**交集**（``before_write`` 会先补满
      流水线，所以写库期间抓取确实在跑，不扣掉就会重复计）。
    * ``total_seconds``：整个价格阶段的墙钟（选股入口 → 打印这一行的时刻）。

    因此 ``抓取 + 写库 - 重叠 + 其它 == 总`` 严格成立（见格式化函数）。
    """

    total_seconds: float
    fetch_wall_seconds: float
    fetch_thread_seconds: float
    rate_limit_wait_seconds: float
    write_wall_seconds: float
    #: 实际发起的适配器抓取次数（raw + qfq 各算一次）；拿不到时允许为 ``None``。
    fetch_requests: int | None
    completed_stocks: int
    #: 适配器请求间隔（秒），用于折算"理论上限 req/s"；``<=0`` 表示读不到。
    rate_limit_seconds: float
    #: 抓取墙钟与写库墙钟的交集秒数（不重叠时是 0）。
    overlap_seconds: float = 0.0


def merge_intervals(
    intervals: Iterable[tuple[float, float]],
) -> list[tuple[float, float]]:
    """把 ``(start, end)`` 区间合并成互不重叠、按起点升序的并集。

    为什么不能直接相加：抓取跑在多个线程池里，``sum(每次 fetch 耗时)`` 得到的是
    "线程·秒"（实测 64202s），而墙钟只有 2388s —— 并发下的真实占用时长只能靠
    区间并集算，重叠部分只算一次。空列表 / 单点区间（``start == end``）不求值，
    所以空输入返回 ``[]``、负长度区间不会把总长拖成负数。
    """
    ordered = sorted(
        (min(float(a), float(b)), max(float(a), float(b)))
        for a, b in intervals
        if float(b) > float(a)
    )
    merged: list[tuple[float, float]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def interval_union_seconds(intervals: Iterable[tuple[float, float]]) -> float:
    """各区间的**并集**总长度（秒）；区间列表为空时是 0（不抛异常）。"""
    return sum(end - start for start, end in merge_intervals(intervals))


def interval_overlap_seconds(
    left: Iterable[tuple[float, float]],
    right: Iterable[tuple[float, float]],
) -> float:
    """两组区间的**交集**总长度（秒）：各自先合并成并集，再双指针扫一遍。"""
    merged_left = merge_intervals(left)
    merged_right = merge_intervals(right)
    total = 0.0
    left_index = right_index = 0
    while left_index < len(merged_left) and right_index < len(merged_right):
        start = max(merged_left[left_index][0], merged_right[right_index][0])
        end = min(merged_left[left_index][1], merged_right[right_index][1])
        if end > start:
            total += end - start
        if merged_left[left_index][1] <= merged_right[right_index][1]:
            left_index += 1
        else:
            right_index += 1
    return total


def _normalized_interval(started: float, finished: float) -> tuple[float, float]:
    """把一次计时的两个读数规整成"小在前、大在后"（时钟回拨也不产生负区间）。"""
    first, second = float(started), float(finished)
    return (first, second) if second >= first else (second, first)


class PricePhaseTimer:
    """价格阶段分段计时的**线程安全**累加器。

    价格流水线是多线程的（抓取跑在 ``vd-price-request`` / ``vd-price-stock`` 两个
    线程池里），而 ``float += x`` 不是原子操作 —— 不加锁就会**静默丢更新**，
    被吞掉的那部分时间会污染结论。所以计数与区间列表都在同一把锁里改。

    为什么存**区间**而不只存秒数：并发下"各线程耗时之和"没有物理意义（27 线程
    累加出 64202s 的那次事故），只有区间并集才是"这些线程实际占用了多久墙钟"。
    一轮价格约 1.1 万个区间，合并排序是一次 ``sort`` + 线性扫，开销可忽略。
    """

    __slots__ = (
        "_fetch_intervals",
        "_fetch_requests",
        "_fetch_thread_seconds",
        "_lock",
        "_write_intervals",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fetch_thread_seconds = 0.0
        self._fetch_requests = 0
        self._fetch_intervals: list[tuple[float, float]] = []
        self._write_intervals: list[tuple[float, float]] = []

    def add_fetch(self, started: float, finished: float) -> None:
        """记一次抓取区间 ``[started, finished]``（同一时钟的两个读数），请求数 +1。"""
        interval = _normalized_interval(started, finished)
        elapsed = interval[1] - interval[0]
        with self._lock:
            self._fetch_thread_seconds += elapsed
            self._fetch_intervals.append(interval)
            self._fetch_requests += 1

    def add_write(self, started: float, finished: float) -> None:
        """记一次写库区间（一个批次事务 / 一次收尾排空）。"""
        interval = _normalized_interval(started, finished)
        with self._lock:
            self._write_intervals.append(interval)

    def snapshot(self) -> PhaseWallClock:
        """``(抓取墙钟, 抓取线程累加, 写库墙钟, 重叠, 抓取次数)``。

        五个数**同一次加锁**读出（先把区间拷出来再算并集，避免边算边追加），
        否则"墙钟并集"与"请求数"会对不上。
        """
        with self._lock:
            fetch = list(self._fetch_intervals)
            write = list(self._write_intervals)
            thread_seconds = self._fetch_thread_seconds
            requests = self._fetch_requests
        return PhaseWallClock(
            fetch_wall=interval_union_seconds(fetch),
            fetch_thread=thread_seconds,
            write_wall=interval_union_seconds(write),
            overlap=interval_overlap_seconds(fetch, write),
            fetch_requests=requests,
        )


def _price_rate_limit_seconds(owner: Any) -> float:
    """价格主适配器当前的请求间隔（秒）；读不到就返回兜底常量。

    只读管理器上**已经加载好**的 ``_rate_limits`` 字典，刻意不调 ``get_adapter()``：
    那个入口会 ``_ensure_initialized()``（临时 import / 实例化一票适配器），
    为了日志括号里的一个数字去付这个代价不值当，也可能在测试里引入副作用。
    """
    try:
        limits = getattr(getattr(owner, "adapter_mgr", None), "_rate_limits", None)
        interval = float(limits["tencent"]) if isinstance(limits, dict) else 0.0
    except Exception:  # noqa: BLE001 - 上限只影响日志里的一个数字，读失败不许影响步骤
        interval = 0.0
    return interval if interval > 0 else _PRICE_RATE_LIMIT_SECONDS_FALLBACK


@dataclass(slots=True)
class PricePipelineOutcome:
    """抓取 + 攒批 + 落盘跑完之后的可观测结果（供结算段拼报告）。"""

    success_count: int
    fail_count: int
    updated_codes: list[str]
    failed_codes: list[str]
    completed: int
    write_batch_sizes: list[int]
    observed_concurrency: int
    started_at: float
    #: 本轮的追平尝试记账器（随批次落盘）。结算段只用它做兜底 flush 与计数；
    #: ``None`` 表示调用方没走流水线（测试/意外路径）→ 退回单次记账。
    catchup_tracker: QfqCatchupAttemptTracker | None = None
    #: 价格阶段分段计时的累加器（区间列表 + 请求数；结算段据此打印「耗时拆解」，
    #: reports/199 §2）。``None`` 表示没走流水线（测试/意外路径）→ 结算段按 0 记
    #: 墙钟、请求数记 None，日志照打一行。
    phase_timer: PricePhaseTimer | None = None
    #: 因"raw 已到目标日 / qfq-only 轮"而**没有发起** raw 请求的股票数
    #: （每只 = 省下 1 次 raw 请求）。2026-12-08 现场：这类股票占全市场 99.9%，
    #: 却是每轮 37 分钟里的一半请求量。
    raw_skipped_count: int = 0


# ─── 源侧 qfq 发布滞后：候选 + 裁决（reports/151 §1）──────────────────────
#
# 事故：选股 SQL 里的 ``qfq.latest_qfq_date < ?target`` 对"最新交易日"在
# **当晚 raw 已发、qfq 未发**的那几个小时里对全市场恒真 → 每轮重选 5400+ 只，
# 单轮从 3 分 40 秒变成 36–90 分钟（限速锁把单轮钉死在 ~150 股/分钟，只能
# 减少"扫的次数"，提不快单轮）。
#
# 修法：``qfq < raw``（复权序列没跟上自己的日线）**只作候选**，再由两条判据裁决：
#   1. gap = 该股自己 raw K 线里排在 qfq 最新日之后的根数。
#      gap ≥ ``price_qfq_lag_bars``（默认 2）= 真滞后 → **无条件重选**；
#   2. gap 更小（默认 1 = 源侧正常发布节奏）时，看同一 ``(raw, qfq)`` 水位在
#      **同一交易日**里已成功尝试的次数：≥ ``price_qfq_catchup_max_attempts``
#      （默认 2）→ 本轮跳过。
#
# 硬缺口（raw/qfq 为 NULL、raw < target、两个血缘缺失、在 qfq 待重拉集合里）
# 一律在上面两步之前就归入"必须抓"，延迟逻辑碰不到它们；判不出原因
# （gap 查不到 / 记录对不上 / 状态读失败）时默认**不延迟**——方向是宁可多扫
# 一轮，绝不漏更新。
#
# ## 2026-11-21：记账必须**跟着批次落盘**，否则整条裁决是死循环
#
# 旧实现把 :func:`mark_qfq_catchup_attempts` 只放在 :func:`_finalize_price_step`
# （整步跑完）。而延迟判据要读的正是这条记录 —— 于是：
#
#    价格步跑不到终点（超时被杀 / 进程重启 / 收尾异常）
#      → 记录永远不落盘 → 下轮没有"已尝试满"的证据
#      → :func:`defer_qfq_source_lag` 永远判不出延迟 → 又重选全市场
#      → 又跑不完 → 记录仍不落盘（自锁）
#
# 现场证据：``data_refresh_state`` 里**根本不存在** ``price_qfq_catchup_attempts``
# 这个 key；76MB 日志里「源侧 qfq 滞后」0 次命中 —— 裁决一次都没生效过。
#
# 修法：记账由 :class:`QfqCatchupAttemptTracker` 承担，跟着
# ``_persist_price_batch`` 的**每一个批次**走（内存累积 + 每批一次幂等写），
# 步末只做兜底 flush。只对**成功落库**的股票记账（失败不记 → 下轮重试）。
_QFQ_CATCHUP_ATTEMPTS_KEY = "price_qfq_catchup_attempts"
#: 尝试记录的条目上限（正常只存"今天且仍落后"的股票，极端源故障时防无限膨胀）。
_QFQ_CATCHUP_ATTEMPTS_LIMIT = 8000
#: 记账落盘的合并阈值：攒够这么多**新记账**才写一次 ``data_refresh_state``。
#: 为什么不能每只股票写一次：整张表是一个 JSON 值（事故形态下 5571 条 ≈ 500KB），
#: 实测一次写 ≈13ms；每只写一次 = 5571×13ms ≈ 72s。按 100 只合并 ≈ 56 次 ≈ 0.7s。
_QFQ_CATCHUP_FLUSH_STOCKS = 100
#: 记账落盘的时间兜底：即使没攒够 ``_QFQ_CATCHUP_FLUSH_STOCKS``，超过这么多秒也写一次。
#: 它兜的是"进程被硬杀（SIGKILL/重启，`finally` 跑不到）"——最多丢最后 N 秒的记账，
#: 而不是像旧实现那样一次都写不下去。
_QFQ_CATCHUP_FLUSH_SECONDS = 15.0
_QFQ_LAG_BARS_DEFAULT = 2
#: "已尝试满"的**冷却期**（分钟）。2026-12-02 事故（reports/202 §2）：
#: 记账只在"成功落库"时写、判据只认"同一 (raw, qfq) 水位 + 同一交易日"，
#: 于是收盘后头两轮（15:31 / 16:35，源侧还没发 qfq）就把 2,701 只的配额用光，
#: 之后**整天**不再重试 —— 而腾讯到 19:31 早已发布（实测 000001/000002/…
#: 的 qfq 末根就是当天）。判据因此变成自锁：只有抓到新水位才可能解锁，
#: 可抓取又被"已尝试满"挡住。现在加时间维度：过了冷却期就再试一次，
#: 不做"当天封死"。默认 60 分钟（与调度器 qfq 退避上限同量级）。
_QFQ_CATCHUP_COOLDOWN_MINUTES_DEFAULT = 60
_QFQ_CATCHUP_MAX_ATTEMPTS_DEFAULT = 2


def _day_text(value: Any) -> str | None:
    """把 DATE / 字符串水位统一成 ``YYYY-MM-DD``；判不出就返回 ``None``。"""
    if value is None:
        return None
    text = str(value).strip()
    return text[:10] or None


def _positive_int(value: Any, default: int) -> int:
    """读旋钮：非正整数（含缺省/手写坏值）一律回退到给定默认值。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 1 else default


def _positive_float(value: Any, default: float) -> float:
    """读旋钮：非正数（含缺省/手写坏值）一律回退到给定默认值。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _flag(row: dict, key: str) -> bool:
    """把 SQL 的布尔列读成 Python bool；列缺失/不可判定 → ``False``（保守=硬缺口）。"""
    value = row.get(key)
    return value is not None and bool(value)


def load_qfq_catchup_attempts(owner: Any) -> dict[str, dict[str, Any]]:
    """读取 ``data_refresh_state['price_qfq_catchup_attempts']``。

    形如 ``{code: {"raw": ..., "qfq": ..., "date": ..., "n": ...}}``：记录"这只
    股票在 ``date`` 那天以 ``(raw, qfq)`` 这个水位被抓过、且成功落库了 ``n`` 次"。
    读不出 / 格式非法一律返回空字典 —— 没有"已尝试"证据就不许延迟。
    """
    state_key = _QFQ_CATCHUP_ATTEMPTS_KEY
    try:
        raw = owner._read_refresh_state(state_key)
    except Exception:  # noqa: BLE001 - 状态读失败不改变选股语义
        return {}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    attempts: dict[str, dict[str, Any]] = {}
    for code, record in parsed.items():
        if not isinstance(record, dict):
            continue
        raw_day = _day_text(record.get("raw"))
        qfq_day = _day_text(record.get("qfq"))
        try:
            count = int(record.get("n"))
        except (TypeError, ValueError):
            continue
        if not code or raw_day is None or qfq_day is None or count < 1:
            continue
        loaded: dict[str, Any] = {
            "raw": raw_day,
            "qfq": qfq_day,
            "date": _day_text(record.get("date")),
            "n": count,
        }
        # 2026-12-02（reports/202 §2）：尝试时间戳必须原样带回来，否则冷却期判据
        # 永远拿不到 `at` → 一律当作"已过期" → 旧的反退化保护（源侧滞后时不重扫）
        # 直接失效。历史记录没有这个字段：保留为 None（判据侧按"过期"处理）。
        stamp = record.get("at")
        if isinstance(stamp, str) and stamp:
            loaded["at"] = stamp
        attempts[str(code)] = loaded
    return attempts


def _prune_attempts(attempts: dict[str, dict[str, Any]]) -> None:
    """条目超上限时按代码序丢掉超出部分（极端源故障时防状态无限膨胀）。"""
    if len(attempts) <= _QFQ_CATCHUP_ATTEMPTS_LIMIT:
        return
    overflow = len(attempts) - _QFQ_CATCHUP_ATTEMPTS_LIMIT
    for code in sorted(attempts)[:overflow]:
        attempts.pop(code, None)


def _attempt_stamp() -> str:
    """尝试记录的本地时间戳（``YYYY-MM-DDTHH:MM:SS+08:00``）。

    只用于冷却期判定，不参与水位比较；解析失败一律当作"过期"（宁可多试一次）。
    """
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _attempt_age_minutes(record: dict[str, Any]) -> float | None:
    """尝试记录距今多少分钟；无时间戳/解析不了 → ``None``（当作已过期）。"""
    raw = record.get("at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return (datetime.now().astimezone() - datetime.fromisoformat(raw)).total_seconds() / 60.0
    except (TypeError, ValueError):
        return None


def _apply_catchup_attempts(
    attempts: dict[str, dict[str, Any]],
    watermarks: dict[str, tuple[str | None, str | None]],
    day: str,
) -> list[str]:
    """把一批**落库后**的水位记账进 ``attempts``（原地改），返回本次记上的代码。

    语义（与 :func:`mark_qfq_catchup_attempts` 的文档一字不差）：
    同一 ``(raw, qfq)`` + 同一交易日 → ``n+1``；任一水位变化 → 重新从 1 记；
    没落后（qfq 已跟上自己的 raw）或水位判不出 → **不记**。

    记账判据只在这里实现一次：批量落盘的
    :class:`QfqCatchupAttemptTracker` 与单次写库的
    :func:`mark_qfq_catchup_attempts` 都调它，不许出现第二份口径。
    """
    marked: list[str] = []
    for code, (raw_value, qfq_value) in watermarks.items():
        raw_day = _day_text(raw_value)
        qfq_day = _day_text(qfq_value)
        # 没落后（qfq 已跟上自己的 raw）或判不出水位 → 不需要尝试记录。
        if raw_day is None or qfq_day is None or qfq_day >= raw_day:
            continue
        code = str(code)
        stamp = _attempt_stamp()
        record = attempts.get(code)
        if (
            isinstance(record, dict)
            and record.get("raw") == raw_day
            and record.get("qfq") == qfq_day
        ):
            record["n"] = int(record.get("n") or 0) + 1
            # 每次尝试都刷新时间戳：冷却期从**最后一次**尝试算起。
            record["at"] = stamp
        else:
            attempts[code] = {
                "raw": raw_day, "qfq": qfq_day, "date": day, "n": 1, "at": stamp,
            }
        marked.append(code)
    _prune_attempts(attempts)
    return marked


def _write_catchup_attempts(
    owner: Any, attempts: dict[str, dict[str, Any]], *, logger: logging.Logger | None,
) -> bool:
    """把整张尝试记录写成 ``data_refresh_state`` 的一行（一次 SQLite 事务）。

    写失败**不抛**：记账只影响"下一轮能不能延迟"，绝不能炸掉价格步骤本身
    （下轮抓完再记一次即可）。返回是否写成功。
    """
    try:
        owner._write_refresh_state(
            _QFQ_CATCHUP_ATTEMPTS_KEY,
            json.dumps(attempts, ensure_ascii=False, sort_keys=True),
        )
    except Exception as error:  # noqa: BLE001 - 记账失败只影响"能不能延迟"
        if logger is not None:
            logger.warning("写入 qfq 追平尝试记录失败: %s", error)
        return False
    return True


def mark_qfq_catchup_attempts(
    owner: Any,
    watermarks: dict[str, tuple[str | None, str | None]],
    *,
    on_date: str,
) -> int:
    """记一次"本交易日以该 ``(raw, qfq)`` 水位成功落库"的尝试，返回记账只数。

    这是**单次/兜底**入口；流水线里每批落盘走
    :class:`QfqCatchupAttemptTracker`（同一套 :func:`_apply_catchup_attempts`
    口径，只是把"每批一次读+写"降成"内存累积 + 每批一次写"）。

    ``watermarks`` 必须是**落库之后**的水位（抓取失败不写 → 下轮照旧重试）。
    同一 ``(raw, qfq)`` + 同一交易日 → ``n+1``；任一水位变化 → 重新从 1 记
    （水位前进说明源侧已经动过，旧记录的"已尝试满"不再成立）。
    换交易日整表作废 —— 这就是"最迟下个交易日必重试"的落地机制。
    """
    day = _day_text(on_date)
    if day is None or not watermarks:
        return 0
    loaded = load_qfq_catchup_attempts(owner)
    attempts = {
        code: record for code, record in loaded.items() if record.get("date") == day
    }
    marked = len(_apply_catchup_attempts(attempts, watermarks, day))
    if not marked and attempts == loaded:
        return 0
    if not _write_catchup_attempts(owner, attempts, logger=getattr(owner, "logger", None)):
        return 0
    return marked


class QfqCatchupAttemptTracker:
    """把"本交易日以该 ``(raw, qfq)`` 水位成功落库"的记账**跟着批次落盘**。

    为什么不能只在步末写（本模块顶部「记账必须跟着批次落盘」一节）：
    延迟判据读的就是这条记录，而旧实现只在 :func:`_finalize_price_step`
    （整步跑完）写 —— 价格步跑不到终点 → 记录永不落盘 → 永不延迟 →
    下轮又跑满全市场 → 又跑不完，自锁。

    设计约束（本类就是这三条的实现）：

    * **只记成功落库的**：调用方只把 ``_persist_price_batch`` 返回的
      ``updated_codes`` 增量交进来；抓取/落库失败的股票不记账 → 下轮重试。
    * **低频**：状态在内存里累积，**攒够 100 只或过了 15 秒**才写一次
      ``_write_refresh_state``（整张表一个 JSON、一个 SQLite 事务），
      步末/异常收尾再兜底一次 —— 不是每只股票一次，也不是每批必写。
    * **幂等**：同一 (code, 水位, 交易日) 重复落盘只会把 ``n`` 再加一次 ——
      与"抓了一次就记一次"一致；flush 失败不清账，下次 flush 会补写。
    """

    __slots__ = (
        "_attempts", "_clock", "_day", "_dirty", "_flush_seconds", "_flushes",
        "_last_flush_at", "_loaded", "_pending_since_flush", "_recorded_codes",
        "_total_marked",
    )

    def __init__(
        self, *, clock: Callable[[], float], on_date: str | None = None,
    ) -> None:
        # 时钟由调用方注入（与模块内其余计时代码同一口径：不给测试留下
        # "偷偷读真实时钟"的第二条路径）。
        self._clock = clock
        self._attempts: dict[str, dict[str, Any]] = {}
        self._day = _day_text(on_date) or cn_today().strftime("%Y-%m-%d")
        self._loaded = False
        self._dirty = False
        self._total_marked = 0
        self._flushes = 0
        self._flush_seconds = 0.0
        self._pending_since_flush = 0
        self._last_flush_at = clock()
        self._recorded_codes: set[str] = set()

    # ── 只读属性（供报告拼装）────────────────────────────────────────
    @property
    def total_marked(self) -> int:
        """本轮累计记账只数（= 报告里的 ``qfq_catchup_attempts_marked``）。"""
        return self._total_marked

    @property
    def flushes(self) -> int:
        """本轮真正落盘的次数（每批一次 → 用来证明"低频"）。"""
        return self._flushes

    @property
    def flush_seconds(self) -> float:
        """本轮记账落盘的累计耗时（验收"不能让价格步变慢"的实测口径）。"""
        return self._flush_seconds

    @property
    def recorded_codes(self) -> set[str]:
        """本轮已记账的代码（步末兜底只补差集，避免同一只重复记）。"""
        return self._recorded_codes

    def _ensure_loaded(self, owner: Any) -> None:
        if self._loaded:
            return
        loaded = load_qfq_catchup_attempts(owner)
        # 换交易日整表作废：只保留今天的，其余不带进本轮写回。
        self._attempts = {
            code: record for code, record in loaded.items()
            if record.get("date") == self._day
        }
        self._loaded = True

    def record(
        self,
        owner: Any,
        watermarks: dict[str, tuple[str | None, str | None]],
        *,
        logger: logging.Logger | None = None,
    ) -> int:
        """把一批落库后水位记入内存（**不写盘**），返回本批记上的只数。"""
        if not watermarks:
            return 0
        self._ensure_loaded(owner)
        marked = _apply_catchup_attempts(self._attempts, watermarks, self._day)
        if not marked:
            return 0
        self._recorded_codes.update(marked)
        self._total_marked += len(marked)
        self._pending_since_flush += len(marked)
        self._dirty = True
        if logger is not None:
            logger.debug("qfq 追平尝试已记账 %d 只（累计 %d）", len(marked), self._total_marked)
        return len(marked)

    def flush(self, owner: Any, *, logger: logging.Logger | None = None) -> bool:
        """把内存里的整理结果落一次盘（无变化则**不写**，天然幂等）。"""
        if not self._dirty:
            return False
        started = self._clock()
        written = _write_catchup_attempts(owner, self._attempts, logger=logger)
        self._flush_seconds += self._clock() - started
        if not written:
            return False
        self._dirty = False
        self._flushes += 1
        self._pending_since_flush = 0
        self._last_flush_at = self._clock()
        return True

    def flush_if_due(self, owner: Any, *, logger: logging.Logger | None = None) -> bool:
        """攒够 ``_QFQ_CATCHUP_FLUSH_STOCKS`` 只、或距上次落盘超过
        ``_QFQ_CATCHUP_FLUSH_SECONDS`` 秒，才真的写一次（低频但不丢太多）。"""
        if not self._dirty:
            return False
        if self._pending_since_flush < _QFQ_CATCHUP_FLUSH_STOCKS and (
            self._clock() - self._last_flush_at < _QFQ_CATCHUP_FLUSH_SECONDS
        ):
            return False
        return self.flush(owner, logger=logger)

    def mark_and_flush(
        self,
        owner: Any,
        watermarks: dict[str, tuple[str | None, str | None]],
        *,
        logger: logging.Logger | None = None,
    ) -> int:
        """记账 + 按阈值/时间兜底落盘（每个落盘批次调用一次）。"""
        marked = self.record(owner, watermarks, logger=logger)
        if marked:
            self.flush_if_due(owner, logger=logger)
        return marked


def raw_bars_beyond_qfq(
    owner: Any, codes: Any, *, logger: logging.Logger,
) -> dict[str, int]:
    """每只股票**自己的** raw K 线里排在它 qfq 最新日之后的根数（= gap）。

    用该股自己的 raw 序列计数，天然跳过停牌与节假日（不按日历天算）。
    没有 qfq 行 / 查不出结果的股票**不在**返回字典里：调用方按"判不出 → 不延迟"。
    """
    requested = [str(code) for code in dict.fromkeys(codes) if code]
    if not requested:
        return {}
    try:
        rows = owner.duck.read_query(
            """WITH target AS (
                   SELECT unnest(?::VARCHAR[]) AS stock_code
               ), qfq AS (
                   SELECT price.stock_code, MAX(price.trade_date) AS latest_qfq
                   FROM price_daily_qfq price
                   JOIN target ON target.stock_code = price.stock_code
                   GROUP BY price.stock_code
               )
               SELECT price.stock_code AS stock_code,
                      COUNT(*) AS bars_beyond
               FROM price_daily_raw price
               JOIN qfq ON qfq.stock_code = price.stock_code
               WHERE price.trade_date > qfq.latest_qfq
               GROUP BY price.stock_code""",
            [requested],
        )
    except Exception as error:  # noqa: BLE001 - 判不出 gap 时调用方按"不延迟"处理
        logger.warning("统计 qfq 落后自己 raw 的 K 线根数失败（本轮不延迟）: %s", error)
        return {}
    gaps: dict[str, int] = {}
    for row in rows:
        try:
            gaps[str(row["stock_code"])] = int(row["bars_beyond"])
        except (KeyError, TypeError, ValueError):
            continue
    return gaps


def qfq_raw_watermarks(
    owner: Any, codes: Any, *, logger: logging.Logger,
) -> dict[str, tuple[str | None, str | None]]:
    """读取一批股票**落库后**的 ``(raw 最新日, qfq 最新日)``（尝试记录的入参）。"""
    requested = [str(code) for code in dict.fromkeys(codes) if code]
    if not requested:
        return {}
    try:
        rows = owner.duck.read_query(
            """WITH target AS (
                   SELECT unnest(?::VARCHAR[]) AS stock_code
               ), raw AS (
                   SELECT price.stock_code, MAX(price.trade_date) AS latest_raw
                   FROM price_daily_raw price
                   JOIN target ON target.stock_code = price.stock_code
                   GROUP BY price.stock_code
               ), qfq AS (
                   SELECT price.stock_code, MAX(price.trade_date) AS latest_qfq
                   FROM price_daily_qfq price
                   JOIN target ON target.stock_code = price.stock_code
                   GROUP BY price.stock_code
               )
               SELECT target.stock_code AS stock_code,
                      CAST(raw.latest_raw AS VARCHAR) AS latest_raw,
                      CAST(qfq.latest_qfq AS VARCHAR) AS latest_qfq
               FROM target
               LEFT JOIN raw ON raw.stock_code = target.stock_code
               LEFT JOIN qfq ON qfq.stock_code = target.stock_code""",
            [requested],
        )
    except Exception as error:  # noqa: BLE001 - 读不出水位 = 不记尝试（下轮照旧重试）
        logger.warning("读取落库后 raw/qfq 水位失败（本轮不记追平尝试）: %s", error)
        return {}
    return {
        str(row["stock_code"]): (
            _day_text(row.get("latest_raw")), _day_text(row.get("latest_qfq")),
        )
        for row in rows
    }


def qfq_lag_summary(
    owner: Any, target_codes: list[str], target_date: str, *, logger: logging.Logger,
) -> dict[str, Any]:
    """Count target stocks whose local qfq history still ends before **own raw**.

    2026-11-13 P1（1）：生产 job 207 收尾 0 失败、却只有 959/5,572 只 qfq
    到达当日（raw 已到 11-13）。因为 raw/qfq 是成对抓取的，两侧都可能
    "成功但只到前一天"（源侧 qfq 滞后），步骤只按 fail_count 判定就会
    报 success，下一轮又把 4,613 只重新选中，形成"每轮补 qfq"的稳态。

    2026-11-20 P0（速度退化复盘，reports/151）：判据原先比的是**日历目标日**
    （``MAX(qfq.trade_date) < target_date``），把「源侧今天整市场都还没发」
    与「这只股票的复权序列没跟上自己的日线」混成一件事。两者必须分开：

    * ``qfq_lag_*``（本函数的降级判据）= **qfq 落后自己的 raw**。这才是
      "复权序列没跟上"的定义，也是 job 207 事故的真正形态（raw 已到
      11-13、qfq 停在 11-12）。raw 尚未到达 target 时它不会误报。
    * ``raw_lag_count`` / ``qfq_below_target_count`` = 相对日历目标日的
      **源侧**水位，只做可观测性，不参与降级（否则"源侧还没发"整市场
      97% 命中 → 每轮 partial(qfq_lagged) 假红）。

    NULL qfq 与 NULL raw（连一行都没有）同样计入滞后，保持"缺数据必须
    可见"的保守方向：本改动只去掉"raw 也没到却怪 qfq"的误判，不放宽
    任何真实缺口。
    """
    codes = [str(code) for code in dict.fromkeys(target_codes) if code]
    if not codes:
        return {
            "qfq_lag_count": 0, "qfq_lag_ratio": 0.0, "qfq_lag_codes": [],
            "raw_lag_count": 0, "qfq_below_target_count": 0,
        }
    try:
        rows = owner.duck.read_query(
            """WITH target AS (
                   SELECT unnest(?::VARCHAR[]) AS stock_code
               ), raw AS (
                   SELECT price.stock_code, MAX(price.trade_date) AS latest_raw
                   FROM price_daily_raw price
                   JOIN target ON target.stock_code = price.stock_code
                   GROUP BY price.stock_code
               ), qfq AS (
                   SELECT price.stock_code, MAX(price.trade_date) AS latest_qfq
                   FROM price_daily_qfq price
                   JOIN target ON target.stock_code = price.stock_code
                   GROUP BY price.stock_code
               )
               SELECT target.stock_code AS stock_code,
                      CAST(raw.latest_raw AS VARCHAR) AS latest_raw,
                      CAST(qfq.latest_qfq AS VARCHAR) AS latest_qfq
               FROM target
               LEFT JOIN raw ON raw.stock_code = target.stock_code
               LEFT JOIN qfq ON qfq.stock_code = target.stock_code
               ORDER BY target.stock_code""",
            [codes],
        )
    except Exception as error:
        logger.warning("统计 qfq 滞后失败（不改变步骤状态）: %s", error)
        return {
            "qfq_lag_count": 0,
            "qfq_lag_ratio": 0.0,
            "qfq_lag_codes": [],
            "qfq_lag_error": str(error),
        }
    lag_codes: list[str] = []
    # 源侧 raw 未到目标日的具体代码（2026-11：只打只数时无法判断是哪几只，
    # 实测 600381 *ST春天 / 603398 *ST沐邦 属正常停牌，日志得能自证）。
    raw_lag_codes: list[str] = []
    raw_lag = 0
    qfq_below_target = 0
    for row in rows:
        code = str(row["stock_code"])
        latest_raw = None if row.get("latest_raw") is None else str(row["latest_raw"])[:10]
        latest_qfq = None if row.get("latest_qfq") is None else str(row["latest_qfq"])[:10]
        # 真滞后：qfq 缺行，或与自己的 raw 相比没跟上。
        if latest_qfq is None or latest_raw is None or latest_qfq < latest_raw:
            lag_codes.append(code)
        if latest_raw is None or latest_raw < target_date:
            raw_lag += 1
            raw_lag_codes.append(code)
        if latest_qfq is None or latest_qfq < target_date:
            qfq_below_target += 1
    return {
        "qfq_lag_count": len(lag_codes),
        "qfq_lag_ratio": round(len(lag_codes) / len(codes), 4),
        "qfq_lag_codes": lag_codes[:20],
        # 源侧水位（可观测性，不参与降级）
        "raw_lag_count": raw_lag,
        "qfq_below_target_count": qfq_below_target,
        "raw_lag_codes": raw_lag_codes[:10],
    }


def qfq_watermarks(
    owner: Any, codes: Iterable[str], *, logger: logging.Logger,
) -> dict[str, str | None]:
    """读取一批股票**落库后**的 qfq 最新日（technical_pending 的水位）。

    与 `_qfq_lag_watermarks` 的区别：这里不比较 raw，只回答"这只股票
    当前 qfq 写到哪一天"，供 `_mark_technical_pending` 做同水位去重。
    """
    requested = [str(code) for code in dict.fromkeys(codes) if code]
    if not requested:
        return {}
    try:
        rows = owner.duck.read_query(
            """SELECT stock_code, CAST(MAX(trade_date) AS VARCHAR) AS latest_qfq
               FROM price_daily_qfq
               WHERE stock_code IN (SELECT unnest(?::VARCHAR[]))
               GROUP BY stock_code""",
            [requested],
        )
    except Exception as error:  # noqa: BLE001 - 水位探针失败不改变价格步骤状态
        logger.warning("读取 qfq 水位失败（technical_pending 不写入）: %s", error)
        return {}
    found = {
        str(row["stock_code"]): (
            None if row.get("latest_qfq") is None else str(row["latest_qfq"])[:10]
        )
        for row in rows
    }
    # 没有 qfq 行的股票也入列（水位 None），确保下一轮会尝试重算。
    return {code: found.get(code) for code in requested}


def qfq_lag_watermarks(
    owner: Any, target_codes: Iterable[str], *, logger: logging.Logger,
) -> dict[str, str | None]:
    """列出 **qfq 最新日 < raw 最新日** 的股票及其 qfq 水位（NULL 也算滞后）。

    与 `_qfq_lag_summary` 的区别：那个比的是"目标交易日"，这里比的是
    "同一只股票自己的 raw 最新日"。前者用于把价格步骤降级 partial（源侧
    整体滞后），后者用于判定"这只股票的复权序列没跟上自己的日线"，
    因为技术指标只读 qfq —— raw 到没到齐与指标可信与否是两件事。
    """
    codes = [str(code) for code in dict.fromkeys(target_codes) if code]
    if not codes:
        return {}
    try:
        rows = owner.duck.read_query(
            """WITH target AS (
                   SELECT unnest(?::VARCHAR[]) AS stock_code
               ), raw AS (
                   SELECT price.stock_code, MAX(price.trade_date) AS latest_raw
                   FROM price_daily_raw price
                   JOIN target ON target.stock_code = price.stock_code
                   GROUP BY price.stock_code
               ), qfq AS (
                   SELECT price.stock_code, MAX(price.trade_date) AS latest_qfq
                   FROM price_daily_qfq price
                   JOIN target ON target.stock_code = price.stock_code
                   GROUP BY price.stock_code
               )
               SELECT raw.stock_code AS stock_code,
                      CAST(qfq.latest_qfq AS VARCHAR) AS latest_qfq
               FROM raw
               LEFT JOIN qfq ON qfq.stock_code = raw.stock_code
               WHERE qfq.latest_qfq IS NULL OR qfq.latest_qfq < raw.latest_raw
               ORDER BY raw.stock_code""",
            [codes],
        )
    except Exception as error:  # noqa: BLE001 - 探针失败不改变价格步骤状态
        logger.warning("统计 qfq 相对 raw 滞后失败（不写待重算名单）: %s", error)
        return {}
    return {
        str(row["stock_code"]): (
            None if row.get("latest_qfq") is None else str(row["latest_qfq"])[:10]
        )
        for row in rows
    }


def defer_qfq_source_lag(
    owner: Any,
    candidates: dict[str, tuple[str, str]],
    *,
    logger: logging.Logger,
    stats: dict[str, int] | None = None,
) -> set[str]:
    """裁决："``qfq < raw`` 的候选里，本轮哪些可以**跳过**"。

    只返回**同时**满足下列三条的代码（缺一条就照旧重选）：

    * ``1 ≤ gap < price_qfq_lag_bars`` —— 只差源侧发布节奏那一根；
    * 尝试记录的水位 ``(raw, qfq)`` 与**当前**水位逐字相等 —— 水位一动记录作废；
    * 记录的 ``date`` 就是**今天**且 ``n ≥ price_qfq_catchup_max_attempts``。

    gap ≥ ``price_qfq_lag_bars``（真滞后）在这里直接跳过判断 → 无条件重选；
    gap 查不到（``None``）同样不延迟。

    ``stats``（可选，原地累加）：把"**为什么没延迟**"逐条计数写进去 ——
    ``gap_unknown`` / ``gap_real_lag`` / ``record_missing`` /
    ``watermark_mismatch`` / ``date_mismatch`` / ``attempts_below_cap`` /
    ``deferred``。裁决失效时，光有 ``deferred=0`` 看不出卡在哪一环。
    """
    if not candidates:
        return set()
    reason_counts = stats if stats is not None else {}

    def bump(reason: str) -> None:
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

    lag_bars = _positive_int(
        getattr(owner, "price_qfq_lag_bars", None), _QFQ_LAG_BARS_DEFAULT,
    )
    cooldown_minutes = _positive_float(
        getattr(owner, "price_qfq_catchup_cooldown_minutes", None),
        _QFQ_CATCHUP_COOLDOWN_MINUTES_DEFAULT,
    )
    max_attempts = _positive_int(
        getattr(owner, "price_qfq_catchup_max_attempts", None),
        _QFQ_CATCHUP_MAX_ATTEMPTS_DEFAULT,
    )
    gaps = raw_bars_beyond_qfq(owner, candidates, logger=logger)
    attempts = load_qfq_catchup_attempts(owner)
    today = cn_today().strftime("%Y-%m-%d")
    deferred: set[str] = set()
    for code, (raw_day, qfq_day) in candidates.items():
        gap = gaps.get(code)
        if gap is None:
            bump("gap_unknown")
            continue
        if gap < 1 or gap >= lag_bars:
            # gap ≥ lag_bars = 真滞后（不是源侧发布节奏）；gap < 1 = 判不出落后。
            bump("gap_real_lag")
            continue
        record = attempts.get(code)
        if not isinstance(record, dict):
            bump("record_missing")
            continue
        if record.get("raw") != raw_day or record.get("qfq") != qfq_day:
            bump("watermark_mismatch")
            continue
        if record.get("date") != today:
            bump("date_mismatch")
            continue
        try:
            count = int(record.get("n") or 0)
        except (TypeError, ValueError):
            bump("attempts_below_cap")
            continue
        if count < max_attempts:
            bump("attempts_below_cap")
            continue
        # 冷却期：配额用完但还没过冷却 → 继续延迟；过了 → 再试一次
        # （源侧一旦发布，最多一个冷却期内就能抓到，见 reports/202 §2）。
        age = _attempt_age_minutes(record)
        if age is not None and age < cooldown_minutes:
            deferred.add(code)
            bump("deferred")
            continue
        bump("cooldown_expired")
    return deferred


def _split_qfq_scope_rows(
    owner: Any,
    rows: list[dict],
    *,
    pending_set: set[str],
    target_date: str,
    logger: logging.Logger,
    reasons: dict[str, int] | None = None,
) -> tuple[list[dict], list[str]]:
    """把选股结果切成"本轮要抓"与"源侧滞后、本轮延迟"两半（顺序保持不变）。

    硬缺口（``raw``/``qfq`` 为 NULL、``raw < target``、两个血缘缺失、在
    ``qfq_refetch_pending`` 里）**一个都不许进延迟集合**：这里的判据与选股 SQL
    的 WHERE 逐条对应（血缘标志由同一条 SQL 的 SELECT 列给出），任何一项判不出
    都按硬缺口处理（方向 = 多扫一轮，不是漏更新）。

    ``reasons``（可选，原地累加）：入选原因/未延迟原因的逐条计数，供报告回答
    "这轮为什么延迟了 N 只（或为什么一只都没延迟）"。
    """
    counts = reasons if reasons is not None else {}
    if not rows:
        return list(rows), []
    hard_gap_count = 0
    candidates: dict[str, tuple[str, str]] = {}
    for row in rows:
        code = str(row["stock_code"])
        raw_day = _day_text(row.get("latest_raw_date"))
        qfq_day = _day_text(row.get("latest_qfq_date"))
        hard_gap = (
            raw_day is None
            or qfq_day is None
            or raw_day < target_date
            or not _flag(row, "raw_lineaged")
            or not _flag(row, "qfq_lineaged")
            or code in pending_set
        )
        if hard_gap:
            hard_gap_count += 1
        else:
            candidates[code] = (raw_day, qfq_day)
    if hard_gap_count:
        counts["hard_gap"] = counts.get("hard_gap", 0) + hard_gap_count
    deferred = defer_qfq_source_lag(owner, candidates, logger=logger, stats=counts)
    if not deferred:
        return list(rows), []
    logger.warning(
        "[增量] 源侧 qfq 滞后：%d/%d 只与自己的 raw 只差不到 %s 根且本交易日已尝试满"
        " → 本轮跳过（不算失败、不降级 partial）: %s",
        len(deferred),
        len(rows),
        getattr(owner, "price_qfq_lag_bars", _QFQ_LAG_BARS_DEFAULT),
        ", ".join(sorted(deferred)[:20]),
    )
    kept = [row for row in rows if str(row["stock_code"]) not in deferred]
    return kept, sorted(deferred)


def _price_phase_entry_line(
    owner: Any, *, target_date: str, latest_local: str | None,
) -> str:
    """价格阶段**第一行**：把"为什么跑"按增量检查的原话打出来。

    2026-12-10 P0：`增量检查完成: needs_update=False, new_trading_days=0` 之后
    只打一行 `[增量] 检查需要价格更新的股票...`，然后 **38 分钟没有任何输出**，
    事后无法从日志判断这一轮为什么在抓。检查报告由
    `flow.run_incremental_update_flow` 挂在 `owner._incremental_check_report`
    （唯一来源，不在价格阶段重算判据）。
    """
    report = getattr(owner, "_incremental_check_report", None)
    if not isinstance(report, dict):
        return (
            f"[增量] 检查需要价格更新的股票...（无增量检查报告；"
            f"目标交易日 {target_date}，本地最新 {latest_local}）"
        )
    coverage = report.get("price_coverage") or {}
    coverage_text = "覆盖率=不可用"
    if coverage:
        coverage_text = (
            f"覆盖率 raw={float(coverage.get('raw_ratio') or 0) * 100:.1f}%"
            f"/qfq={float(coverage.get('qfq_ratio') or 0) * 100:.1f}%"
        )
    return (
        f"[增量] 检查需要价格更新的股票...（增量检查: "
        f"needs_update={report.get('needs_update')}, "
        f"new_trading_days={len(report.get('new_trading_days') or [])}, "
        f"retry_tasks={len(report.get('retry_tasks') or [])}, "
        f"目标交易日 {target_date} {coverage_text}，本地最新 {latest_local}）"
    )


def _warn_check_scope_mismatch(
    owner: Any,
    *,
    logger: logging.Logger,
    target_date: str,
    latest_local: str | None,
    selected: int,
) -> None:
    """检查结论与实际抓取范围不一致 → WARNING（2026-12-10 P0 的第 4 条要求）。

    两种形态都必须留痕，否则又会回到"日志说不用更、实际抓了 5,577 只"：

    * 检查报 ``needs_update=False``，但价格阶段目标日 > 本地水位且选出了股票；
    * 检查报有新交易日，但价格阶段一只都没选出来（矛盾）。
    """
    report = getattr(owner, "_incremental_check_report", None)
    if not isinstance(report, dict):
        return
    local = str(latest_local)[:10] if latest_local else ""
    target = str(target_date or "")[:10]
    reported_target = str(report.get("target_trade_date") or "")[:10]
    needs = bool(report.get("needs_update"))
    days = len(report.get("new_trading_days") or [])
    if reported_target and target and reported_target != target:
        logger.warning(
            "[增量] 判定口径不一致: 增量检查目标交易日 %s != 价格阶段目标交易日 %s"
            "（以缺数据为准，本轮照抓）",
            reported_target, target,
        )
    if selected and local and target and local < target and not (needs or days):
        logger.warning(
            "[增量] 判定与实际抓取范围不一致: 增量检查 needs_update=%s,"
            "new_trading_days=%d，但本地最新 %s < 目标交易日 %s，本轮仍抓取 %d 只"
            " → 以缺数据为准",
            needs, days, local, target, selected,
        )
    elif days and not selected:
        logger.warning(
            "[增量] 判定与实际抓取范围不一致: 增量检查 new_trading_days=%d，"
            "但价格阶段一只都没选出来（目标交易日 %s，本地最新 %s）",
            days, target, local or "无",
        )


def _plan_price_scope(
    owner: Any,
    max_stocks: int,
    *,
    logger: logging.Logger,
    qfq_only: bool = False,
) -> PriceScope | dict:
    """选出本轮要更新的股票，并算出窗口 / 除权重拉集合 / 整段重拉开关。

    返回值要么是 :class:`PriceScope`，要么是搬移前就存在的那两个
    `skipped` 早退报告（`no_stock_meta` / `prices_up_to_date`）——早退语义
    一字未改，由调用方原样返回。
    """
    latest_local = owner._get_latest_local_price_date()
    today = cn_today().strftime("%Y-%m-%d")
    target_date = owner._latest_expected_trading_date(today)
    logger.info(_price_phase_entry_line(
        owner, target_date=target_date, latest_local=latest_local,
    ))

    # 2026-11-13 P0（B）：待重拉 qfq 的股票必须强制进入本轮目标集，
    # 否则它们"价格已最新"就不会被选中，xdxr_codes 也就无从生效。
    pending_qfq_codes = owner._load_qfq_refetch_pending()
    pending_set = set(pending_qfq_codes)
    pending_filter = ""
    query_params: list[Any] = [target_date]
    if pending_qfq_codes:
        pending_slots = ", ".join("?" for _ in pending_qfq_codes)
        pending_filter = f" OR stock.stock_code IN ({pending_slots})"
        query_params.extend(pending_qfq_codes)
        logger.warning(
            "[增量] %d 只股票在 qfq 待重拉集合中（新写入除权事件），本轮强制全历史重拉: %s",
            len(pending_qfq_codes), ", ".join(pending_qfq_codes[:20]),
        )

    # 按股票自己的最新日期选择缺口，不能用全库 MAX 代表全部股票。
    # 每只成功股票立即提交，进程中断后下一轮可从剩余缺口继续。
    #
    # 2026-11-20（reports/151 §1）：``qfq < target`` 改成 ``qfq < raw``（候选）。
    # 前者在"当晚 raw 已发、qfq 未发"的几小时里对全市场恒真 → 每轮重选 5400+ 只。
    # 硬缺口的四个子句（raw/qfq 为 NULL、raw < target、两个血缘 NOT EXISTS）
    # 一字未改；候选的最终去留由 `_split_qfq_scope_rows` 裁决，判定"硬缺口"所需的
    # 血缘标志由同一条 SQL 的 SELECT 列（raw_lineaged / qfq_lineaged）给出。
    try:
        stocks = owner.duck.read_query(
            f"""SELECT stock.stock_code, stock.exchange,
                          raw.latest_raw_date, qfq.latest_qfq_date,
                          EXISTS (
                              SELECT 1 FROM source_audit audit
                              JOIN fetch_batch batch ON batch.batch_id = audit.fetch_batch_id
                              WHERE audit.stock_code = stock.stock_code
                                AND audit.field_name = 'latest_close'
                                AND audit.report_date = raw.latest_raw_date
                                AND batch.data_type = 'price_daily_raw'
                          ) AS raw_lineaged,
                          EXISTS (
                              SELECT 1 FROM source_audit audit
                              JOIN fetch_batch batch ON batch.batch_id = audit.fetch_batch_id
                              WHERE audit.stock_code = stock.stock_code
                                AND audit.field_name = 'latest_close'
                                AND audit.report_date = qfq.latest_qfq_date
                                AND batch.data_type = 'price_daily_qfq'
                          ) AS qfq_lineaged
                   FROM stock_meta stock
                   LEFT JOIN (
                     SELECT stock_code, MAX(trade_date) AS latest_raw_date
                     FROM price_daily_raw GROUP BY stock_code
                   ) raw ON raw.stock_code = stock.stock_code
                   LEFT JOIN (
                     SELECT stock_code, MAX(trade_date) AS latest_qfq_date
                     FROM price_daily_qfq GROUP BY stock_code
                   ) qfq ON qfq.stock_code = stock.stock_code
                   WHERE stock.is_listed IS TRUE AND COALESCE(stock.is_suspended, FALSE) IS FALSE
                      AND (raw.latest_raw_date IS NULL OR qfq.latest_qfq_date IS NULL
                           OR raw.latest_raw_date < ?
                           OR qfq.latest_qfq_date < raw.latest_raw_date
                           OR NOT EXISTS (
                               SELECT 1 FROM source_audit audit
                               JOIN fetch_batch batch ON batch.batch_id = audit.fetch_batch_id
                               WHERE audit.stock_code = stock.stock_code
                                 AND audit.field_name = 'latest_close'
                                 AND audit.report_date = raw.latest_raw_date
                                 AND batch.data_type = 'price_daily_raw'
                           )
                           OR NOT EXISTS (
                               SELECT 1 FROM source_audit audit
                               JOIN fetch_batch batch ON batch.batch_id = audit.fetch_batch_id
                               WHERE audit.stock_code = stock.stock_code
                                 AND audit.field_name = 'latest_close'
                                 AND audit.report_date = qfq.latest_qfq_date
                                 AND batch.data_type = 'price_daily_qfq'
                           ){pending_filter})
                   ORDER BY stock.stock_code""",
            query_params,
        )
    except Exception:
        return {"status": "skipped", "reason": "no_stock_meta"}

    if not stocks:
        logger.info("[增量] 所有非停牌股票价格已是最新，无需更新")
        return {"status": "skipped", "reason": "prices_up_to_date"}

    # 候选 + 裁决：硬缺口全部留下，``qfq < raw`` 里"只差源侧那一根且已尝试满"的
    # 才本轮跳过（不算失败、不降级 partial、不写待重算名单）。
    defer_reasons: dict[str, int] = {}
    target_stocks, deferred_codes = _split_qfq_scope_rows(
        owner, stocks,
        pending_set=pending_set,
        target_date=target_date,
        logger=logger,
        reasons=defer_reasons,
    )
    if not target_stocks:
        logger.info(
            "[增量] 所有非停牌股票价格已是最新，无需更新（其中 %d 只源侧 qfq 滞后，"
            "本交易日已尝试满，本轮不重扫）",
            len(deferred_codes),
        )
        # 全部被延迟时这是**唯一**一条能看见裁决结果的路径：早退报告必须带上
        # 延迟只数与逐条原因，否则"源侧 qfq 滞后"在生产里永远是隐形的
        # （reports/151 §1 的死循环就是这么藏了三天）。
        return {
            "status": "skipped",
            "reason": "prices_up_to_date",
            "deferred_qfq_source_lag_count": len(deferred_codes),
            "deferred_qfq_source_lag_codes": deferred_codes[:20],
            "qfq_catchup_defer_reasons": defer_reasons,
        }

    try:
        priority_codes = {
            row["stock_code"]
            for row in owner.sqlite.query("SELECT DISTINCT stock_code FROM watchlist")
        }
    except Exception as error:
        priority_codes = set()
        logger.warning("读取研究优先名单失败，保持代码顺序: %s", error)
    if priority_codes or pending_set:
        # 待重拉 qfq = 复权因子已过期（正确性），必须排在研究名单之前。
        target_stocks = sorted(
            target_stocks,
            key=lambda stock: (
                stock["stock_code"] not in pending_set,
                stock["stock_code"] not in priority_codes,
                stock["stock_code"],
            ),
        )
    if max_stocks > 0:
        # C10修复(报告41): 取前 N 只必须稳定排序（ORDER BY stock_code），
        # 否则每次运行取到的子集随机漂移
        target_stocks = target_stocks[:max_stocks]

    fallback_start = latest_local or (cn_today() - timedelta(days=30)).strftime("%Y-%m-%d")
    end_date = target_date
    _warn_check_scope_mismatch(
        owner, logger=logger, target_date=target_date,
        latest_local=latest_local, selected=len(target_stocks),
    )

    # 增量窗口内发生除权除息的股票：qfq 需要全历史重拉。
    # 2026-11-12 P0：窗口按**每只股票自己**的本地最新 raw/qfq 计算。
    # 旧实现取全市场 min(target_dates)，一只 qfq 停在旧日期的股票就
    # 会把全体窗口拉回数年前——除权窗口越退越早、xdxr_full_refetch
    # 32 → 293、价格步骤 143.5 分钟的根因之一。
    stock_windows = {
        str(stock["stock_code"]): owner._local_price_window_start(
            stock, fallback_start,
        )
        for stock in target_stocks
    }
    xdxr_codes = owner._get_xdxr_codes_since(
        fallback_start, stock_windows=stock_windows,
    )
    # 2026-11-13 P0（B）：新写入除权事件的股票无条件全历史重拉 qfq，
    # 不参与任何日期比较（覆盖"事件晚于价格推进"的死角）。
    pending_in_targets = pending_set & {str(stock["stock_code"]) for stock in target_stocks}
    if pending_in_targets:
        xdxr_codes |= pending_in_targets
        logger.warning(
            "[增量] %d 只股票因新写入除权事件强制全历史重拉 qfq: %s",
            len(pending_in_targets), ", ".join(sorted(pending_in_targets)[:20]),
        )
    if xdxr_codes:
        logger.info(f"[增量] {len(xdxr_codes)} 只股票在各自窗口内发生除权除息，qfq 将全历史重拉")

    # 本地数据陈旧时默认仍走增量：从本地最新日期补缺口即可覆盖全部缺失
    # 交易日。整段重拉只作为显式数据修复手段（price_full_refetch_on_stale），
    # 因为它会把每股数千行历史 DELETE+INSERT 回 17M 行主表，实测单股 10s+，
    # 全市场追赶一次要十几小时（2026-10-20 诊断，依据 S4）。
    raw_full_refetch = False
    if owner.price_full_refetch_on_stale and latest_local:
        try:
            latest_date = datetime.strptime(latest_local, "%Y-%m-%d").date()
            gap_days = (cn_today() - latest_date).days
            raw_full_refetch = gap_days > owner.incremental_window_days
        except ValueError:
            raw_full_refetch = False
    if raw_full_refetch:
        logger.info(f"[增量] 本地价格陈旧超过 {owner.incremental_window_days} 天，raw 整段重拉")
    elif latest_local:
        logger.info(f"[增量] 本地价格截至 {latest_local}，从该日期增量补缺口（不整段重拉）")
    # 2026-12-08 复审 P1-7：`price_full_refetch_on_stale` 是**数据修复**开关，
    # 它对"整段替换"的语义必须两侧同开。qfq-only 轮只允许关掉 **raw** 那一半
    # （本轮不写 raw 的 DELETE+INSERT），qfq 侧照旧全历史重拉 —— 否则除权股的
    # 复权序列会被降级成 upsert 合并（旧因子行留在表里 → MA/RSI 全错）。
    qfq_full_refetch = raw_full_refetch
    if qfq_only and raw_full_refetch:
        # qfq-only 轮**不整段替换 raw**（raw 仍按缺口增量补，见 `fetch_one`），
        # 所以 raw 侧的 DELETE+INSERT 守卫必须关掉；qfq 侧保持不变。
        raw_full_refetch = False
        logger.info(
            "[增量] qfq-only 轮：raw 整段重拉关闭（本轮不整段替换 raw），"
            "qfq 全历史替换**保留**（除权/数据修复照走 DELETE+INSERT）"
        )

    return PriceScope(
        target_stocks=target_stocks,
        priority_codes=priority_codes,
        pending_qfq_codes=pending_qfq_codes,
        pending_set=pending_set,
        pending_in_targets=pending_in_targets,
        target_date=target_date,
        fallback_start=fallback_start,
        end_date=end_date,
        xdxr_codes=xdxr_codes,
        raw_full_refetch=raw_full_refetch,
        qfq_full_refetch=qfq_full_refetch,
        deferred_codes=deferred_codes,
        defer_reasons=defer_reasons,
        qfq_only=qfq_only,
    )


def _format_price_progress(
    *,
    done: int,
    total: int,
    failed: int,
    concurrency: int,
    elapsed: float,
) -> str:
    """价格抓取进度行（纯函数，无副作用 → 可直接断言）。

    骨架（下游按这串 grep，改字段就断了值守排查）::

        [增量] 价格进度: 完成 1200/5577 (21.5%)，失败 0，并发 12，已用 95s，预计剩余 340s

    2026-12-10 P0：价格阶段 38 分钟**零输出**（17:42:59 → 18:20:43），
    事后只能看"价格更新完成"一行。触发条件见 `_run_price_pipeline`：
    每完成 ``price_progress_log_every`` 只、或距上次一行超过
    ``price_progress_log_seconds``（默认 60s）、或最后一只完成时必定打一行。
    """
    done = max(0, int(done))
    total = max(0, int(total))
    percent = (done / total * 100) if total else 100.0
    remaining = total - done
    eta = int(elapsed / done * remaining) if done and remaining > 0 else 0
    return (
        f"[增量] 价格进度: 完成 {done}/{total} ({percent:.1f}%)，失败 {int(failed)}，"
        f"并发 {int(concurrency)}，已用 {int(elapsed)}s，预计剩余 {eta}s"
    )


def _run_price_pipeline(
    owner: Any,
    scope: PriceScope,
    *,
    logger: logging.Logger,
    source_error_kind: Callable[[Any], str],
    clock: Callable[[], float],
    detail_cb: Callable[[str, dict[str, Any]], None] | None,
) -> PricePipelineOutcome:
    """跑完"抓取 → 攒批 → 落盘"整条流水线，返回计数与验收证据。

    两个线程池、连续流水线深度、自适应并发升降、`_PriceReplaceBuffer` 的
    落盘时机与 `finally` 排空全部保持搬移前原样；异常（例如 `detail_cb`
    主动抛错）在排空并 `shutdown` 之后照原样向上抛。
    """
    success_count = 0
    fail_count = 0
    updated_codes: list[str] = []
    # 2026-12-08：因 raw 已到目标日（或 qfq-only 轮）而**没发** raw 请求的股票数。
    # 只做统计与报告（本轮省掉多少次 raw 请求），不参与任何业务判据。
    raw_skipped_count = 0
    # 2026-11-12 P1：失败代码必须可追溯（旧实现只有汇总行，DB/日志都查不到）。
    failed_codes: list[str] = []
    completed: list[int] = [0]
    concurrency = max(1, int(owner.price_fetch_concurrency))
    max_concurrency = max(concurrency, int(owner.price_fetch_max_concurrency))
    concurrency_step = max(1, int(owner.price_fetch_concurrency_step))
    scale_up_seconds = max(1, int(owner.price_fetch_scale_up_seconds))
    fetch_timeout = max(1, int(owner.price_fetch_timeout_seconds))
    batch_size = max(1, int(owner.price_fetch_batch_size))
    # 全历史替换的攒批缓冲（硬上限：只数 / 行数 / 存活秒数，见 _PriceReplaceBuffer）。
    # ``clock`` 由调用方注入 = ``update.time.monotonic``，与搬移前那个兼容壳
    # （``_PriceReplaceBuffer`` 内 ``lambda: time.monotonic()``）时钟源完全一致。
    write_buffer = PriceReplaceBuffer(
        max_stocks=owner._PRICE_WRITE_BUFFER_STOCKS,
        max_rows=owner._PRICE_WRITE_BUFFER_ROWS,
        max_seconds=owner._PRICE_WRITE_BUFFER_SECONDS,
        clock=clock,
    )
    # 每次落盘的真实批大小（验收证据：复盘要求能证明 N>1 而不是"N=1 也算批量"）。
    write_batch_sizes: list[int] = []
    # 分段计时的累加器（reports/199 §2）：抓取跑在 worker 线程、落库在主线程 +
    # 收尾，累加必须加锁。它只**计量**，不参与任何并发/限速/重试判据。
    phase_timer = PricePhaseTimer()
    # 限速等待单独归零后由 ``BaseAdapter._wait_rate_limit`` 自己累计（2026-12 修复：
    # 旧口径的"排队/限速"是 ``总-抓取-写库`` 的残差，而等待就在抓取区间内部，
    # 于是那一项结构上恒为 0 —— 最想知道的那一项恰好测不出来）。
    reset_rate_limit_wait()
    update_started = clock()
    # 进度行（2026-12-10 P0）：每 N 只 / 每 ~60s 一行，末只必打。
    total_stocks = len(scope.target_stocks)
    progress_every = max(0, int(getattr(owner, "price_progress_log_every", 0) or 0))
    progress_seconds = max(
        0.0, float(getattr(owner, "price_progress_log_seconds", 60.0) or 0.0)
    )
    last_progress_at = update_started

    request_executor = ThreadPoolExecutor(
        max_workers=max_concurrency * 2,
        thread_name_prefix="vd-price-request",
    )

    def fetch_one(
        stock: dict,
    ) -> tuple[str, Any, Any, str | None, bool, bool, bool, str, bool]:
        """在 worker 线程网络抓取 raw+qfq（raw 已达标时只抓 qfq）；不碰共享写连接。

        增量原则：raw 与 qfq 各自以本地最新日期为起点，仅缺失的一侧
        才全量拉取。绝不用全局最老日期拖低另一侧的起点——历史已完整的
        股票每次只拉缺口（通常几行），避免无意义的全历史重拉。

        返回最后三个值表示 raw/qfq 本次是否为"全历史请求"以及失败时的
        ``error_kind``（契约 §1：只有 source_unavailable 计入重试消耗）。
        只有全历史请求才允许走 DELETE+INSERT 全量替换（2026-09-08 红队）。

        最后一个返回值 ``raw_skipped`` 是**显式标记**，绝不与"raw 失败"混用
        （失败仍是 ``err`` 非 None）：为 True 表示本轮**根本没有发起 raw 请求**，
        落库只写 qfq。判据**只有一个来源、只由数据决定**：该股本地
        ``latest_raw_date >= end_date`` 且 raw 血缘齐备且不是全历史请求 ——
        2026-12-08 现场：全市场一轮 2,200–2,370 秒里有 **一半请求**
        （5,575 次 raw）纯粹是重复抓已达标的数据。

        ⚠️ 2026-12-08 复审 P1-3：**不许**再按 ``scope.qfq_only`` 一刀切
        （旧实现 ``raw_skipped = bool(scope.qfq_only)``）。qfq-only 轮的目标集
        与整轮同一条 SQL 选出，里面本来就有 raw 缺口（新股上市 / 长期停牌复牌 /
        上一轮整轮失败未补）与 raw 血缘缺失的股票；一刀切会让它们每个 qfq-only
        轮都"只补 qfq、raw 一个字节不动" → raw 缺口永远补不上，还把
        "血缘缺失就不许跳 raw"这条守卫整个架空。现在这些股票在 qfq-only 轮里
        照样抓 raw（raw 的全历史重拉仍在 ``_plan_price_scope`` 里对 qfq-only 轮
        强制关闭，所以绝不会触发 raw 的 DELETE+INSERT）。
        """
        code = stock["stock_code"]
        need_qfq_full = code in scope.xdxr_codes
        raw_latest = stock.get("latest_raw_date")
        qfq_latest = stock.get("latest_qfq_date")
        # raw 的全历史替换守卫只看开关本身（qfq-only 轮已在 `_plan_price_scope`
        # 里把 `raw_full_refetch` 强制置 False → 那条路永远不会 DELETE raw）。
        raw_full_requested = bool(scope.raw_full_refetch)
        # 2026-12-08 复审 P1-7：qfq 的全历史替换**不再**搭 raw 开关的车。qfq-only
        # 轮关掉的只是 raw 侧（`raw_full_refetch=False`），数据修复开关仍然让 qfq
        # 走全历史重拉 —— 见 `PriceScope.qfq_full_refetch`。
        qfq_full_requested = bool(need_qfq_full or scope.qfq_full_refetch)
        # raw 已到本轮的 end_date → 再抓一次只会拿回同一批行：只补 qfq。
        # **但 raw 血缘缺失（`raw_lineaged` 为假）时不许跳过**：血缘是
        # `_split_qfq_scope_rows` 的硬缺口判据，只有真的抓一次 raw 才能补上；
        # 跳过它会让这只股票永远判成硬缺口 → 每轮都被重选（永远等不到延迟裁决）。
        raw_skipped = bool(
            raw_latest
            and str(raw_latest)[:10] >= str(scope.end_date)[:10]
            and not raw_full_requested
            and _flag(stock, "raw_lineaged")
        )
        raw_from = (
            None
            if (raw_full_requested or raw_skipped)
            else (str(raw_latest) if raw_latest else None)
        )
        qfq_from = None if qfq_full_requested else (str(qfq_latest) if qfq_latest else None)
        def fetch_adjust(adjust: str, start: str | None) -> tuple[Any, float]:
            started = clock()
            # 抓取计时段（reports/199 §2）：perf_counter 只紧包**适配器调用本身**，
            # 不包 future 入队 / 线程调度（那部分留给"其它(调度/GC)"）。记的是
            # **区间**而不是秒数：多线程并发下要算"墙钟并集"，不能把各线程相加。
            # 区间内部那 0.2s 间隔锁的等待由 base.py 另行累计（限速等待单独报）。
            # 一层计时，不套 try。
            fetch_started = time.perf_counter()
            result = owner.adapter_mgr.fetch(FetchRequest(
                data_type="price_daily", stock_codes=[code],
                start_date=start, end_date=scope.end_date, adjust=adjust,
                extra_params={
                    "deadline_monotonic": started + fetch_timeout,
                },
            ))
            phase_timer.add_fetch(fetch_started, time.perf_counter())
            return result, clock() - started

        # 只提交真正需要的那一侧：``raw_skipped`` 时 raw future 根本不入队，
        # 于是请求数、限速锁排队、超时窗口全部省下（本轮省一半请求）。
        # 需要 raw 时仍按 raw → qfq 的原顺序提交（顺序是既有回归断言的一部分）。
        futures: dict[Future, str] = {}
        if not raw_skipped:
            futures[request_executor.submit(fetch_adjust, "raw", raw_from)] = "raw"
        futures[request_executor.submit(fetch_adjust, "qfq", qfq_from)] = "qfq"
        done, pending = wait(futures, timeout=fetch_timeout)
        if pending:
            recover = getattr(owner.adapter_mgr, "recover_after_timeout", None)
            if callable(recover):
                recover()
            return (
                code, None, None, f"fetch timeout after {fetch_timeout}s",
                True, raw_full_requested, qfq_full_requested, "source_unavailable",
                raw_skipped,
            )
        results: dict[str, Any] = {}
        slow = False
        try:
            for future in done:
                result, elapsed = future.result()
                results[futures[future]] = result
                slow = slow or elapsed > 30
        except Exception as exc:
            return (
                code, None, None, f"fetch exception: {exc}",
                False, raw_full_requested, qfq_full_requested, "source_unavailable",
                raw_skipped,
            )
        raw_result = results.get("raw")
        qfq_result = results.get("qfq")
        if raw_result is not None and (raw_result.metadata.error or not raw_result.data):
            return (
                code, None, None, raw_result.metadata.error or "empty raw",
                slow, raw_full_requested, qfq_full_requested,
                source_error_kind(raw_result), raw_skipped,
            )
        if qfq_result is None or qfq_result.metadata.error or not qfq_result.data:
            error = "empty qfq" if qfq_result is None else (
                qfq_result.metadata.error or "empty qfq"
            )
            return (
                code, None, None, error,
                slow, raw_full_requested, qfq_full_requested,
                "source_unavailable" if qfq_result is None else source_error_kind(qfq_result),
                raw_skipped,
            )
        return (
            code, raw_result, qfq_result, None,
            slow, raw_full_requested, qfq_full_requested, "none", raw_skipped,
        )

    batch: list[tuple[str, Any, Any, bool, bool, bool]] = []
    stable_since = clock()
    observed_concurrency = concurrency
    # 连续流水线：在途任务 = 股票执行器队列深度。慢股票只占用一个槽位，
    # 其余槽位继续完成后面的股票；固定窗口实现会被单只 45s 长尾股票拖住
    # 整窗（2026-08-28 提速计划）。
    pipeline_depth = max(concurrency * 4, int(owner.price_fetch_pipeline_depth))
    stock_executor = ThreadPoolExecutor(
        max_workers=concurrency,
        thread_name_prefix="vd-price-stock",
    )
    outstanding: dict[Future, dict] = {}
    next_index = 0

    def fill_pipeline() -> None:
        nonlocal next_index
        while len(outstanding) < pipeline_depth and next_index < len(scope.target_stocks):
            stock = scope.target_stocks[next_index]
            next_index += 1
            outstanding[stock_executor.submit(fetch_one, stock)] = stock

    # 追平尝试记账：跟着**每一个落盘批次**走，而不是等整步跑完（死循环的修法，
    # 见模块顶部「记账必须跟着批次落盘」）。状态在内存里累积，一批一次写。
    catchup_tracker = QfqCatchupAttemptTracker(clock=clock)

    def persist_batch(
        pending: list[tuple[str, Any, Any, bool, bool, bool]],
        *,
        flush_buffer: bool = False,
    ) -> None:
        """落一批价格，并**立刻**把这一批"成功落库且 QFQ 仍落后"的记账落盘。

        记账点必须紧贴 ``_persist_price_batch`` 的返回值：``updated_codes`` 的
        增量 = 本批**真的落库成功**的股票（失败的不进 → 下轮照旧重试）。
        水位走 ``qfq_raw_watermarks``（落库后的库内真值，不是抓取结果的猜测）。

        批项第 6 个字段是 ``raw_skipped``：这类股票本轮**没抓 raw**，落库只写
        qfq —— 但它和成对项走的是**同一条批量通道**（``_persist_price_batch``），
        只是 raw 侧传 ``None``：

        * ``_persist_price_pair_in_connection`` 对 ``result is None`` 的一侧直接
          ``continue`` → raw 一行都不写；``_persist_price_replace_group_in_connection``
          的 ``codes = [item[0] for item in items if item[index]]`` 里 raw 的
          ``full`` 标志恒 False → 一条 raw 行都不会被删；
        * qfq 侧照旧带"本次是不是全历史请求"（``qfq_full_requested``）→
          DELETE+INSERT 的**截断守卫一字不改**（截断照样 ``raise`` → 整批回滚，
          绝不静默跳过）；
        * 溯源走配对入口 ``_record_price_lineage_in_connection`` → **每股 1 条
          ``latest_close``** 审计行（不是逐值审计的 7 行/价格行）。

        2026-12-08 复审 P0-1（这是本条的唯一目的）：旧实现让 raw_skipped 的增量
        响应逐股走 ``owner._persist_price_with_lineage``，于是
        ① **每股一个事务**（全市场 5,575 次 WAL 提交 + 5,575 次 SQLite
        ``content_epoch`` 写 + 5,575 次写锁文件 create/unlink），
        ② 每条价格行 **7 行** ``source_audit``（配对入口只写 1 条 latest_close），
        ③ 完全绕过 ``price_fetch_batch_size``，
        ④ 纯 raw_skipped 的批次 ``batch`` 恒空 → ``_persist_price_batch`` 的
        ``before_write``（= ``fill_pipeline``）一次都不调用 → 写库期间抓取流水线
        被排空饿死（生产日志里 32/64/128 的整齐倍数就是它）。现在这四条同时消失：
        一批一个事务、每股 1 条审计、批大小仍由 ``price_fetch_batch_size`` 决定、
        落库前先补满流水线。
        """
        nonlocal success_count, updated_codes, fail_count
        before = len(updated_codes)
        failed_before = len(failed_codes)
        # raw_skipped 项 → raw 侧传 None（只写 qfq）；其余项原样成对落库。
        # ``flush_buffer`` 的空批次语义照旧（全历史缓冲的收尾排空走这里）。
        items = [
            (
                (code, None, qfq_result, False, bool(qfq_full))
                if skipped
                else (code, raw_result, qfq_result, raw_full, qfq_full)
            )
            for code, raw_result, qfq_result, raw_full, qfq_full, skipped in pending
        ]
        # 写库计时段（reports/199 §2）：perf_counter 只包 ``_persist_price_batch``
        # 本身（批次事务 + DELETE/INSERT + 收尾排空都在里面）。qfq 追平记账那次
        # ``data_refresh_state`` 小写在计时范围外——它自己的耗时已经在
        # 「qfq 追平记账」那行日志里报了 flush_seconds，不重复计。
        write_started = time.perf_counter()
        success_count, updated_codes, fail_count = owner._persist_price_batch(
            items, success_count, updated_codes, fail_count,
            buffer=write_buffer, flush_buffer=flush_buffer,
            failed_codes=failed_codes, before_write=fill_pipeline,
            batch_sizes=write_batch_sizes,
        )
        # 落库异常必须有自己的 ``error_kind``（2026-12-08 复审 P0-2）：``_record_failure``
        # 的默认值是 ``'unknown'``，而 ``unknown`` 既不是"源侧可重试"也没有任何
        # 可追溯语义。白名单之外 ⇒ 不会被错报成 success_with_retries。
        write_failed_codes = failed_codes[failed_before:]
        if write_failed_codes:
            mark_write_failed_kind(owner.sqlite, write_failed_codes, logger=logger)
        phase_timer.add_write(write_started, time.perf_counter())
        landed = updated_codes[before:]
        if landed:
            catchup_tracker.mark_and_flush(
                owner,
                qfq_raw_watermarks(owner, landed, logger=logger),
                logger=logger,
            )

    def flush_write_buffer() -> None:
        """Write the pending full-history buffer in one transaction.

        ``before_write`` 先补满流水线：写库期间主线程被占住，工作线程
        必须已经在跑下一批抓取，否则它们会空等（2026-11-12 P0 ③）。
        """
        persist_batch([], flush_buffer=True)

    def handle_price_result(
        code: str,
        raw_result: Any,
        qfq_result: Any,
        err: str | None,
        raw_full_requested: bool,
        qfq_full_requested: bool,
        error_kind: str = "source_unavailable",
        raw_skipped: bool = False,
    ) -> None:
        nonlocal success_count, updated_codes, fail_count, raw_skipped_count
        # ``raw_skipped`` 必须排在失败判据之前：raw 根本没抓（raw_result=None）
        # 是"不需要 raw"，不是"raw 失败"。失败证据仍只有 ``err`` 一个来源。
        if err is not None or (raw_result is None and not raw_skipped):
            fail_count += 1
            failed_codes.append(code)
            # 2026-11-12 P1：逐只 WARNING，DB 与日志都能回答"今天哪几只失败"。
            logger.warning(
                "[增量] 价格失败 %s: %s (error_kind=%s)",
                code, err or "empty", error_kind,
            )
            owner._record_failure_or_missing(
                code, "price_daily", "manager", err or "empty",
                extra_json=json.dumps({"adjust": "both"}),
                error_kind=error_kind,
            )
        else:
            if raw_skipped:
                raw_skipped_count += 1
            batch.append((
                code, raw_result, qfq_result,
                raw_full_requested, qfq_full_requested, raw_skipped,
            ))
        if len(batch) >= batch_size:
            persist_batch(batch)
            batch.clear()
        elif write_buffer.should_flush():
            flush_write_buffer()

    try:
        fill_pipeline()
        while outstanding:
            done, _ = wait(
                tuple(outstanding.keys()),
                timeout=fetch_timeout + 5,
                return_when=FIRST_COMPLETED,
            )
            if not done:
                # fetch_one 自身有 deadline，这里只是防御 executor 线程异常退出。
                logger.warning(
                    "价格流水线 %d 秒无任何股票完成（在途 %d），继续等待",
                    fetch_timeout + 5,
                    len(outstanding),
                )
                # 流水线进入空窗：已攒 ≥2 只且空闲超过阈值时先把缓冲写掉，
                # 不必等到整轮结束（写库前 before_write 会先补满流水线）。
                if write_buffer.should_flush():
                    flush_write_buffer()
                continue
            window_penalty = False
            for future in done:
                stock = outstanding.pop(future)
                code = stock["stock_code"]
                try:
                    (
                        code, raw_result, qfq_result, err, slow,
                        raw_full_requested, qfq_full_requested, error_kind,
                        raw_skipped,
                    ) = future.result()
                    window_penalty = window_penalty or slow or err is not None
                    handle_price_result(
                        code, raw_result, qfq_result, err,
                        raw_full_requested, qfq_full_requested, error_kind,
                        raw_skipped,
                    )
                except Exception as exc:
                    window_penalty = True
                    handle_price_result(
                        code, None, None, f"price pipeline exception: {exc}",
                        False, False, "source_unavailable",
                    )
                completed[0] += 1
                progress_now = clock()
                if (
                    completed[0] >= total_stocks
                    or (progress_every and completed[0] % progress_every == 0)
                    or (
                        progress_seconds
                        and progress_now - last_progress_at >= progress_seconds
                    )
                ):
                    logger.info(_format_price_progress(
                        done=completed[0],
                        total=total_stocks,
                        failed=fail_count,
                        concurrency=concurrency,
                        elapsed=progress_now - update_started,
                    ))
                    last_progress_at = progress_now
                if detail_cb is not None:
                    detail_cb("price", {
                        "done": completed[0],
                        "total": len(scope.target_stocks),
                        "current": code,
                        "label": "股票价格",
                    })
            if window_penalty:
                new_concurrency = max(
                    int(owner.price_fetch_concurrency),
                    concurrency - concurrency_step,
                )
                stable_since = clock()
            elif clock() - stable_since >= scale_up_seconds:
                new_concurrency = min(max_concurrency, concurrency + concurrency_step)
                stable_since = clock()
            else:
                new_concurrency = concurrency
            if new_concurrency != concurrency:
                logger.warning(
                    "价格抓取自适应并发 %d -> %d", concurrency, new_concurrency,
                )
                concurrency = new_concurrency
                # ThreadPoolExecutor 支持运行时调整 worker 数；流水线只按
                # 队列深度提交，不会创建不可控的海量线程。
                stock_executor._max_workers = concurrency
                observed_concurrency = max(observed_concurrency, concurrency)
            fill_pipeline()
        if batch:
            persist_batch(batch)
            batch.clear()
    finally:
        # ② 循环正常结束或抛异常都必须把剩余数据落盘：既包括未满一批的
        #    暂存项（batch），也包括攒批缓冲（write_buffer）。已 DELETE 的
        #    股票更不能停在"删了没插"的中间态。
        try:
            if batch:
                persist_batch(list(batch))
                batch.clear()
            if len(write_buffer):
                flush_write_buffer()
        except Exception as error:  # noqa: BLE001 - 收尾写入失败必须留痕
            logger.error(
                "价格收尾写入失败（暂存 %d 只 / 缓冲 %d 只）: %s",
                len(batch), len(write_buffer), error,
            )
        # 最后一道兜底：万一收尾写入/中途异常留下没落盘的记账，这里补一次。
        try:
            catchup_tracker.flush(owner, logger=logger)
        except Exception as error:  # noqa: BLE001 - 记账失败绝不能吞掉原异常
            logger.warning("qfq 追平尝试兜底落盘失败: %s", error)
        request_executor.shutdown(wait=False, cancel_futures=True)
        stock_executor.shutdown(wait=False, cancel_futures=True)

    # 2026-12-08 验收行：这轮到底省了多少 raw 请求（每只 skipped = 1 次请求）。
    # 放在这里而不是结算段，是为了让"抓取省了多少"与"落盘成功多少"分开读。
    logger.info(
        "[增量] 因 raw 已达标（或 qfq-only 轮）跳过 raw 请求 %d 次"
        "（本轮 %d 只只补 qfq）",
        raw_skipped_count,
        raw_skipped_count,
    )
    return PricePipelineOutcome(
        success_count=success_count,
        fail_count=fail_count,
        updated_codes=updated_codes,
        failed_codes=failed_codes,
        completed=completed[0],
        write_batch_sizes=write_batch_sizes,
        observed_concurrency=observed_concurrency,
        started_at=update_started,
        catchup_tracker=catchup_tracker,
        phase_timer=phase_timer,
        raw_skipped_count=raw_skipped_count,
    )


# ─── 耗时拆解那一行（reports/199 §2）──────────────────────────────────────


def _phase_percent(value: float, total: float) -> str:
    """占**总时长**的百分比（分母永远是墙钟 ``total``，不是"已记账之和"）。"""
    return f"{value / total * 100:.0f}%" if total > 0 else "0%"


def _format_phase_breakdown(timing: PricePhaseTiming) -> str:
    """把耗时拆解排成**一行**日志文本（纯函数，无日志、无副作用 → 可直接断言）。

    骨架固定（字段名是证据口径，改了就断了下游 grep）::

        [增量] 价格阶段耗时拆解: 总 2388.4s = 抓取(墙钟) 2100.5s/88% + 写库(墙钟)
        120.3s/5% - 抓取×写库重叠 41.2s/2% + 其它(调度/GC) 209.0s/9%；其中限速等待
        1450.0s/61%（已含在抓取区间内：抓取与限速重叠，百分比不可相加）；抓取各线程
        累加 64202.0s；折算 139.98 只/分（4.67 req/s，上限 5.00）

    为什么写得这么啰嗦（reports/199 §2 复盘）：旧版打的是
    ``抓取 64202.0s (99%)`` —— 那是 27 个线程的累加，比总时长还大 26 倍；
    ``排队/限速`` 又恒等于 ``总-抓取-写库``、被收口成 0。读者只能读出
    "抓取占了 99% 的时间"这个**错**结论。现在钉死四条：

    1. 可加项只有 ``抓取(墙钟) + 写库(墙钟) - 重叠 + 其它 = 总``，百分比都以
       ``总`` 为分母，四项正好 100%；
    2. ``限速等待`` 单独报，但**显式标注重叠**：它落在抓取区间内部，所以
       "抓取 + 限速"没有物理意义，**百分比不可相加**；
    3. ``抓取各线程累加`` 只作参考放进括号，不进占比；
    4. ``只/分`` / ``req/s`` / ``上限`` 三个既有字段原样保留（下游有 grep）。

    除零边界（全被延迟 / 秒级早退）：``total <= 0`` 时百分比一律 ``0%``，
    ``只/分`` 输出 0，``req/s`` 输出 ``-``，**绝不抛 ZeroDivisionError**；
    墙钟也不可能大于总时长，超出部分按 0 收口（不会打出负的"其它"）。
    """
    total = max(float(timing.total_seconds), 0.0)
    fetch_wall = max(float(timing.fetch_wall_seconds), 0.0)
    write_wall = max(float(timing.write_wall_seconds), 0.0)
    rate_wait = max(float(timing.rate_limit_wait_seconds), 0.0)
    fetch_thread = max(float(timing.fetch_thread_seconds), 0.0)
    overlap = min(max(float(timing.overlap_seconds), 0.0), min(fetch_wall, write_wall))
    # 抓取∪写库 的实际占用墙钟；超过总时长只可能是计时起点对不齐，按 0 收口。
    occupied = min(fetch_wall + write_wall - overlap, total)
    other = max(total - occupied, 0.0)
    stocks_per_minute = timing.completed_stocks * 60 / total if total > 0 else 0.0
    requests = timing.fetch_requests
    rate_text = (
        f"{int(requests) / total:.2f} req/s"
        if requests is not None and total > 0
        else "-"
    )
    ceiling_text = (
        f"{1 / timing.rate_limit_seconds:.2f}" if timing.rate_limit_seconds > 0 else "-"
    )
    return (
        f"[增量] 价格阶段耗时拆解: 总 {total:.1f}s = "
        f"抓取(墙钟) {fetch_wall:.1f}s/{_phase_percent(fetch_wall, total)} + "
        f"写库(墙钟) {write_wall:.1f}s/{_phase_percent(write_wall, total)} - "
        f"抓取×写库重叠 {overlap:.1f}s/{_phase_percent(overlap, total)} + "
        f"其它(调度/GC) {other:.1f}s/{_phase_percent(other, total)}；"
        f"其中限速等待 {rate_wait:.1f}s/{_phase_percent(rate_wait, total)}"
        f"（已含在抓取区间内：抓取与限速重叠，百分比不可相加）；"
        f"抓取各线程累加 {fetch_thread:.1f}s；"
        f"折算 {stocks_per_minute:.2f} 只/分（{rate_text}，上限 {ceiling_text}）"
    )


def _log_phase_breakdown(
    owner: Any,
    outcome: PricePipelineOutcome,
    *,
    logger: logging.Logger,
    clock: Callable[[], float],
    step_started_at: float | None,
) -> None:
    """在「价格更新完成」之后打**一行**耗时拆解（reports/199 §2）。

    ``total`` 的起点是 :func:`update_prices_incremental` 入口（选股 SQL 也算价格
    阶段），终点是本行日志 —— 结算段后半（qfq 滞后汇总、两份待重算名单）**不**
    计入，那段的墙钟另由报告里的 ``elapsed_seconds`` 反映。

    三个量各来自一处，互不派生（这一点就是 2026-12 的修复本身）：
    抓取/写库墙钟来自 :meth:`PricePhaseTimer.snapshot` 的**区间并集**；限速等待
    来自 ``app.core.adapters.base.rate_limit_wait_seconds()``（适配器真睡掉的时间）。
    """
    if step_started_at is None:
        # 直接调用结算段（测试 / 由调用方自己拼 outcome）→ 没有整步起点，
        # 退回流水线起点 ``outcome.started_at``，至少保证这一行日志照打。
        total_seconds = clock() - outcome.started_at
    else:
        total_seconds = time.perf_counter() - step_started_at
    if outcome.phase_timer is None:
        # 没走流水线（测试 / 意外早退）：区间为空 → 墙钟 0；请求数**未知**记 None
        # （记 0 会被读成"一次都没抓"，那是另一回事）。
        fetch_wall = fetch_thread = write_wall = overlap = 0.0
        fetch_requests: int | None = None
    else:
        sample = outcome.phase_timer.snapshot()
        fetch_wall = sample.fetch_wall
        fetch_thread = sample.fetch_thread
        write_wall = sample.write_wall
        overlap = sample.overlap
        fetch_requests = sample.fetch_requests
    logger.info("%s", _format_phase_breakdown(PricePhaseTiming(
        total_seconds=max(total_seconds, 0.0),
        fetch_wall_seconds=fetch_wall,
        fetch_thread_seconds=fetch_thread,
        rate_limit_wait_seconds=rate_limit_wait_seconds(),
        write_wall_seconds=write_wall,
        fetch_requests=fetch_requests,
        completed_stocks=outcome.completed,
        rate_limit_seconds=_price_rate_limit_seconds(owner),
        overlap_seconds=overlap,
    )))


def _finalize_price_step(
    owner: Any,
    scope: PriceScope,
    outcome: PricePipelineOutcome,
    *,
    logger: logging.Logger,
    clock: Callable[[], float],
    step_started_at: float | None = None,
) -> dict:
    """结算价格步骤：清待重拉、qfq 滞后降级、写两份待重算名单、拼报告。"""
    success_count = outcome.success_count
    fail_count = outcome.fail_count
    updated_codes = outcome.updated_codes
    failed_codes = outcome.failed_codes
    completed = outcome.completed
    write_batch_sizes = outcome.write_batch_sizes
    observed_concurrency = outcome.observed_concurrency

    # 只有真正落库成功的才移出待重拉集合；失败的继续保留，下一轮再试。
    cleared_qfq_pending = owner._clear_qfq_refetch_pending(
        [code for code in updated_codes if code in scope.pending_in_targets]
    )
    # 2026-11-20（reports/151 §1）：记"本交易日以这个 (raw, qfq) 水位成功抓过"。
    # 水位取**落库之后**的值（`updated_codes` 只含成功落库的股票 → 失败不写 →
    # 下轮照旧重试）。同一水位当日记满 `price_qfq_catchup_max_attempts` 次后，
    # 下一轮"只差源侧那一根"的候选才会被延迟；水位/交易日一变记录立刻作废。
    #
    # 2026-11-21：主记账已经搬进 `_run_price_pipeline`（每批一次落盘，见模块
    # 顶部「记账必须跟着批次落盘」）。这里只做**兜底**：补记流水线里没记到的
    # 成功代码（例如调用方没走流水线、或批次落盘后异常）。
    tracker = outcome.catchup_tracker
    attempts_marked = 0
    attempts_flushes = 0
    attempts_flush_seconds = 0.0
    if tracker is None:
        attempts_marked = mark_qfq_catchup_attempts(
            owner,
            qfq_raw_watermarks(owner, updated_codes, logger=logger),
            on_date=cn_today().strftime("%Y-%m-%d"),
        )
    else:
        remaining = [code for code in updated_codes if code not in tracker.recorded_codes]
        if remaining:
            tracker.mark_and_flush(
                owner,
                qfq_raw_watermarks(owner, remaining, logger=logger),
                logger=logger,
            )
        attempts_marked = tracker.total_marked
        attempts_flushes = tracker.flushes
        attempts_flush_seconds = tracker.flush_seconds
    logger.info(f"[增量] 价格更新完成: 成功 {success_count}, 失败 {fail_count}")
    # reports/199 §2：紧接"完成"行打一行耗时拆解。瓶颈到底在抓取 / 写库 /
    # 限速等待，靠这一行区分（逐请求日志已降 DEBUG，reports/197 §4 之后看不出来）。
    # 三个量互不派生：抓取/写库是**区间并集**（墙钟），限速等待由适配器自己报。
    _log_phase_breakdown(
        owner, outcome, logger=logger, clock=clock, step_started_at=step_started_at,
    )
    # 可观测性（reports/151 §1.1）：延迟裁决与记账必须能在**日志**里看见 ——
    # 上一轮的死循环正是因为这两个数字从来没出现过。
    logger.info(
        "[增量] qfq 追平记账: qfq_catchup_attempts_marked=%d"
        "（落盘 %d 次 / %.3fs）, deferred_qfq_source_lag_count=%d, 裁决明细=%s",
        attempts_marked,
        attempts_flushes,
        attempts_flush_seconds,
        len(scope.deferred_codes),
        dict(scope.defer_reasons),
    )
    if failed_codes:
        logger.warning(
            "[增量] 价格失败代码 %d 只: %s",
            len(failed_codes), ", ".join(failed_codes[:20]),
        )
    # 2026-11-13 P1（1）：raw 全成功但 qfq 大面积滞后 → 必须降级 partial，
    # 不能让"0 失败"掩盖 4,613 只 qfq 停在昨天的假绿。
    qfq_lag = owner._qfq_lag_summary(
        [str(stock["stock_code"]) for stock in scope.target_stocks], scope.target_date,
    )
    qfq_lag_threshold = max(5, int(len(scope.target_stocks) * 0.01))
    step_status = "success" if fail_count == 0 else "partial"
    step_reason: str | None = None
    if fail_count == 0 and qfq_lag["qfq_lag_count"] > qfq_lag_threshold:
        step_status = "partial"
        step_reason = "qfq_lagged"
        # 2026-11-20（reports/151）：判据是"qfq 落后自己的 raw"（真滞后）；
        # 源侧整体还没发到 target_date 只记在 raw_lag_count，不再降级，
        # 否则收盘后那一轮会把 97% 的正常波动报成 partial(qfq_lagged)。
        logger.warning(
            "[增量] qfq 落后自己 raw %d/%d 只（阈值 %d，源侧未到目标日 raw=%d/qfq=%d）"
            " → 价格步骤降级 partial(qfq_lagged): %s",
            qfq_lag["qfq_lag_count"],
            len(scope.target_stocks),
            qfq_lag_threshold,
            qfq_lag.get("raw_lag_count", 0),
            qfq_lag.get("qfq_below_target_count", 0),
            ", ".join(qfq_lag["qfq_lag_codes"]),
        )
    elif qfq_lag.get("raw_lag_count"):
        logger.info(
            "[增量] 源侧尚未发布到目标日 %s：raw 未到 %d 只 / qfq 未到 %d 只 codes=%s"
            "（qfq 与自己的 raw 齐平 → 不算滞后，不降级）",
            scope.target_date,
            qfq_lag.get("raw_lag_count", 0),
            qfq_lag.get("qfq_below_target_count", 0),
            qfq_lag.get("raw_lag_codes", []),
        )
    # 2026-11-14 P0 J6（依据 S7 §2.2）：qfq 落后自己 raw 的股票必须写进"技术指标待重算
    # 名单"。价格步骤"成功"只说明 raw 落库成功；价格域指标读的是 qfq，
    # 而下一轮补 qfq 时 raw 已最新 → 重算集合为空 → 指标永久停在旧值。
    tech_lag_watermarks = owner._qfq_lag_watermarks(
        [str(stock["stock_code"]) for stock in scope.target_stocks]
    )
    tech_lag_codes = sorted(tech_lag_watermarks)
    tech_pending_marked = owner._mark_tech_recompute_pending(tech_lag_watermarks)
    # 2026-11-16（依据 S10 §9.2 P0-5）：**qfq 写入成功**的每一只都打上
    # technical_pending 标记。这覆盖 tech_recompute_pending 抓不到的形态：
    # qfq 事后补齐后与 raw 齐平（滞后判据为假），但快照技术三列仍停在
    # 补齐前算出的 NULL。下一阶段（或下一轮）强制重算，成功后移出。
    technical_watermarks = owner._qfq_watermarks(updated_codes)
    technical_pending_marked = owner._mark_technical_pending(technical_watermarks)
    elapsed_seconds = max(clock() - outcome.started_at, 0.001)
    return {
        "status": step_status,
        "reason": step_reason,
        "total": len(scope.target_stocks),
        "success": success_count,
        "failed": fail_count,
        "failed_codes": failed_codes[:20],
        # qfq 滞后可观测性（job_logs 可见）
        "qfq_lag_count": qfq_lag["qfq_lag_count"],
        "qfq_lag_ratio": qfq_lag["qfq_lag_ratio"],
        "qfq_lag_threshold": qfq_lag_threshold,
        # 源侧水位（reports/151）：raw/qfq 相对日历目标日的覆盖，不参与降级
        "raw_lag_count": qfq_lag.get("raw_lag_count", 0),
        "qfq_below_target_count": qfq_lag.get("qfq_below_target_count", 0),
        "qfq_lag_codes": qfq_lag["qfq_lag_codes"],
        **({"qfq_lag_error": qfq_lag["qfq_lag_error"]} if "qfq_lag_error" in qfq_lag else {}),
        "xdxr_full_refetch": len(scope.xdxr_codes),
        "raw_full_refetch": scope.raw_full_refetch,
        # P1-7：qfq 侧是否整段重拉（qfq-only 数据修复轮里它与 raw 侧不再同值）。
        "qfq_full_refetch": scope.qfq_full_refetch,
        # 2026-12-08（补 qfq 不重抓 raw）：本轮是不是 qfq-only 轮，以及因此
        # **没发出去**的 raw 请求数（每只 skipped = 1 次请求 = 0.2s 限速名额）。
        "qfq_only": scope.qfq_only,
        "raw_skipped_count": outcome.raw_skipped_count,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "rate_per_minute": round(completed * 60 / elapsed_seconds, 2),
        "max_concurrency_used": observed_concurrency,
        "priority_count": sum(
            stock["stock_code"] in scope.priority_codes for stock in scope.target_stocks
        ),
        # 落盘批次证据：复盘要求能证明"批量"不是 N=1 的措辞。
        "write_batches": len(write_batch_sizes),
        "write_batch_sizes": write_batch_sizes[:50],
        "max_batch_stocks": max(write_batch_sizes) if write_batch_sizes else 0,
        "qfq_refetch_pending_cleared": cleared_qfq_pending,
        # 源侧 qfq 滞后（reports/151 §1）的可观测性：本轮延迟了哪些、记了几只尝试。
        # 被延迟的股票**不在** target_stocks 里 → 既不算失败、也不参与
        # `partial(qfq_lagged)` 降级判定、不进 tech_recompute_pending。
        "deferred_qfq_source_lag_count": len(scope.deferred_codes),
        "deferred_qfq_source_lag_codes": scope.deferred_codes[:20],
        # 记账只看**成功落库**的股票 → 抓取/落库失败的下一轮照旧重试。
        "qfq_catchup_attempts_marked": attempts_marked,
        # 记账落盘证据（"批次走一次写"而不是"每只一次写"的实测口径）：
        # flushes = 本轮写了几次 data_refresh_state；flush_seconds = 这些写的累计耗时。
        "qfq_catchup_attempt_flushes": attempts_flushes,
        "qfq_catchup_attempt_flush_seconds": round(attempts_flush_seconds, 4),
        # 为什么延迟了这些、为什么另一些没延迟（gap 判不出 / 真滞后 / 记录为空 /
        # 水位不符 / 日期不符 / 次数不够）。延迟失效时先看这里。
        "qfq_catchup_defer_reasons": dict(scope.defer_reasons),
        # 依据 S7 §2.2 J6：本轮因 qfq<raw 而进入"技术指标待重算名单"的股票
        "tech_recompute_lag_count": len(tech_lag_codes),
        "tech_recompute_pending_marked": tech_pending_marked,
        "tech_recompute_lag_codes": tech_lag_codes[:20],
        # 依据 S10 §9.2 P0-5：qfq 写入成功 → technical_pending（技术三列强制重算）
        "technical_pending_marked": technical_pending_marked,
        "technical_pending_codes": sorted(technical_watermarks)[:20],
        "_updated_codes": updated_codes,
        "_xdxr_codes": sorted(scope.xdxr_codes),
        "_raw_full_refetch": scope.raw_full_refetch,
    }


def update_prices_incremental(
    owner: Any,
    max_stocks: int,
    detail_cb: Callable[[str, dict[str, Any]], None] | None = None,
    *,
    logger: logging.Logger,
    source_error_kind: Callable[[Any], str],
    clock: Callable[[], float],
    qfq_only: bool | None = None,
) -> dict:
    """增量更新价格——只更新有新数据的股票。

    - 普通股票：按 latest_local → today 增量补齐 raw + qfq
      （**raw 已到 end_date 的股票只补 qfq**，raw 请求直接不发）
    - 发生除权除息（xdxr）的股票：qfq 全历史重拉，保证复权口径一致
    - 本地价格陈旧：默认仍从本地最新日期增量补缺口；
      仅 price_full_refetch_on_stale=true 时才整段重拉（数据修复用）
    - ``qfq_only=True``（``--qfq-only``）：**不重抓已达标**的 raw（`latest_raw_date
      >= end_date` 且血缘齐备 → 只补 qfq，这是省下一半请求的来源）；raw 真有缺口
      或 raw 血缘缺失的股票照样抓 raw，raw 的整段重拉（DELETE+INSERT）仍被关掉。
      **但 qfq 侧的整段重拉不受影响**（P1-7）：`price_full_refetch_on_stale` 与
      除权重拉照旧让 qfq 走 DELETE+INSERT 全历史替换，绝不降级成 upsert。

    detail_cb: 每只股票处理完后的细粒度回调 (step_name, {done, total,
        current, label})，供前端实时进度条使用。

    ``qfq_only`` 传 ``None`` 时读 owner 上的同名标记（``IncrementalUpdater.qfq_only``）
    —— 这是 `data auto-update run --qfq-only` 的透传落点，读不到就是普通整轮。

    实现按"选谁 / 怎么抓 / 怎么结算"切成三段（见模块文档）：本函数只做编排，
    不含任何 SQL、并发或落盘判据。
    """
    if qfq_only is None:
        qfq_only = bool(getattr(owner, "qfq_only", False))
    # 整步墙钟起点（reports/199 §2）：选股 SQL 也要算进价格阶段的 total。
    # 用 perf_counter（墙钟耗时）而不是注入的 clock：clock 服务于业务判据
    # （超时/攒批/自适应），测试会 monkeypatch 它跳表；计时不能被跳表影响。
    step_started_at = time.perf_counter()
    scope = _plan_price_scope(owner, max_stocks, logger=logger, qfq_only=qfq_only)
    if isinstance(scope, dict):
        return scope
    outcome = _run_price_pipeline(
        owner,
        scope,
        logger=logger,
        source_error_kind=source_error_kind,
        clock=clock,
        detail_cb=detail_cb,
    )
    if qfq_only and outcome.failed_codes:
        # 2026-12-08 复审 P1-4：qfq-only 轮**不跑重试步**，所以它留下的失败行
        # 绝不能带 `next_retry_at = NULL`（NULL = 立刻到期，下一次 5 分钟 tick
        # 就会把 `reason` 变成 `retry` → 一整轮 44–57 分钟）。按与
        # `mark_retry_failed` 同一条退避公式排到未来。
        schedule_retry_backoff(owner.sqlite, outcome.failed_codes, logger=logger)
    return _finalize_price_step(
        owner, scope, outcome, logger=logger, clock=clock,
        step_started_at=step_started_at,
    )


# ─── `--qfq-only`：只补 qfq 的一轮（2026-12-08）──────────────────────────────
#
# 现场（2026-12-08 生产日志）：全市场一轮价格阶段 = 2,200–2,370 秒（37–40 分钟），
# 5,575 只 × **2 个请求**（raw + qfq），按 0.2s 全局限速 ≈ 37 分钟。当天 4 轮里
# 有 **2 轮纯粹为了补 qfq**（`到期(qfq)：raw=99.9% 已达标，qfq=2.5%/64.7% 未达标`），
# 却每只股票照样发 raw+qfq 两个请求 → 每轮白烧 ~18 分钟（一半请求）。
#
# 两条修法（互补，都在本模块内闭环，不改 flow/update 的步骤编排）：
# 1. :func:`_run_price_pipeline` 里 `fetch_one` 逐股判 raw 是否已到 `end_date`
#    → 已达标就**不提交 raw future**，落库只写 qfq（走批量通道，raw 侧传 None）；
# 2. :func:`run_qfq_only_cycle` —— `--qfq-only` 的一整轮：只跑"价格（仅 qfq）+
#    受影响股票的价格域指标重算"，其它步骤一个都不跑。步骤顺序与 `--max-stocks`
#    有界路径（`update_parts/flow.py` 第 2 段）完全同源，没有第二套口径：
#    价格步 → `_load_tech_recompute_pending` / `_load_technical_pending` →
#    `compute_price_sensitive_for_codes(force_codes=…)` → 两份待重算名单收尾。
#    这条路径是"补 qfq"的最小闭环：qfq 写进去了、读 qfq 的指标也跟着重算了，
#    而股票全集/上市元数据/公告/财务/ETF/指数估值/低频补采一个都不跑
#    （reports/200 §6 实测：那些外围步骤才是"13.9 分钟只补 2 只"的大头）。
#
# 2026-12-08 复审 P1-1：qfq-only 轮**也要留作业记账**。旧实现绕过了
# `_run_incremental_update_locked` 的全部收尾 → `job_logs` 里没有这一轮、
# `auto_update_state.last_success_at` / `progress.status` 停在上一轮整轮、
# `data_refresh_state['price_update_last_rate']` 不更新、筛选快照不重建 →
# 状态页永远显示旧日期，调度器只能靠内存退避判"要不要再跑"。

#: qfq-only 轮的 `job_logs.job_type`。**故意**与整轮的 `incremental_update`
#: 不同：整轮统计/`latest_job` 展示口径不许被"只补 qfq"的轮次污染，而运维
#: 仍然查得到它（`job_logs` 的其余消费者按 status/时间读，不筛 job_type）。
_QFQ_ONLY_JOB_TYPE = "incremental_update_qfq_only"


def _start_qfq_only_job(
    owner: Any, *, max_stocks: int, started_at: str, logger: logging.Logger,
) -> int | None:
    """登记 qfq-only 轮的 `job_logs` 行（running）。失败只记 WARNING。"""
    sqlite = getattr(owner, "sqlite", None)
    if sqlite is None:  # pragma: no cover - 生产 owner 一定带 sqlite
        return None
    try:
        with sqlite.transaction() as conn:
            cursor = conn.execute(
                """INSERT INTO job_logs (job_type, status, started_at, details_json)
                   VALUES (?, 'running', ?, ?)""",
                [
                    _QFQ_ONLY_JOB_TYPE,
                    started_at,
                    json.dumps(
                        {"qfq_only": True, "max_stocks": max_stocks},
                        ensure_ascii=False,
                    ),
                ],
            )
            return int(cursor.lastrowid or 0) or None
    except Exception as error:  # noqa: BLE001 - 记账失败不得阻断补 qfq
        logger.warning("[增量] qfq-only 轮登记 job_logs 失败（不影响本轮）: %s", error)
        return None


def _finish_qfq_only_job(
    owner: Any,
    job_row_id: int | None,
    report: dict[str, Any],
    *,
    logger: logging.Logger,
) -> None:
    """结算 qfq-only 轮的 `job_logs` + `price_update_last_rate`。

    复用整轮那**唯一一份**实现 ``IncrementalUpdater._finish_job``（它同时写
    `data_refresh_state['price_update_last_rate']`，状态页的"最近更新速率"读的
    就是这一行）；owner 没有这个入口时只把 running 行关掉，绝不把作业永久
    挂在 running（那会让状态页显示"后台仍在推进"）。
    """
    if job_row_id is None:
        return
    status = str(report.get("status") or "")
    finish = getattr(owner, "_finish_job", None)
    try:
        if callable(finish):
            finish(job_row_id, status, report)
            return
        logger.warning(
            "[增量] owner 没有 _finish_job：价格更新速率(price_update_last_rate)不会更新",
        )
        owner.sqlite.execute(
            """UPDATE job_logs SET status = ?, finished_at = ?, details_json = ?
               WHERE id = ?""",
            [
                status if status in {"success", "partial", "skipped"} else "failed",
                report.get("finished_at") or datetime.now(UTC).isoformat(),
                json.dumps(report, ensure_ascii=False, default=str),
                job_row_id,
            ],
        )
    except Exception as error:  # noqa: BLE001 - 记账失败不得阻断补 qfq
        logger.warning("[增量] qfq-only 轮结算 job_logs 失败（不影响本轮）: %s", error)


def _record_qfq_only_auto_update_state(
    owner: Any, report: dict[str, Any], *, logger: logging.Logger,
) -> None:
    """把 qfq-only 轮的结局写进 `auto_update_state`（状态页的真相源）。

    为什么必须写：`AutoUpdateController.run_once` 是原先**唯一**写这张表的入口，
    而 qfq-only 快路径根本不经过它 → `last_success_at` / `progress.status` 永远
    停在上一轮整轮。状态页（`web/api/data_status.py`）读的正是这两列。

    与 `_persist` 同一张表、同一批字段，但**只**写结局相关列：
    ``state`` / ``paused`` 是 enable/disable/pause 的领地，一列都不碰；
    ``last_success_at`` 只在 success 时推进（partial/failed 保持原值，用
    ``COALESCE`` 表达"不改"）。任何异常只记 WARNING —— 记账绝不许让补 qfq 白跑。
    """
    sqlite = getattr(owner, "sqlite", None)
    if sqlite is None:  # pragma: no cover - 生产 owner 一定带 sqlite
        return
    status = str(report.get("status") or "")
    now = datetime.now(UTC).isoformat()
    try:
        rows = sqlite.query("SELECT progress_json FROM auto_update_state WHERE id = 1")
    except Exception as error:  # noqa: BLE001 - 表还没建（未构造过控制器）等
        logger.warning(
            "[增量] qfq-only 轮读 auto_update_state 失败，本轮状态页记账跳过: %s", error,
        )
        return
    progress: dict[str, Any] = {}
    if rows:
        try:
            progress = json.loads(rows[0].get("progress_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            progress = {}
    if not isinstance(progress, dict):  # pragma: no cover - 防御历史脏数据
        progress = {}
    progress.update({
        "phase": "done",
        "status": status,
        "reason": report.get("reason"),
        "job_type": _QFQ_ONLY_JOB_TYPE,
        "max_stocks": report.get("max_stocks", 0),
        "started_at": report.get("started_at"),
        "finished_at": report.get("finished_at") or now,
        "steps": {
            name: (step or {}).get("status") if isinstance(step, dict) else step
            for name, step in (report.get("steps") or {}).items()
        },
    })
    # 不往 `progress["log"]` 追加"HH:MM:SS 完成"条目：那是给前端显示的**本地**
    # naive 时刻（`auto_update.py` 的展示口径），本模块只用 UTC（RG1）；
    # 结局已经由 phase/status/finished_at 三个字段如实表达。
    current_stage = "finished" if status in {"success", "partial", "skipped"} else "failed"
    # partial/failed 不清 `last_success_at`：那一列是"最近一次成功"，不是"最近一次尝试"。
    last_success_at = now if status == "success" else None
    payload = json.dumps(progress, ensure_ascii=False, default=str)
    try:
        with sqlite.transaction() as conn:
            updated = conn.execute(
                """UPDATE auto_update_state
                   SET current_stage = ?, progress_json = ?,
                       last_success_at = COALESCE(?, last_success_at), updated_at = ?
                   WHERE id = 1""",
                [current_stage, payload, last_success_at, now],
            ).rowcount
            if not updated:
                conn.execute(
                    """INSERT INTO auto_update_state
                       (id, state, paused, current_stage, progress_json, last_error,
                        last_success_at, updated_at)
                       VALUES (1, 'enabled', 0, ?, ?, NULL, ?, ?)""",
                    [current_stage, payload, last_success_at, now],
                )
    except Exception as error:  # noqa: BLE001 - 记账失败不得阻断补 qfq
        logger.warning(
            "[增量] qfq-only 轮写 auto_update_state 失败（不影响本轮）: %s", error,
        )
        return
    if last_success_at:
        logger.info("[增量] qfq-only 轮已推进 auto_update_state.last_success_at=%s", now)


def _rebuild_screening_snapshot_for_qfq_only(
    owner: Any, report: dict[str, Any], *, logger: logging.Logger,
) -> None:
    """qfq 落库后重作物化筛选快照（整轮收尾的同一件事）。

    整轮在 `_run_incremental_update_locked` 尾部无条件重建；qfq-only 轮改的是
    **同一张 `price_daily_qfq`**，不重建就等于让写锁窗口里的筛选继续吃旧数值
    （`web/api/screening.py` 只会标 `readiness_stale`，数值仍是上一轮的）。
    `build_screening_snapshot` 自己保证"失败不抛"，这里再兜一层 try 是因为
    快照重建**绝不**该让补 qfq 的一轮记失败。
    """
    if str(report.get("status") or "") not in {"success", "partial"}:
        return
    duck = getattr(owner, "duck", None)
    if duck is None:  # pragma: no cover - 生产 owner 一定带 duck
        return
    try:
        from app.core.storage import screening_snapshot

        info = screening_snapshot.build_screening_snapshot(
            duck, reason="qfq_only_finished",
        )
        if info is None:
            logger.warning("[增量] qfq-only 轮重建筛选快照失败（不影响本轮，已记日志）")
    except Exception as error:  # noqa: BLE001 - 快照重建绝不阻断补 qfq
        logger.warning("[增量] qfq-only 轮重建筛选快照异常（不影响本轮）: %s", error)


@contextlib.contextmanager
def _qfq_only_duckdb_budget(owner: Any, *, logger: logging.Logger) -> Iterator[None]:
    """qfq-only 轮沿用**整轮那套** `update.*` DuckDB 预算（2026-12-08 复审 P1-8）。

    整轮在 ``IncrementalUpdater.run_incremental_update`` 里用
    ``duck.memory_limit(*_update_duckdb_budget(), preserve_insertion_order=False)``
    包住持锁执行体；qfq-only 快路径原先没有这一步 → 连接回落到 ``database.*``
    （``3GB``/2 线程）去写全市场，比整轮的 ``update.duckdb_memory_limit``
    （``8GB``/2 线程）更慢。预算的唯一来源仍是 `owner._update_duckdb_budget()`
    （读 ``update.*``，本模块不复制第二份口径）；读不到/没有 ``memory_limit``
    入口（离线假 owner、单元测试）时**原样执行**，绝不让预算问题阻断补 qfq。

    价格抓取的并发同样取 `owner.price_fetch_concurrency` /
    ``price_fetch_max_concurrency`` —— 它们在构造 `IncrementalUpdater` 时就来自
    ``update.*``（``_load_update_config``），所以整轮与 qfq-only 轮逐值一致。
    """
    duck = getattr(owner, "duck", None)
    budget_fn = getattr(owner, "_update_duckdb_budget", None)
    memory_limit = getattr(duck, "memory_limit", None)
    if not callable(budget_fn) or not callable(memory_limit):
        yield
        return
    try:
        budget, threads = budget_fn()
    except Exception as error:  # noqa: BLE001 - 预算读不到不得阻断补 qfq
        logger.warning(
            "[增量] qfq-only 轮读取 update.* DuckDB 预算失败，沿用进程默认配置: %s", error,
        )
        yield
        return
    logger.info(
        "[增量] qfq-only 轮沿用整轮预算（update.*）：memory_limit=%s threads=%s "
        "preserve_insertion_order=false；价格并发 concurrency=%s max=%s",
        budget,
        threads,
        getattr(owner, "price_fetch_concurrency", "?"),
        getattr(owner, "price_fetch_max_concurrency", "?"),
    )
    with memory_limit(budget, threads=threads, preserve_insertion_order=False):
        yield


def run_qfq_only_cycle(
    owner: Any,
    *,
    max_stocks: int = 0,
    detail_cb: Callable[[str, dict[str, Any]], None] | None = None,
    progress_cb: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """只补 qfq 的一轮：价格步（仅 qfq）+ 受影响股票的价格域指标重算。

    与整轮（`flow.run_incremental_update_flow`）的关系：**不是**第二份步骤清单，
    而是"只跑第 1、2 段"的子集 —— 两段用的都是同一批 owner 方法
    （``_update_prices_incremental`` 的 qfq_only 形态、``_load_*_pending``、
    ``_finalize_*``、``IndicatorCalculator.compute_price_sensitive_for_codes``）。

    2026-12-08 复审 P1-1/P1-2：
    * ``max_stocks`` **真的生效**（旧实现把 0 写死在参数里 → `--max-stocks 5`
      会静默变成全市场）；
    * 整轮的收尾记账这里一样不少：`job_logs`（job_type=``incremental_update_qfq_only``）
      + `data_refresh_state['price_update_last_rate']`（复用 `_finish_job`）
      + `auto_update_state` 的 `last_success_at`/`progress_json` + 筛选快照重建；
    * **P1-8**：整条快路径套整轮那套 ``update.*`` DuckDB 预算
      （``_update_duckdb_budget()`` → memory_limit/threads/preserve_insertion_order），
      不再回落到 Web 进程的 ``database.*``；价格并发也逐值取 ``update.*``。

    Returns:
        与整轮同形的报告：``{"status", "qfq_only", "started_at", "finished_at",
        "steps": {"prices": …, "indicators": …}}``。``status`` 由
        `_aggregate_report_status`（整轮那**唯一**一个归并入口）派生，所以
        "没有任何股票需要补"是 ``success``（价格步 ``skipped`` 不参与聚合），
        个别股票失败才是 ``partial``。
    """
    # 延迟导入（本模块被 update.py 顶层 import，模块级反向依赖会成环）：
    # logger / `_source_error_kind` 仍取 update.py 那一份**唯一实现**。
    from app.core import update as update_module
    from app.core.indicators.calculator import IndicatorCalculator
    from app.core.update_parts.flow import _aggregate_report_status

    logger = update_module.logger
    started_at = datetime.now(UTC).isoformat()
    report: dict[str, Any] = {
        "status": "partial",
        "qfq_only": True,
        "max_stocks": max(0, int(max_stocks or 0)),
        "started_at": started_at,
        "steps": {},
    }
    logger.info(
        "[增量] qfq-only 轮：只补 qfq（不重抓已达标 raw、不跑其它步骤），max_stocks=%s",
        report["max_stocks"] or "全部",
    )

    def report_step(name: str, step: dict[str, Any]) -> dict[str, Any]:
        report["steps"][name] = step
        if progress_cb is not None:
            progress_cb(name, step)
        return step

    def indicator_progress(info: dict[str, Any]) -> None:
        if detail_cb is not None:
            detail_cb("indicators", info)

    # P1-8：整轮从 ``IncrementalUpdater.run_incremental_update`` 起就套着
    # ``update.*`` 的 DuckDB 预算；qfq-only 轮把同一段预算套在**整个**快路径上
    # （价格抓取/落库 + 指标重算 + 末尾筛选快照重建），否则它回落到 ``database.*``。
    with _qfq_only_duckdb_budget(owner, logger=logger):
        job_row_id = _start_qfq_only_job(
            owner, max_stocks=report["max_stocks"], started_at=started_at, logger=logger,
        )
        if job_row_id is not None:
            report["job_log_id"] = job_row_id
        try:
            price_step = report_step("prices", update_prices_incremental(
                owner,
                report["max_stocks"],
                detail_cb,
                logger=logger,
                source_error_kind=update_module._source_error_kind,
                # 时钟仍做运行期查找，`monkeypatch(app.core.update.time)` 的语义不变。
                clock=lambda: update_module.time.monotonic(),
                qfq_only=True,
            ))
            updated_price_codes = price_step.pop("_updated_codes", [])
            price_xdxr_codes = price_step.pop("_xdxr_codes", [])
            price_raw_full_refetch = price_step.pop("_raw_full_refetch", False)
            # P1-7：qfq 整段替换（除权 / 数据修复）同样要强制重算这批股票的价格域指标
            # —— 复权序列整条变了，不能因为 raw 侧没整段重拉就少算。
            price_qfq_full_refetch = bool(price_step.get("qfq_full_refetch"))
            # 与整轮同源：上一轮因 qfq 滞后/qfq 写入而进名单的股票，无条件并入重算集合
            # （qfq 补齐后与 raw 齐平 → 滞后判据为假，不靠名单就永远重算不到）。
            tech_pending_codes = owner._load_tech_recompute_pending()
            technical_pending_codes = owner._load_technical_pending()
            if price_step.get("status") == "success" and (
                price_step.get("success", 0) > 0
                or tech_pending_codes
                or technical_pending_codes
            ):
                calculator = IndicatorCalculator(duck=owner.duck, sqlite=owner.sqlite)
                price_force_codes = (
                    set(price_xdxr_codes)
                    | set(tech_pending_codes)
                    | set(technical_pending_codes)
                )
                if price_raw_full_refetch or price_qfq_full_refetch:
                    price_force_codes.update(updated_price_codes)
                bounded_codes = list(
                    dict.fromkeys([
                        *updated_price_codes,
                        *tech_pending_codes,
                        *technical_pending_codes,
                    ])
                )
                price_method = getattr(
                    calculator, "compute_price_sensitive_for_codes", None,
                )
                snapshot_step = (
                    price_method(
                        bounded_codes,
                        force_codes=price_force_codes,
                        progress_cb=indicator_progress,
                    )
                    if price_method is not None
                    else calculator.compute_snapshot_for_codes(
                        bounded_codes, progress_cb=indicator_progress,
                    )
                )
                if tech_pending_codes:
                    snapshot_step["tech_recompute_pending_cleared"] = (
                        owner._finalize_tech_recompute(snapshot_step, tech_pending_codes)
                    )
                if technical_pending_codes:
                    snapshot_step["technical_pending_cleared"] = (
                        owner._finalize_technical_pending(
                            snapshot_step, technical_pending_codes,
                        )
                    )
                report_step("indicators", snapshot_step)
            else:
                report["steps"]["indicators"] = {
                    "status": "skipped",
                    "reason": "no_price_change_for_qfq_only",
                }
            report["status"] = _aggregate_report_status(report["steps"])
            report["finished_at"] = datetime.now(UTC).isoformat()
            logger.info(
                "[增量] qfq-only 轮完成: %s（价格 成功 %d / 失败 %d，省掉 raw 请求 %d 次）",
                report["status"],
                int(price_step.get("success") or 0),
                int(price_step.get("failed") or 0),
                int(price_step.get("raw_skipped_count") or 0),
            )
            return report
        except BaseException as error:
            report["status"] = "failed"
            report.setdefault("error", f"{type(error).__name__}: {error}")
            report["finished_at"] = datetime.now(UTC).isoformat()
            raise
        finally:
            # 收尾三件事与整轮同源（`_finish_job` 顺带写 price_update_last_rate）。
            _finish_qfq_only_job(owner, job_row_id, report, logger=logger)
            _record_qfq_only_auto_update_state(owner, report, logger=logger)
            _rebuild_screening_snapshot_for_qfq_only(owner, report, logger=logger)
