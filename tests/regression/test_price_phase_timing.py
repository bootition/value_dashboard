"""价格阶段耗时拆解（reports/199 §2）+ 热表轮转阈值下调。

## 这个文件钉的是什么

现场：价格阶段吞吐 11-28 4.80 → 11-30 3.33 → 12-01 2.60 req/s（上限 5.00），
源侧与限速都已排除，但**瓶颈是抓取 / 写库 / 限速等待分不出来** —— 逐请求日志
已降 DEBUG（reports/197 §4）。

## 2026-12 修复：旧口径报的是**假数**

旧日志（两轮实测）::

    [增量] 价格阶段耗时拆解: 总 2388.4s = 抓取 64202.0s (99%) + 写库 585.1s (1%)
    + 排队/限速 0.0s (0%)；折算 139.98 只/分（4.67 req/s，上限 5.00）

* `抓取` 是 **27 个线程累加**的线程·秒，比总时长还大 26 倍 → `99%` 没有意义；
* `排队/限速` 是 `总 - 抓取 - 写库` 收口出来的残差，而限速等待发生在**抓取区间
  内部** → 这一项结构上恒为 0，最想知道的恰好测不出来；
* 三档之和与 `总` 不可比，读者只会读出"抓取占了 99% 的时间"这个错结论。

新口径：抓取/写库都是**区间的墙钟并集**，两者交集单列"重叠"，剩下是"其它
（调度/GC）"；限速等待由 `app.core.adapters.base` 在真 sleep 的地方累计、单独报，
并显式标注"已含在抓取区间内、百分比不可相加"。

所以这里钉六件事：

1. **区间并集**：`[0,10] [5,15] [20,25]` 必须是 20（相加 25 就是虚报），空列表是 0；
2. **累加器线程安全**：50 线程 × 100 次并发累加，请求数与线程·秒一个都不许丢；
3. **限速等待计数器**：100 个线程各记 0.01s 假等待 → 累计必须精确 1.00s；
4. **汇总文案骨架 + 百分比口径**：含 `抓取(墙钟)` / `限速等待` / `重叠`，分母是总时长，
   既有的 `只/分` / `req/s` / `上限` 三个字段保留（下游有 grep）；
5. **边界**：`total=0` 不除零、空区间 → 墙钟 0、墙钟超过总时长不出现负数；
6. 两个轮转阈值常量（原有假设，手滑改回 5GB/100k 就等于把实验撤了）。

不联网、不写正式库、不跑数据更新：全部是纯函数、常量与内存态断言。
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from app.core.adapters.base import (
    _record_rate_limit_wait,
    rate_limit_wait_seconds,
    reset_rate_limit_wait,
)
from app.core.storage import duckdb_store
from app.core.update_parts.prices_step import (
    PricePhaseTimer,
    PricePhaseTiming,
    _format_phase_breakdown,
    _log_phase_breakdown,
    interval_overlap_seconds,
    interval_union_seconds,
    merge_intervals,
)

# ─── 1. 区间并集：并发下唯一有物理意义的"占用墙钟" ──────────────────────────


def test_interval_union_merges_overlaps_instead_of_summing() -> None:
    """[0,10] [5,15] [20,25] → 20（不是简单相加的 25）。"""
    intervals = [(0.0, 10.0), (5.0, 15.0), (20.0, 25.0)]

    assert merge_intervals(intervals) == [(0.0, 15.0), (20.0, 25.0)]
    assert interval_union_seconds(intervals) == pytest.approx(20.0)
    # 相加会虚报 5 秒 —— 这就是"27 线程抓取 64202s"那种数字的来源。
    assert sum(end - start for start, end in intervals) == pytest.approx(25.0)


def test_interval_union_handles_unsorted_nested_and_touching_intervals() -> None:
    """乱序、包含、首尾相接（边界相碰不算空隙）都要按并集算。"""
    intervals = [(30.0, 40.0), (0.0, 20.0), (5.0, 8.0), (20.0, 25.0)]

    assert merge_intervals(intervals) == [(0.0, 25.0), (30.0, 40.0)]
    assert interval_union_seconds(intervals) == pytest.approx(35.0)


def test_interval_union_of_empty_list_is_zero() -> None:
    """边界 4a：没有区间 → 0.0（不抛异常，也不产生负数）。"""
    assert merge_intervals([]) == []
    assert interval_union_seconds([]) == 0.0

    empty = PricePhaseTimer().snapshot()
    assert empty.fetch_wall == 0.0
    assert empty.write_wall == 0.0
    assert empty.overlap == 0.0
    assert empty.fetch_thread == 0.0
    assert empty.fetch_requests == 0


def test_interval_overlap_counts_only_the_real_crossing() -> None:
    """抓取与写库的交集（写库期间 `before_write` 会先补满流水线，重叠是真的）。"""
    fetch = [(0.0, 10.0), (12.0, 20.0)]
    write = [(5.0, 13.0)]

    # [5,10] = 5s + [12,13] = 1s
    assert interval_overlap_seconds(fetch, write) == pytest.approx(6.0)
    assert interval_overlap_seconds(fetch, []) == 0.0


# ─── 2. 累加器：并发下请求数 / 线程·秒 / 墙钟并集都精确 ──────────────────────

_THREADS = 50
_PER_THREAD = 100


def test_phase_timer_accumulates_exactly_under_concurrency() -> None:
    """50 线程 × 100 次：请求数与线程·秒一个都不许丢（丢更新正是这个 bug 的形态）。"""
    timer = PricePhaseTimer()
    barrier = threading.Barrier(_THREADS)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            # 先集合再开跑，尽量让 50 个线程真的在同一瞬间累加。
            barrier.wait(timeout=30)
            for _ in range(_PER_THREAD):
                started = time.perf_counter()
                timer.add_fetch(started, started + 1.0)
                timer.add_write(started, started + 0.5)
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常必须搬回主线程断言
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, name=f"phase-timer-{index}")
        for index in range(_THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors, f"累加线程抛错: {errors[:3]}"
    assert not any(thread.is_alive() for thread in threads), "累加线程没在 60s 内结束"

    sample = timer.snapshot()
    assert sample.fetch_requests == _THREADS * _PER_THREAD
    assert sample.fetch_thread == pytest.approx(_THREADS * _PER_THREAD * 1.0, abs=1e-3)
    # 墙钟并集**不许**是各线程相加：50 条并发区间叠在一起，并集必然远小于 5000s。
    assert sample.fetch_wall < sample.fetch_thread
    assert sample.fetch_wall == pytest.approx(sample.write_wall, abs=1.0)


def test_phase_timer_never_records_negative_or_reversed_intervals() -> None:
    """时钟回拨 / 参数写反：区间规整成"小在前"，零长区间不进墙钟，请求数照记。"""
    timer = PricePhaseTimer()
    timer.add_fetch(10.0, 4.0)  # 反序 → 规整成 [4,10]
    timer.add_write(10.0, 10.0)  # 零长 → 不贡献墙钟

    sample = timer.snapshot()
    assert sample.fetch_thread == pytest.approx(6.0)
    assert sample.fetch_wall == pytest.approx(6.0)
    assert sample.write_wall == 0.0
    assert sample.fetch_requests == 1, "这次调用确实发生了，请求数要记"


# ─── 3. 限速等待计数器（app/core/adapters/base.py）──────────────────────────

_WAIT_THREADS = 100
_WAIT_SECONDS = 0.01


def test_rate_limit_wait_recorder_accumulates_exactly_under_concurrency() -> None:
    """100 个线程各记 0.01s **假等待** → 累计必须精确 1.00s（不联网、不真睡）。"""
    reset_rate_limit_wait()
    assert rate_limit_wait_seconds() == 0.0

    barrier = threading.Barrier(_WAIT_THREADS)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=30)
            _record_rate_limit_wait(_WAIT_SECONDS)
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常必须搬回主线程断言
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, name=f"rate-wait-{index}")
        for index in range(_WAIT_THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors, f"累加线程抛错: {errors[:3]}"
    assert rate_limit_wait_seconds() == pytest.approx(
        _WAIT_THREADS * _WAIT_SECONDS, abs=1e-9
    )
    # 负数 / 零不许把累计写坏（时钟回拨防御）。
    _record_rate_limit_wait(-1.0)
    _record_rate_limit_wait(0.0)
    assert rate_limit_wait_seconds() == pytest.approx(
        _WAIT_THREADS * _WAIT_SECONDS, abs=1e-9
    )

    reset_rate_limit_wait()
    assert rate_limit_wait_seconds() == 0.0


def test_wait_rate_limit_records_the_real_sleep() -> None:
    """真调 ``_wait_rate_limit``：睡掉的时间必须进计数器，**且限速行为不变**。"""
    from app.core.adapters.base import BaseAdapter

    adapter = BaseAdapter("tencent", {"price_daily"}, rate_limit=0.05)
    reset_rate_limit_wait()
    try:
        adapter._wait_rate_limit()  # 首次：距上次请求很久 → 不睡、不记
        assert rate_limit_wait_seconds() == 0.0

        adapter._wait_rate_limit()  # 第二次：间隔不足 0.05s → 真睡
        waited = rate_limit_wait_seconds()
        assert waited > 0.0, "真睡过就必须记上（否则'限速等待'又恒为 0）"
        assert waited <= 1.0, f"记的是这次等待，不是别的: {waited}"
        assert adapter.rate_limit_interval == pytest.approx(0.05), "限速参数不许被改"
    finally:
        reset_rate_limit_wait()


# ─── 4. 汇总日志：诚实的字段骨架 + 百分比口径 ───────────────────────────────


def _timing(**overrides: object) -> PricePhaseTiming:
    """一组**取自现场量级**的计时快照（5,575 只 / 11,158 次抓取 / 39.8 分钟）。"""
    values: dict[str, object] = {
        "total_seconds": 2388.4,
        "fetch_wall_seconds": 2100.5,
        "fetch_thread_seconds": 64202.0,
        "rate_limit_wait_seconds": 1450.0,
        "write_wall_seconds": 120.3,
        "fetch_requests": 11_158,
        "completed_stocks": 5_575,
        "rate_limit_seconds": 0.2,
        "overlap_seconds": 41.2,
    }
    values.update(overrides)
    return PricePhaseTiming(**values)  # type: ignore[arg-type]


def test_breakdown_line_reports_wall_clock_not_thread_sum() -> None:
    """抓取那档必须是**墙钟**；各线程累加只能出现在括号里作参考。"""
    text = _format_phase_breakdown(_timing())

    assert text.startswith("[增量] 价格阶段耗时拆解: 总 2388.4s = "), text
    for fragment in ("总", "抓取(墙钟)", "写库(墙钟)", "重叠", "限速等待", "只/分", "req/s", "上限"):
        assert fragment in text, f"汇总行缺 `{fragment}` 片段: {text}"
    # 2100.5/2388.4 = 88%；120.3/2388.4 = 5%；41.2 → 2%；1450.0 → 61%
    assert "抓取(墙钟) 2100.5s/88%" in text, text
    assert "写库(墙钟) 120.3s/5%" in text, text
    assert "抓取×写库重叠 41.2s/2%" in text, text
    assert "限速等待 1450.0s/61%" in text, text
    # 各线程累加 64202.0s 只作参考，**绝不许**再当成占比（旧版就是 64202.0s/99%）。
    assert "抓取各线程累加 64202.0s" in text, text
    assert "64202.0s/" not in text, f"线程累加不许进占比: {text}"
    # 必须显式写清重叠，否则读者会把三档相加。
    assert "重叠" in text and "百分比不可相加" in text, text
    # 折算口径不变（下游有 grep）：只/分 与 req/s 的分母都是总时长。
    assert "140.05 只/分" in text, text
    assert "4.67 req/s" in text, text
    assert "上限 5.00" in text, text


def test_breakdown_percentages_use_total_as_denominator() -> None:
    """total=100 / 抓取 60 / 限速 30 / 写库 10 → 百分比分母是**总时长**。"""
    text = _format_phase_breakdown(
        _timing(
            total_seconds=100.0,
            fetch_wall_seconds=60.0,
            rate_limit_wait_seconds=30.0,
            write_wall_seconds=10.0,
            overlap_seconds=0.0,
            fetch_thread_seconds=250.0,
            fetch_requests=200,
            completed_stocks=50,
        )
    )

    assert "抓取(墙钟)" in text and "限速等待" in text and "重叠" in text, text
    assert "抓取(墙钟) 60.0s/60%" in text, text
    assert "写库(墙钟) 10.0s/10%" in text, text
    assert "限速等待 30.0s/30%" in text, text
    # 60 + 10 - 0 + 其它 = 100 → 其它 30s / 30%（四档相加正好 100%）
    assert "其它(调度/GC) 30.0s/30%" in text, text
    # 线程累加 250s 比总时长还大：只作参考，绝不进占比。
    assert "抓取各线程累加 250.0s" in text, text
    assert "250.0s/" not in text, text


def test_log_helper_emits_exactly_one_info_line(caplog: pytest.LogCaptureFixture) -> None:
    """接线：三个量各来自各自的计数器（区间快照 / base.py 的限速累计），只打一条 INFO。"""
    reset_rate_limit_wait()
    _record_rate_limit_wait(2.5)
    timer = PricePhaseTimer()
    timer.add_fetch(0.0, 3.0)
    timer.add_write(4.0, 5.0)
    owner = SimpleNamespace()  # 没有 adapter_mgr → 上限退回常量 0.2s
    outcome = SimpleNamespace(started_at=0.0, completed=2, phase_timer=timer)
    logger = logging.getLogger("tests.price_phase_timing")

    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            _log_phase_breakdown(
                owner,
                outcome,  # type: ignore[arg-type] - 鸭子类型：只要 started_at/completed/phase_timer
                logger=logger,
                clock=lambda: 0.0,
                step_started_at=time.perf_counter() - 4.0,
            )
    finally:
        reset_rate_limit_wait()

    records = [record for record in caplog.records if record.name == logger.name]
    assert len(records) == 1, [record.getMessage() for record in records]
    message = records[0].getMessage()
    assert records[0].levelno == logging.INFO
    assert "抓取(墙钟) 3.0s" in message, message
    assert "写库(墙钟) 1.0s" in message, message
    assert "限速等待 2.5s" in message, message
    assert "（-，上限 5.00）" not in message, "这次有 1 次请求，req/s 不该写 `-`"
    assert "上限 5.00" in message, message


def test_log_helper_marks_unknown_request_count_without_timer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """没走流水线（``phase_timer is None``）→ 墙钟 0、请求数**未知**写 `-`，日志照打。"""
    reset_rate_limit_wait()
    owner = SimpleNamespace()
    outcome = SimpleNamespace(started_at=0.0, completed=0, phase_timer=None)
    logger = logging.getLogger("tests.price_phase_timing.no_timer")

    with caplog.at_level(logging.INFO, logger=logger.name):
        _log_phase_breakdown(
            owner,
            outcome,  # type: ignore[arg-type] - 同上
            logger=logger,
            clock=lambda: 0.0,
            step_started_at=time.perf_counter() - 2.0,
        )

    records = [record for record in caplog.records if record.name == logger.name]
    assert len(records) == 1, [record.getMessage() for record in records]
    message = records[0].getMessage()
    assert "抓取(墙钟) 0.0s" in message and "写库(墙钟) 0.0s" in message, message
    assert "（-，上限 5.00）" in message, message


# ─── 5. 边界：total=0 不除零、墙钟超过总时长不出现负数 ──────────────────────


def test_breakdown_survives_zero_total() -> None:
    """边界 1：total=0（秒级早退/异常收场）→ 百分比与折算都出 0，不除零。"""
    text = _format_phase_breakdown(
        _timing(
            total_seconds=0.0,
            fetch_wall_seconds=0.0,
            fetch_thread_seconds=0.0,
            rate_limit_wait_seconds=0.0,
            write_wall_seconds=0.0,
            overlap_seconds=0.0,
            fetch_requests=0,
            completed_stocks=0,
        )
    )

    assert "总 0.0s" in text, text
    assert "抓取(墙钟) 0.0s/0%" in text, text
    assert "写库(墙钟) 0.0s/0%" in text, text
    assert "其它(调度/GC) 0.0s/0%" in text, text
    assert "限速等待 0.0s/0%" in text, text
    assert "折算 0.00 只/分" in text, text
    # 请求数/总秒 在 total=0 时无意义 → 明确写 `-`，不写 inf
    assert "（-，上限 5.00）" in text, text


def test_breakdown_clamps_wall_clock_longer_than_total() -> None:
    """边界 2：并集比总时长还长（计时起点对不齐）→ 其它按 0 收口，不出现负数。"""
    text = _format_phase_breakdown(
        _timing(
            total_seconds=10.0,
            fetch_wall_seconds=12.0,
            write_wall_seconds=3.0,
            overlap_seconds=0.0,
            rate_limit_wait_seconds=0.0,
        )
    )

    assert "其它(调度/GC) 0.0s/0%" in text, text
    assert "其它(调度/GC) -" not in text, text


def test_breakdown_marks_unknown_request_count() -> None:
    """请求数拿不到（老调用方/意外路径）时写 `-`，不写 0 也不崩。"""
    text = _format_phase_breakdown(_timing(fetch_requests=None))

    assert "（-，上限 5.00）" in text, text
    assert "只/分" in text, "请求数未知不该连只/分一起丢掉"


# ─── 6. 轮转阈值：2GB / 40,000 行（天数不动） ───────────────────────────────


def test_raw_archive_rotate_thresholds_are_lowered() -> None:
    """reports/199 §2 的假设驱动下调：回退成 5GB/100k 就等于把实验撤了。"""
    assert duckdb_store._RAW_ARCHIVE_ROTATE_BYTES == 2 * 1024 * 1024 * 1024
    assert duckdb_store._RAW_ARCHIVE_ROTATE_ROWS == 40_000
    # 天数阈值是时间维度判据，与"热表变大是否拖慢提交"这个假设无关 → 本轮不动。
    assert duckdb_store._RAW_ARCHIVE_ROTATE_DAYS == 31
