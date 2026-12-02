"""价格阶段三段耗时拆解 + 热表轮转阈值下调（reports/199 §2）。

## 这个文件钉的是什么

现场：价格阶段吞吐 11-28 4.80 → 11-30 3.33 → 12-01 2.60 req/s（上限 5.00），
源侧与限速都已排除，但**瓶颈是抓取 / 写库 / 排队限速分不出来** —— 逐请求日志
已降 DEBUG（reports/197 §4）。本轮加两件"观察手段"：

* `prices_step` 的三段计时（抓取 / 写库 / 整步墙钟）+ 一行汇总日志；
* 热归档轮转阈值 5GB / 100,000 行 → 2GB / 40,000 行（**假设驱动、可回滚**）。

两者都不是结论，所以这里只钉回归里最容易被无意改回去的四件事：

1. 累加器**线程安全**：50 线程 × 100 次并发累加，总数必须精确
   （`float +=` 不加锁会静默丢更新，被吞的时间会跑进"排队/限速"，正好污染结论）；
2. 汇总日志的**文案骨架**：`总` / `抓取` / `写库` / `排队/限速` / `req/s` 五个片段
   （日志被 grep 当证据，字段名改了等于证据断了）；
3. 三个轮转阈值常量的值（有人手滑改回 5GB/100k，热表假设就失效且无人知道）；
4. 除零边界：`total_seconds=0` 或 `fetch_seconds=0` 时不许抛 `ZeroDivisionError`。

不联网、不写正式库、不跑数据更新：全部是纯函数、常量与内存态断言。
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from app.core.storage import duckdb_store
from app.core.update_parts.prices_step import (
    PricePhaseTimer,
    PricePhaseTiming,
    _format_phase_breakdown,
    _log_phase_breakdown,
)

# ─── 1. 累加器：并发下总数必须精确 ──────────────────────────────────────────

_THREADS = 50
_PER_THREAD = 100


def test_phase_timer_accumulates_exactly_under_concurrency() -> None:
    """50 线程 × 100 次：抓取秒/写库秒/请求数三个数一个都不许丢。

    判据是**精确值**而不是"大概对"：丢更新正是这个 bug 的形态，容差一放开
    它就再也测不出来了。
    """
    timer = PricePhaseTimer()
    barrier = threading.Barrier(_THREADS)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            # 先集合再开跑，尽量让 50 个线程真的在同一瞬间累加。
            barrier.wait(timeout=30)
            for _ in range(_PER_THREAD):
                timer.add_fetch(1.0)
                timer.add_write(0.5)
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

    fetch_seconds, write_seconds, fetch_requests = timer.totals()
    assert fetch_requests == _THREADS * _PER_THREAD
    assert fetch_seconds == pytest.approx(_THREADS * _PER_THREAD * 1.0, abs=1e-9)
    assert write_seconds == pytest.approx(_THREADS * _PER_THREAD * 0.5, abs=1e-9)


def test_phase_timer_rejects_negative_reading() -> None:
    """负耗时（时钟回拨/perf_counter 用法错）不许把累加器写成负数。"""
    timer = PricePhaseTimer()
    timer.add_fetch(-5.0)
    timer.add_write(-1.0)

    fetch_seconds, write_seconds, fetch_requests = timer.totals()
    assert (fetch_seconds, write_seconds) == (0.0, 0.0)
    assert fetch_requests == 1, "抓取次数仍然要记：这次调用确实发生了"


# ─── 2. 汇总日志：五个关键片段 + 折算口径 ───────────────────────────────────

def _timing(**overrides: object) -> PricePhaseTiming:
    """一组**取自现场量级**的计时快照（5,575 只 / 11,158 次抓取 / 89 分钟）。"""
    values: dict[str, object] = {
        "total_seconds": 5338.8,
        "fetch_seconds": 812.0,
        "write_seconds": 203.5,
        "fetch_requests": 11_158,
        "completed_stocks": 5_575,
        "rate_limit_seconds": 0.2,
    }
    values.update(overrides)
    return PricePhaseTiming(**values)  # type: ignore[arg-type]


def test_breakdown_line_contains_the_five_evidence_fragments() -> None:
    """汇总行必须含 总 / 抓取 / 写库 / 排队/限速 / req/s（grep 口径）。"""
    text = _format_phase_breakdown(_timing())

    assert text.startswith("[增量] 价格阶段耗时拆解: 总 "), text
    for fragment in ("总", "抓取", "写库", "排队/限速", "req/s"):
        assert fragment in text, f"汇总行缺 `{fragment}` 片段: {text}"
    # 三段 + 折算口径的具体数字（上限来自适配器限速间隔 0.2s → 1/0.2 = 5.00）。
    assert "抓取 812.0s" in text
    assert "写库 203.5s" in text
    assert "排队/限速 4323.3s" in text
    assert "62.65 只/分" in text, f"只/分折算不对: {text}"
    assert "2.09 req/s" in text, f"req/s 折算不对（应为 请求数/总秒）: {text}"
    assert "上限 5.00" in text


def test_log_helper_emits_exactly_one_info_line(caplog: pytest.LogCaptureFixture) -> None:
    """接线：`_log_phase_breakdown` 只打**一条** INFO，且文案与格式化函数一致。"""
    timer = PricePhaseTimer()
    timer.add_fetch(3.0)
    timer.add_write(1.0)
    owner = SimpleNamespace()  # 没有 adapter_mgr → 上限退回常量 0.2s
    outcome = SimpleNamespace(started_at=0.0, completed=2, phase_timer=timer)
    logger = logging.getLogger("tests.price_phase_timing")

    with caplog.at_level(logging.INFO, logger=logger.name):
        _log_phase_breakdown(
            owner,
            outcome,  # type: ignore[arg-type] - 鸭子类型：只要 started_at/completed/phase_timer
            logger=logger,
            clock=lambda: 0.0,
            step_started_at=time.perf_counter() - 4.0,
        )

    records = [record for record in caplog.records if record.name == logger.name]
    assert len(records) == 1, [record.getMessage() for record in records]
    message = records[0].getMessage()
    assert records[0].levelno == logging.INFO
    assert "抓取 3.0s" in message and "写库 1.0s" in message
    assert "上限 5.00" in message


# ─── 3. 轮转阈值：2GB / 40,000 行（天数不动） ───────────────────────────────


def test_raw_archive_rotate_thresholds_are_lowered() -> None:
    """reports/199 §2 的假设驱动下调：回退成 5GB/100k 就等于把实验撤了。"""
    assert duckdb_store._RAW_ARCHIVE_ROTATE_BYTES == 2 * 1024 * 1024 * 1024
    assert duckdb_store._RAW_ARCHIVE_ROTATE_ROWS == 40_000
    # 天数阈值是时间维度判据，与"热表变大是否拖慢提交"这个假设无关 → 本轮不动。
    assert duckdb_store._RAW_ARCHIVE_ROTATE_DAYS == 31


# ─── 4. 除零边界：三组（total=0 / fetch=0 / 并发重叠） ───────────────────────


def test_breakdown_survives_zero_total() -> None:
    """边界 1：total=0（秒级早退/异常收场）→ 百分比与折算都出 0，不除零。"""
    text = _format_phase_breakdown(
        _timing(total_seconds=0.0, fetch_seconds=0.0, write_seconds=0.0, fetch_requests=0)
    )

    assert "总 0.0s" in text
    assert "抓取 0.0s (0%)" in text and "写库 0.0s (0%)" in text
    assert "排队/限速 0.0s (0%)" in text
    assert "折算 0.00 只/分" in text
    # 请求数/总秒 在 total=0 时无意义 → 明确写 `-`，不写 inf
    assert "（-，上限 5.00）" in text


def test_breakdown_survives_zero_fetch() -> None:
    """边界 2：fetch=0（全被延迟/全在排队）→ 排队/限速吃满 100%。"""
    text = _format_phase_breakdown(
        _timing(total_seconds=10.0, fetch_seconds=0.0, write_seconds=0.0, fetch_requests=0)
    )

    assert "抓取 0.0s (0%)" in text
    assert "排队/限速 10.0s (100%)" in text
    assert "0.00 req/s" in text


def test_breakdown_survives_parallel_overlap() -> None:
    """边界 3：并发下"各线程抓取之和">墙钟 → 差额按 0 收口，百分比仍合计 100。

    这条不是理论情况：`fetch_seconds` 是**多线程累加**的，16 并发时它天然可能
    超过墙钟。不收口就会打出"排队/限速 -234s"和 140% 这种自相矛盾的数字。
    """
    text = _format_phase_breakdown(
        _timing(total_seconds=100.0, fetch_seconds=300.0, write_seconds=50.0, fetch_requests=2000)
    )

    assert "排队/限速 0.0s (0%)" in text
    assert "抓取 300.0s (86%)" in text and "写库 50.0s (14%)" in text
    assert "-" not in text.split("折算")[1].split("req/s")[0], f"req/s 出现了负数: {text}"
    # 折算口径仍是"请求数/总秒"（不是除以各线程之和）。
    assert "20.00 req/s" in text


def test_breakdown_marks_unknown_request_count() -> None:
    """请求数拿不到（老调用方/意外路径）时写 `-`，不写 0 也不崩。"""
    text = _format_phase_breakdown(_timing(fetch_requests=None))

    assert "（-，上限 5.00）" in text
    assert "只/分" in text, "请求数未知不该连只/分一起丢掉"
