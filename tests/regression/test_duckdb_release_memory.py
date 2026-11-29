"""`DuckDBStore.release_memory()` 的契约钉子（2026-11-28 内存专项）。

背景（主控实测，Web 进程 PID 49884）：每轮自动更新后的「筛选就绪体检预热」
把峰值工作集推到 6775 MB / 峰值私有 7686 MB；预热跑完工作集回落到 428 MB，
但私有内存停在 1.38 GB 不归还。`release_memory()` 就是在 post_update 预热
之后显式收尾的那一下（gc → CHECKPOINT → gc）。

本文件钉死三条**不能靠"记得"保证**的性质：

1. **正常路径真的能 CHECKPOINT**：返回 dict 且 ``checkpoint_ok is True``
   —— 否则主控拿到的永远是"尽力了但没做成"，改动等于没生效；
2. **任何内部错误都不抛出**：底层连接已关闭 / execute 直接抛异常时，
   仍返回同形 dict，只是 ``checkpoint_ok is False``（这是它被放进后台
   维护线程的唯一理由 —— 内存回收失败绝不能把维护线程带崩）；
3. **不推进 content_epoch**：回收内存若顺手 bump 了纪元，刚预热好的筛选
   就绪指纹立刻失效 → 一次"省内存"换 20-80 s 的体检重算（等于把上一个
   修复的收益抹掉）。CHECKPOINT 走 ``_store_connect``、不经 `write_connection()`
   正是为了这一点。

构造方式照抄 `tests/regression/test_duckdb_write_lock.py`：用 ``duckdb_store``
fixture（tmp_path 下的独立库文件，**绝不碰 data/ 正式库**）。
"""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from app.core.storage import content_epoch
from app.core.storage import duckdb_store as duckdb_store_module
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.sqlite_store import SQLiteStore

_RESULT_KEYS = {"gc_collected", "checkpoint_ok"}


def test_release_memory_checkpoints_and_is_idempotent(duckdb_store: DuckDBStore) -> None:
    """正常路径：返回 dict、checkpoint_ok 为 True、可重复调用且不动数据。"""
    duckdb_store.write_query("CREATE TABLE release_memory_probe(value INTEGER)")
    duckdb_store.write_query("INSERT INTO release_memory_probe VALUES (1), (2)")

    result = duckdb_store.release_memory()

    assert isinstance(result, dict)
    assert set(result) == _RESULT_KEYS, f"返回键必须稳定：{result!r}"
    assert isinstance(result["gc_collected"], int)
    assert result["gc_collected"] >= 0
    assert result["checkpoint_ok"] is True, f"空/小库上 CHECKPOINT 必须成功：{result!r}"

    # 幂等：再调一次仍成功，且库内容与可读性都不受影响
    assert duckdb_store.release_memory()["checkpoint_ok"] is True
    assert duckdb_store.read_query(
        "SELECT count(*) AS c FROM release_memory_probe"
    ) == [{"c": 2}]


def test_release_memory_does_not_bump_content_epoch(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    """回收内存不得让筛选就绪指纹失效（否则等于换回一次 20-80 s 体检）。"""
    # sqlite_store 只是为了让同一份 tmp sqlite 里**真的有** data_refresh_state 表
    # （纪元就记在那儿）；本用例不碰它的内容。
    sqlite_path = sqlite_store.paths.sqlite_path
    content_epoch.bump(sqlite_path, reason="test_release_memory")
    before = content_epoch.current(sqlite_path)
    assert before > 0, "前置条件：纪元必须已被写入，否则本断言会退化成 0==0 的假绿"

    duckdb_store.release_memory()

    assert content_epoch.current(sqlite_path) == before


def test_release_memory_survives_already_closed_connection(
    duckdb_store: DuckDBStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """底层连接已关闭：不抛异常，只是 checkpoint_ok 为 False。"""
    real_connect = duckdb.connect

    def _connect_then_close(database: Any, *args: Any, **kwargs: Any) -> Any:
        conn = real_connect(database, *args, **kwargs)
        conn.close()
        return conn

    monkeypatch.setattr(duckdb_store_module, "_store_connect", _connect_then_close)

    result = duckdb_store.release_memory()

    assert isinstance(result, dict)
    assert set(result) == _RESULT_KEYS
    assert result["checkpoint_ok"] is False


def test_release_memory_survives_execute_raising(
    duckdb_store: DuckDBStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute 直接抛异常（含 close 也抛）：照样返回 dict，绝不冒泡。"""

    class _ExplodingConnection:
        def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("boom: CHECKPOINT 不可用")

        def close(self) -> None:
            raise RuntimeError("boom: close 也不可用")

    monkeypatch.setattr(
        duckdb_store_module, "_store_connect", lambda *_a, **_k: _ExplodingConnection(),
    )

    result = duckdb_store.release_memory()

    assert isinstance(result, dict)
    assert set(result) == _RESULT_KEYS
    assert result["checkpoint_ok"] is False
    # 回收内存失败后 store 必须仍然可用（写锁已被正确释放）
    monkeypatch.undo()
    assert duckdb_store.read_query("SELECT 1 AS ok") == [{"ok": 1}]
