"""内容纪元推进必须在 `.duckdb.write.lock` 释放之后（reports/202 H2）。

`content_epoch.bump()` 内部会拿 SQLite `BEGIN IMMEDIATE`（timeout=5s）；
它原先在 `DuckDBStore.write_connection()/transaction()` 的写锁块**内**执行。
反向路径 `scripts/*` 的 `exclusive_update → write_connection` 会先拿应用级
写锁再等 SQLite，于是两边可以互相等满 5s 超时（有界环）：表现为"偶发 5s
卡顿 + 假失败"。

本用例用 monkeypatch 记录 `bump` 被调用的一瞬间写锁文件是否还存在，并断言：
1. 两条写路径成功时都仍然只 bump 一次（语义不变、纪元真的 +1）；
2. bump 发生在写锁释放之后；
3. bump 抛错/返回 None 不会让原本成功的写失败，只留 WARNING；
4. 失败的写不 bump。
"""

from __future__ import annotations

import logging

import pytest

from app.core.storage import content_epoch
from app.core.storage.duckdb_store import DuckDBStore

BumpCall = dict[str, object]


def _record_bumps(
    monkeypatch: pytest.MonkeyPatch,
    store: DuckDBStore,
    *,
    result: int | None = 1,
    error: Exception | None = None,
) -> list[BumpCall]:
    """把 content_epoch.bump 换成记录器；返回调用记录列表。"""
    calls: list[BumpCall] = []

    def fake_bump(sqlite_path: object, reason: str = "") -> int | None:
        calls.append({
            "reason": reason,
            "write_lock_held": store._lock_path.exists(),
            "sqlite_path": sqlite_path,
        })
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(content_epoch, "bump", fake_bump)
    return calls


def test_write_connection_bumps_after_releasing_write_lock(
    duckdb_store: DuckDBStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_bumps(monkeypatch, duckdb_store)

    with duckdb_store.write_connection() as conn:
        conn.execute("SELECT 1")
        # 前提：写锁确实在块内持有，否则本用例没有区分力。
        assert duckdb_store._lock_path.exists()

    assert [call["reason"] for call in calls] == ["duckdb_write"]
    assert calls[0]["write_lock_held"] is False
    assert not duckdb_store._lock_path.exists()


def test_transaction_bumps_after_releasing_write_lock(
    duckdb_store: DuckDBStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_bumps(monkeypatch, duckdb_store)

    with duckdb_store.transaction() as conn:
        conn.execute("SELECT 1")
        assert duckdb_store._lock_path.exists()

    assert [call["reason"] for call in calls] == ["duckdb_transaction"]
    assert calls[0]["write_lock_held"] is False
    assert not duckdb_store._lock_path.exists()


def test_failed_transaction_does_not_bump(
    duckdb_store: DuckDBStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_bumps(monkeypatch, duckdb_store)

    with (
        pytest.raises(RuntimeError, match="boom"),
        duckdb_store.transaction() as conn,
    ):
        conn.execute("SELECT 1")
        raise RuntimeError("boom")

    assert calls == []
    assert not duckdb_store._lock_path.exists()


def test_bump_exception_does_not_fail_successful_write(
    duckdb_store: DuckDBStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = _record_bumps(monkeypatch, duckdb_store, error=RuntimeError("sqlite busy"))

    with (
        caplog.at_level(logging.WARNING),
        duckdb_store.write_connection() as conn,
    ):
        conn.execute("SELECT 1")

    assert len(calls) == 1
    assert "内容纪元推进异常" in caplog.text
    assert "fail-open" in caplog.text


def test_bump_none_does_not_fail_successful_write(
    duckdb_store: DuckDBStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = _record_bumps(monkeypatch, duckdb_store, result=None)

    with (
        caplog.at_level(logging.WARNING),
        duckdb_store.transaction() as conn,
    ):
        conn.execute("SELECT 1")

    assert len(calls) == 1
    assert "内容纪元推进失败" in caplog.text


def test_epoch_still_advances_on_both_write_paths(
    duckdb_store: DuckDBStore, sqlite_store: object,
) -> None:
    """语义不变：真实 bump 路径下写成功仍然让内容纪元 +1。"""
    sqlite_path = duckdb_store._path_set.sqlite_path

    before = content_epoch.current(sqlite_path)
    with duckdb_store.write_connection() as conn:
        conn.execute("SELECT 1")
    after_write = content_epoch.current(sqlite_path)
    assert after_write == before + 1

    with duckdb_store.transaction() as conn:
        conn.execute("SELECT 1")
    assert content_epoch.current(sqlite_path) == after_write + 1

    # sqlite_store 只负责把 data_refresh_state 表建出来；显式引用避免
    # 参数被 ruff 当成未使用。
    assert sqlite_store is not None
