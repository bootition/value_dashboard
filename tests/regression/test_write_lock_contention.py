"""写锁竞争治理（2026-12-08 更新的"长时间停顿"修复 C）。

## 现场（已核实）

`data/logs/auto-update-child.log` 当天 **24 次**
`写连接被占用，等待后重试（第 N/12 次，已等 X.Xs，下次再等 Y.Ys）`，
其中两段各连败 10 次：14:15:29→14:16:30（61.5s）、14:20:29→14:21:28（60.1s）。
旧曲线 `(0.5,1,2,3,4,5,6,8,10,12,15,20)` 共 86.5s，**≈49.5s 是纯 sleep**，
而尾巴 12+15+20=47s 全落在"最后一次失败之后"。

## 抢锁的是谁（本文件的判据来源）

* 同进程持只读连接 + 开读写连接 → DuckDB 抛
  `ConnectionException: Can't open a connection to same database file with a
  different configuration`（不是 IO Error）；
* **另一个进程**持只读句柄 → `IO Error: Cannot open file ... 另一个程序正在
  使用此文件`（Windows 共享违规）。生产日志里那 24 条都是后者 ⇒ 抢锁的是
  **别的进程**（Web 进程的 open-per-query 只读连接），不是更新子进程自己
  的写线程（价格写入在主线程串行，抓取线程从不碰写连接）。

因此治理分两条互不干扰的路径：

1. **持锁者=本进程** → 进程内排队（关自家缓存只读连接 + 条件变量等在读
   查询归还），不按"外部持锁"睡 0.5→20s，也不吃 90s 外部预算；
2. **持锁者=外部进程** → 指数退避 0.1s 起、**3s 封顶**、**总预算 90s**
   （33 次尝试 / 实睡 87.1s，覆盖旧曲线 12 次 86.5s 的窗口；单次仍是 3s
   封顶 —— 见审查 P1-5），且**每条重试仍各打一条 WARNING**
   （`test_writer_connect_retry_visibility.py` 钉住的可见性不许回退）。

另外每轮等待结束打一行 `写锁等待: 重试 N 次 / 累计 X.Xs / 最长 Y.Ys`。
"""

from __future__ import annotations

import logging
import threading
import time

import pytest

from app.core.storage import duckdb_store as store_module
from app.core.storage.duckdb_store import (
    DuckDBStore,
    DuckDBWriteLockError,
    _local_read_count,
    _write_retry_plan,
)

LOG = logging.getLogger(store_module.__name__)

#: 允许出现的"密集重试"最长单次等待（进程内排队轮询口径）。
_LOCAL_POLL_CEILING = 0.05


def test_in_process_reader_queues_locally_instead_of_external_backoff(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """本进程持只读连接时，第二次获取必须走**进程内排队**。

    判据（任一不满足都说明退回到了"外部持锁退避"）：
    * 计数落在 ``local_queue_waits``（不是普通 retries）；
    * 全程没有 0.1s 以上的外部退避 sleep；
    * 日志明说"本进程的读连接占用，进程内排队"。
    """
    sleeps: list[float] = []
    monkeypatch.setattr(store_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    holding = threading.Event()
    release = threading.Event()

    def hold_read_connection() -> None:
        # 真只读连接：这是"自己人挡路"的成因，也是 _local_read_count 的登记点。
        with duckdb_store.read_connection() as conn:
            conn.execute("SELECT 1").fetchall()
            holding.set()
            release.wait(timeout=20)

    reader = threading.Thread(target=hold_read_connection, name="vd-test-reader", daemon=True)
    reader.start()
    assert holding.wait(timeout=10), "读连接没建起来"

    def release_once_queued() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if duckdb_store._write_wait_stats.local_queue_waits >= 1:
                release.set()
                return
            time.sleep(0.005)
        release.set()  # 兜底：绝不把主线程永久挂住

    releaser = threading.Thread(target=release_once_queued, name="vd-test-releaser", daemon=True)
    releaser.start()

    try:
        with caplog.at_level(logging.WARNING, logger=store_module.__name__):
            conn = duckdb_store._connect_writer()
        conn.close()
    finally:
        release.set()
        reader.join(timeout=10)
        releaser.join(timeout=10)

    stats = duckdb_store._write_wait_stats
    assert stats.retries == 1, stats.summary_line()
    assert stats.local_queue_waits == 1, stats.summary_line()
    # 进程内排队不睡外部退避（0.1/0.2/0.4…），实测排队时长也不该计入外部预算。
    assert all(delay <= _LOCAL_POLL_CEILING for delay in sleeps), sleeps
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("本进程的读连接占用，进程内排队" in message for message in messages), messages
    assert not any("写连接被占用，等待后重试" in message for message in messages), messages
    assert _local_read_count(duckdb_store._path_key) == 0


def test_backoff_plan_is_dense_capped_and_within_budget() -> None:
    """新曲线的硬指标：0.1 起、3s 封顶、总和不超 90s（33 次 / 87.1s），且比旧 12 次更密。"""
    plan = _write_retry_plan()

    assert plan[:5] == (0.1, 0.2, 0.4, 0.8, 1.6)
    assert max(plan) == pytest.approx(3.0)
    assert sum(plan) <= 90.0 + 1e-9
    # 旧曲线 12 次≈86s；新曲线预算内必须能试更多次（密集重试），但不能无限。
    assert 12 < len(plan) <= 40
    assert list(plan) == sorted(plan), "退避必须单调不减"
    # 尾巴不许再出现 15/20s 那种"锁早放了我们还在睡"的长等待。
    assert all(delay <= 3.0 for delay in plan)
    # 每次重试都要真的等待（0 延迟的忙等会把 CPU 打满）。
    assert all(delay > 0 for delay in plan)


def test_connect_writer_uses_new_curve_and_keeps_every_warning(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """真跑一遍失败路径：sleep 序列 == 计划，重试次数 == WARNING 条数。"""
    sleeps: list[float] = []
    monkeypatch.setattr(
        store_module.time, "sleep", lambda seconds: sleeps.append(seconds),
    )
    attempts = {"n": 0}

    def always_locked(path, **kwargs):
        attempts["n"] += 1
        raise OSError("another program is using this file")

    monkeypatch.setattr(store_module, "_store_connect", always_locked)

    with (
        caplog.at_level(logging.WARNING, logger=store_module.__name__),
        pytest.raises(OSError, match="another program is using this file"),
    ):
        duckdb_store._connect_writer()

    plan = _write_retry_plan()
    assert list(sleeps) == list(plan)
    assert sum(sleeps) <= 90.0 + 1e-9
    assert attempts["n"] == len(plan) + 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    # 可见性契约（test_writer_connect_retry_visibility.py）：每条重试一条 WARNING。
    assert len(warnings) == len(plan)
    for record in warnings:
        message = record.getMessage()
        assert "写连接被占用" in message
        assert "已等" in message and "下次再等" in message
        assert "another program is using this file" in message


def test_write_wait_summary_line_reports_three_retries(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """3 次重试 → 汇总行数字必须准确（0.1+0.2+0.4=0.7s，最长 0.4s）。"""
    calls = {"n": 0}

    class FakeConn:
        def close(self) -> None:  # pragma: no cover - 只是让调用点能收尾
            pass

    def flaky_connect(path, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise OSError("another program is using this file")
        return FakeConn()

    monkeypatch.setattr(store_module, "_store_connect", flaky_connect)
    monkeypatch.setattr(store_module.time, "sleep", lambda _seconds: None)

    with caplog.at_level(logging.INFO, logger=store_module.__name__):
        duckdb_store._connect_writer().close()
        snapshot = duckdb_store.flush_write_wait_summary()

    assert snapshot is not None
    assert snapshot.retries == 3
    assert snapshot.total_wait == pytest.approx(0.7)
    assert snapshot.max_wait == pytest.approx(0.4)
    assert snapshot.local_queue_waits == 0
    lines = [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.INFO and "写锁等待" in r.getMessage()
    ]
    assert lines == ["写锁等待: 重试 3 次 / 累计 0.7s / 最长 0.4s"], lines
    # 打完即清零：没重试的下一轮不再重复刷同一行。
    assert duckdb_store.flush_write_wait_summary() is None


def test_write_path_auto_flushes_summary_after_lock_released(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """写路径收尾自动打汇总行，且**在写锁释放之后**（不占写窗口）。"""
    calls = {"n": 0}
    real_connect = store_module._store_connect
    lock_seen: list[bool] = []

    def flaky_connect(path, **kwargs):
        # 第一次故意失败，之后回到真实连接。
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("another program is using this file")
        return real_connect(path, **kwargs)

    monkeypatch.setattr(store_module, "_store_connect", flaky_connect)
    monkeypatch.setattr(store_module.time, "sleep", lambda _seconds: None)

    with caplog.at_level(logging.INFO, logger=store_module.__name__):
        with duckdb_store.transaction():
            lock_seen.append(duckdb_store._lock_path.exists())
        lock_released_when_logged = not duckdb_store._lock_path.exists()

    assert lock_seen == [True], "事务期间必须真的持有应用级写锁（单写者语义不变）"
    assert lock_released_when_logged
    lines = [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.INFO and "写锁等待" in r.getMessage()
    ]
    assert lines == ["写锁等待: 重试 1 次 / 累计 0.1s / 最长 0.1s"], lines


def test_same_thread_read_then_write_fails_fast_instead_of_self_waiting(
    duckdb_store: DuckDBStore, monkeypatch, caplog,
) -> None:
    """同线程嵌套「读→写」不可能等到自己：必须立刻抛，而不是空转 86s。"""
    sleeps: list[float] = []
    monkeypatch.setattr(store_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    with duckdb_store.read_connection() as conn:
        conn.execute("SELECT 1").fetchall()
        with (
            caplog.at_level(logging.WARNING, logger=store_module.__name__),
            pytest.raises(Exception, match="different configuration"),
        ):
            duckdb_store._connect_writer()

    assert sleeps == []
    assert duckdb_store._write_wait_stats.retries == 0
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("本线程" in message and "自等" in message for message in messages), messages


def test_retry_policy_settings_are_read_from_config(duckdb_store: DuckDBStore) -> None:
    """曲线是**可配置**的（运维调参不必改代码），但非法值必须回落默认。"""
    assert duckdb_store._write_retry_initial > 0
    assert duckdb_store._write_retry_cap >= duckdb_store._write_retry_initial
    assert 0 < duckdb_store._write_retry_budget <= 90.0
    assert 0 < duckdb_store._write_local_queue <= 30.0
    # 0 / 负数 / 非数字一律回落默认：绝不允许配置笔误把写重试变成零重试。
    assert DuckDBStore._load_seconds_setting("no_such_key", 2.5) == pytest.approx(2.5)


def test_write_lock_is_still_single_writer(duckdb_store: DuckDBStore) -> None:
    """数据安全语义不变：同一时刻只有一个写者（第二把锁零等待直接失败）。"""
    acquired = threading.Event()
    release = threading.Event()

    def hold_write_lock() -> None:
        with duckdb_store._write_lock():
            acquired.set()
            release.wait(timeout=20)

    holder = threading.Thread(target=hold_write_lock, name="vd-test-writer", daemon=True)
    holder.start()
    assert acquired.wait(timeout=10), "写锁没拿到"

    try:
        with (
            pytest.raises(DuckDBWriteLockError),
            duckdb_store._write_lock(timeout=0.0),
        ):
            pytest.fail("同一进程内不该有第二个写者")
    finally:
        release.set()
        holder.join(timeout=10)

    assert not duckdb_store._lock_path.exists(), "释放后不得留下锁文件"
