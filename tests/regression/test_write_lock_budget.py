"""写锁**总等待预算**（审查 P1-5）与两份 `default.yaml` 的同步守卫（P2-4）。

## P1-5：总预算被单次上限连带收紧（57.1s < 旧 86.5s）

上一版把退避曲线从 `0.5→20s`（12 次 / 86.5s）改成 `0.1→3s`
（23 次 / **57.1s**）。**单次最长 3s 是对的**（要"快速探测"：锁一放开就重试），
但**总窗口跟着变短就是回归**：

* 持锁方可能是"慢查询/长事务"——`app/core/archive.py` 的 COPY+sha256、
  `app/core/indicators/extended.py` 的全量重建都在写锁里跑，57–86s 之间
  才释放是常态；
* 旧版 `_connect_writer` 的注释本来就是为覆盖"长查询/慢请求"才把窗口做到
  约 90s（`git show 7f3be94:app/core/storage/duckdb_store.py:1268-1272`）；
* 窗口一缩，"等到就成功"就变成"等不到就抛错"（上层 `_record_failure` →
  `retry_list` → 整轮重来）。

本文件钉死的口径：**单次封顶 3s 不动、总预算 ≥90s**（33 次尝试 / 实睡
87.1s ≥ 旧 86.5s），配置键 `database.duckdb_write_lock_total_budget_seconds`。

## P2-2：统计行跨线程串账

`写锁等待: 重试 N 次 / 累计 X / 最长 Y` 原来是**实例级共享**的一份计数器，
而 `flush_write_wait_summary()` 会清零 —— 多线程各跑一轮时"谁先结束谁清空"，
重试次数会被记到别人名下或整段吞掉。现在按线程独立（`threading.local`），
本文件钉住"两个线程各 2 次重试 → 各自汇总 2 次，不是 4 次"。

## P2-4：两份 `default.yaml` 无同步守卫

`config/default.yaml`（源码读取）与 `app/resources/config/default.yaml`
（wheel/安装版兜底副本）靠人工 `scripts/sync_packaged_config.py --check`
保证一致，测试里没有守卫。reports/135 就是这份副本漂移到 93 行、把内存从
8GB 砍到 2GB 的发布事故。本文件把它钉成"逐字节相等 + 漂移时给 diff"。

证据：`.planning/review-20261208/REVIEW.md` P1-5 / P2-2 / P2-4。
"""

from __future__ import annotations

import difflib
import logging
import threading
import time
from pathlib import Path

import pytest

from app.core.storage import duckdb_store as store_module
from app.core.storage.duckdb_store import DuckDBStore, _write_retry_plan

LOG = logging.getLogger(store_module.__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 旧曲线 `(0.5,1,2,3,4,5,6,8,10,12,15,20)` 共 12 次 / 86.5s。
#: 新总窗口**不得短于它** —— 这就是 P1-5 的红线（57.1s 是回归）。
_LEGACY_WINDOW_SECONDS = 86.5

#: P1-5 要求的总预算下限（配置键 `database.duckdb_write_lock_total_budget_seconds`）。
_MIN_TOTAL_BUDGET_SECONDS = 90.0


class _FakeConn:
    """`_connect_writer()` 成功时返回的占位连接（只需要能 close）。"""

    def close(self) -> None:
        pass


def _always_locked(_path: str, **_kwargs: object) -> object:
    """模拟"另一个进程一直持有只读句柄"（Windows 共享违规）。"""
    raise OSError("another program is using this file")


class _FakeClock:
    """把 `duckdb_store.time` 换成可控时钟：`sleep` 只记账不真睡。

    直接给 `store_module.time` 整体换对象（而不是 monkeypatch 真 `time.sleep`）
    是为了**本模块自己的** `time.monotonic()` 也一起可控：这样才能在毫秒内
    走完"进程内排队 30s + 外部退避 87.1s"的完整路径。
    """

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def time(self) -> float:
        # `_write_lock()` 写锁文件时用得到；直通真实墙钟，别造出未来时间戳。
        return time.time()


def _plan_for(store: DuckDBStore) -> tuple[float, ...]:
    """按 **store 实际生效的配置**（不是模块常量）重建等待序列。"""
    return _write_retry_plan(
        initial=store._write_retry_initial,
        cap=store._write_retry_cap,
        budget=store._write_retry_budget,
    )


# ---------------------------------------------------------------------------
# 1) P1-5：总预算 ≥90s、单次封顶 3s，且真实 sleep 序列 == 计划
# ---------------------------------------------------------------------------


def test_total_budget_covers_the_old_window_while_single_wait_stays_capped(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """预算 ≥90s / 单次 ≤3s / 实睡总和 ≥ 旧 86.5s（57.1s 那种收紧是回归）。"""
    # 配置真的接到了代码上（`database.duckdb_write_lock_total_budget_seconds`）：
    # 若只改了模块常量而 yaml 没接，这里会当场露馅。
    assert duckdb_store._write_retry_budget >= _MIN_TOTAL_BUDGET_SECONDS, (
        f"总预算 {duckdb_store._write_retry_budget}s < {_MIN_TOTAL_BUDGET_SECONDS}s："
        "慢查询/长事务（archive COPY+sha256、indicators/extended 全量重建）"
        "在 57–86s 之间释放时会提前抛错"
    )
    assert duckdb_store._write_retry_cap == pytest.approx(3.0)

    plan = _plan_for(duckdb_store)
    assert plan[:5] == (0.1, 0.2, 0.4, 0.8, 1.6), plan[:5]
    assert max(plan) == pytest.approx(3.0), plan
    assert list(plan) == sorted(plan)
    assert all(delay > 0 for delay in plan)
    # 预算内不会超支，但**覆盖窗口**必须不短于旧曲线（P1-5 的红线）。
    assert sum(plan) <= duckdb_store._write_retry_budget + 1e-9, sum(plan)
    assert sum(plan) >= _LEGACY_WINDOW_SECONDS, (
        f"新窗口 {sum(plan):.1f}s < 旧曲线 {_LEGACY_WINDOW_SECONDS}s"
    )
    assert len(plan) > 12, f"比旧曲线还疏：{len(plan)} 次"

    # 真跑一遍失败路径：sleep 序列必须与计划**逐项相同**（不是别处又改了曲线）。
    clock = _FakeClock()
    monkeypatch.setattr(store_module, "time", clock)
    monkeypatch.setattr(store_module, "_store_connect", _always_locked)

    with (
        caplog.at_level(logging.WARNING, logger=store_module.__name__),
        pytest.raises(OSError, match="another program is using this file"),
    ):
        duckdb_store._connect_writer()
    snapshot = duckdb_store.flush_write_wait_summary()

    assert list(clock.sleeps) == list(plan), (len(clock.sleeps), len(plan))
    assert sum(clock.sleeps) >= _LEGACY_WINDOW_SECONDS, sum(clock.sleeps)
    assert snapshot is not None
    assert snapshot.total_wait == pytest.approx(sum(plan))


# ---------------------------------------------------------------------------
# 2) 可见性不许回退：WARNING 条数 == 重试次数（每条重试各一条）
# ---------------------------------------------------------------------------


def test_every_retry_logs_exactly_one_warning(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """3 次重试 → 3 条 WARNING、3 次计数；不许静默等待。"""
    remaining = {"n": 3}

    def flaky_connect(_path: str, **_kwargs: object) -> object:
        if remaining["n"] > 0:
            remaining["n"] -= 1
            raise OSError("another program is using this file")
        return _FakeConn()

    monkeypatch.setattr(store_module, "_store_connect", flaky_connect)
    monkeypatch.setattr(store_module.time, "sleep", lambda _seconds: None)

    with caplog.at_level(logging.WARNING, logger=store_module.__name__):
        conn = duckdb_store._connect_writer()
        conn.close()
        snapshot = duckdb_store.flush_write_wait_summary()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3, [r.getMessage() for r in warnings]
    assert snapshot is not None
    assert snapshot.retries == 3, snapshot.summary_line()
    # 口径闭环：统计行里的"重试 N 次" == 运维能在日志里数到的 WARNING 条数。
    assert len(warnings) == snapshot.retries
    for record in warnings:
        message = record.getMessage()
        assert "写连接被占用" in message
        assert "已等" in message and "下次再等" in message
        assert "another program is using this file" in message


# ---------------------------------------------------------------------------
# 3) 进程内排队预算（30s）与外部锁预算（90s）各自独立
# ---------------------------------------------------------------------------


def test_local_queue_budget_never_eats_the_external_window(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """排队烧满 30s 后回到外部曲线：**外部窗口仍是完整的 87.1s**（不被抵扣）。"""
    clock = _FakeClock()

    def drained_timeout(timeout: float) -> bool:
        # 排队真的等满了自己的预算，且一个读连接也没归还 → 超时。
        clock.now += max(0.0, timeout)
        return False

    monkeypatch.setattr(store_module, "time", clock)
    monkeypatch.setattr(store_module, "_store_connect", _always_locked)
    # 伪造成"自家读连接挡路"（真起读连接也行，但这样能把 30s 排队压成 0 秒）。
    monkeypatch.setattr(
        store_module, "_is_in_process_open_conflict", lambda _error: True,
    )
    monkeypatch.setattr(
        store_module, "_wait_local_readers", lambda _key, timeout: drained_timeout(timeout),
    )
    monkeypatch.setattr(duckdb_store, "_invalidate_read_caches", lambda **_kw: None)

    with caplog.at_level(logging.WARNING, logger=store_module.__name__):
        with pytest.raises(OSError):
            duckdb_store._connect_writer()
        snapshot = duckdb_store.flush_write_wait_summary()

    plan = _plan_for(duckdb_store)
    assert snapshot is not None
    # 排队只花自己的 30s 预算，而且只排了一次（预算被扣光后转外部退避）。
    assert snapshot.local_queue_waits == 1, snapshot.summary_line()
    assert duckdb_store._write_local_queue < _LEGACY_WINDOW_SECONDS
    # 关键断言：30s 的进程内排队**没有**从外部窗口里扣掉时间 ——
    # 外部 sleep 序列仍是完整计划（57.1s 那种被抵扣的形态会在这里露出来）。
    assert list(clock.sleeps) == list(plan), (len(clock.sleeps), len(plan))
    assert sum(clock.sleeps) >= _LEGACY_WINDOW_SECONDS, sum(clock.sleeps)
    # 汇总口径：外部等待 + 进程内排队（两者相加才是"为拿写连接空等了多久"），
    # 但它们各自记账、互不抵扣。
    assert snapshot.total_wait == pytest.approx(sum(plan) + duckdb_store._write_local_queue)
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("进程内排队" in message for message in messages), messages
    assert any("排队超时，转外部退避" in message for message in messages), messages


# ---------------------------------------------------------------------------
# 4) P2-2：统计行按线程独立，不串账
# ---------------------------------------------------------------------------


def test_write_wait_stats_do_not_bleed_across_threads(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """两个线程各 2 次重试 → 各自汇总 2 次（共享账本会是 4 次 / 0 次）。"""
    per_thread = threading.local()

    def flaky_connect(_path: str, **_kwargs: object) -> object:
        seen = getattr(per_thread, "n", 0) + 1
        per_thread.n = seen
        if seen <= 2:
            raise OSError("another program is using this file")
        return _FakeConn()

    monkeypatch.setattr(store_module, "_store_connect", flaky_connect)
    monkeypatch.setattr(store_module.time, "sleep", lambda _seconds: None)

    # 两个线程都**累计完**才去 flush：共享账本下"谁先结束谁清空"会被抓个正着。
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def worker(name: str) -> None:
        try:
            duckdb_store._connect_writer().close()
            barrier.wait(timeout=20)
            results[name] = duckdb_store.flush_write_wait_summary()
        except BaseException as error:  # noqa: BLE001 - 线程里的异常要带回主线程
            errors.append(error)

    with caplog.at_level(logging.INFO, logger=store_module.__name__):
        threads = [
            threading.Thread(target=worker, args=(name,), name=name)
            for name in ("vd-wait-t1", "vd-wait-t2")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert errors == []
    assert set(results) == {"vd-wait-t1", "vd-wait-t2"}, results
    for name, snapshot in results.items():
        assert snapshot is not None, f"{name} 拿不到自己的汇总（被别人清空了？）"
        assert snapshot.retries == 2, f"{name}: {snapshot.summary_line()}"
        assert snapshot.total_wait == pytest.approx(0.3)  # 0.1 + 0.2
    lines = sorted(
        r.getMessage() for r in caplog.records if "写锁等待" in r.getMessage()
    )
    assert lines == ["写锁等待: 重试 2 次 / 累计 0.3s / 最长 0.2s"] * 2, lines
    # 主线程的账本必须干净：别的线程的重试一次都不许记进来。
    assert duckdb_store._write_wait_stats.retries == 0
    assert duckdb_store._write_wait_stats.total_wait == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 5) P2-4：两份 default.yaml 必须逐字节一致（不一致时给 diff）
# ---------------------------------------------------------------------------


def test_packaged_default_yaml_is_byte_identical_to_repo_default_yaml() -> None:
    """打包兜底副本 <= 仓库配置（构建期同步），测试里也要有守卫。"""
    repo_config = _PROJECT_ROOT / "config" / "default.yaml"
    packaged_config = _PROJECT_ROOT / "app" / "resources" / "config" / "default.yaml"

    assert repo_config.is_file(), f"仓库配置缺失: {repo_config}"
    assert packaged_config.is_file(), f"打包兜底配置缺失: {packaged_config}"

    source = repo_config.read_bytes()
    packaged = packaged_config.read_bytes()
    if source != packaged:
        diff = "".join(
            difflib.unified_diff(
                source.decode("utf-8", "replace").splitlines(keepends=True),
                packaged.decode("utf-8", "replace").splitlines(keepends=True),
                fromfile="config/default.yaml（源，只改这里）",
                tofile="app/resources/config/default.yaml（打包副本，生成物）",
                n=2,
            )
        )
        pytest.fail(
            "两份 default.yaml 已漂移：安装版会用到过期/被禁止的配置"
            "（reports/135：副本曾把内存 8GB 砍成 2GB、把 cninfo 分红塞回来）。\n"
            "修复：uv run --locked python scripts/sync_packaged_config.py\n"
            "（--check 只比较，永不写）\n"
            f"字节数 source={len(source)} / packaged={len(packaged)}\n"
            f"{diff[:4000]}"
        )
