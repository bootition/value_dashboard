"""reports/197 §2：源侧历史更短时，全历史替换必须**降级为合并**，不许判失败。

事故形态：`_assert_price_full_replace_safe` 把"远端历史起点晚于本地最早日期"判成
失败，于是 600801 / 600826 / 600838 每次除权触发全历史重拉都抛 ValueError →
进 `retry_list` → 调度器看到"有到期重试"就整轮重跑 67 分钟。守卫本身是对的
（1994 年的老历史不能丢），错的是"把合并处理不了的情况叫失败"。

新的判定表（本文件逐行钉住）：

| 远端响应 | 结论 |
|---|---|
| 行数 < 本地 × `_PRICE_FULL_REPLACE_MIN_RATIO`（疑似截断/坏包） | 仍然 `ValueError`（fail-closed） |
| 一条 `trade_date` 都没有 | 仍然 `ValueError` |
| `min(remote) > 本地最早`（源侧本来就没更早的） | 返回 `False` + WARNING → upsert 合并 |
| 覆盖到本地最早（`<=`） | 返回 `True` → 可以整段替换 |

合并语义：写完后本地 1994-01-03 的老行还在，远端 2000 年的新行也进来了；
逐股事务路径（`_persist_price_pair_in_connection`）与批量事务路径
（`_persist_price_replace_group_in_connection`）两条都必须如此，否则生产日志里
"价格全历史批量事务失败 … 回退逐股事务" 之后仍然整只失败。
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime

import pytest

from app.core.adapters.base import FetchResult, SourceMetadata
from app.core.update import IncrementalUpdater
from tests.support.seed import Seed

CODE = "600801"
CODE_SAFE = "600826"
#: 本地老历史：1994-01-03 起 10 行（正是 logs 里 600801 的最早日期）
LOCAL_DATES = [f"1994-01-{day:02d}" for day in range(3, 13)]
#: 远端只给 2000-01-01 起的 10 行：行数够（不触发 ratio 守卫），但起点更晚
REMOTE_DATES = [f"2000-01-{day:02d}" for day in range(1, 11)]
PRICE_TABLES = ("price_daily_raw", "price_daily_qfq")


def _price_result(dates: list[str | None], close: float = 10.0) -> FetchResult:
    payload = ("prices:" + ",".join(str(date) for date in dates)).encode()
    return FetchResult(
        data=[
            {"trade_date": trade_date, "close": close, "volume": 100.0}
            for trade_date in dates
        ],
        metadata=SourceMetadata(
            source="local_cache",
            fetch_time=datetime.now(UTC),
            raw_response_hash=hashlib.sha256(payload).hexdigest(),
            confidence="strict",
        ),
        raw_response=payload,
    )


def _seed_local_history(store, code: str = CODE) -> None:
    Seed(store).stock(code, name="x", exchange="SHSE", is_listed=True)
    for table in PRICE_TABLES:
        Seed(store).prices(code, [(date, 9.0) for date in LOCAL_DATES], table=table)


def _local_dates(store, table: str, code: str = CODE) -> list[str]:
    rows = store.read_query(
        f"SELECT CAST(trade_date AS VARCHAR) AS trade_date FROM {table} "
        "WHERE stock_code = ? ORDER BY trade_date",
        [code],
    )
    return [row["trade_date"] for row in rows]


def test_guard_returns_false_when_remote_history_starts_later(duckdb_store) -> None:
    """④ 的反面 + ② 的落点：起点更晚 → 返回 False（不抛错），并留 WARNING。"""
    _seed_local_history(duckdb_store)
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    with duckdb_store.transaction() as connection:
        verdict = updater._assert_price_full_replace_safe(
            connection, "price_daily_qfq", "price_daily_qfq", CODE,
            _price_result(REMOTE_DATES),
        )
    assert verdict is False, "源侧历史更短是合并信号，不是失败"


@pytest.mark.parametrize(
    "dates",
    [
        ["1990-01-02", "1990-01-03", *LOCAL_DATES],  # 起点早于本地 → 覆盖得更全
        LOCAL_DATES,  # 起点与本地相同 → 刚好覆盖
    ],
    ids=["starts-earlier", "starts-equal"],
)
def test_guard_returns_true_when_remote_covers_local_history(duckdb_store, dates) -> None:
    """远端起点早于或等于本地最早日期 → 返回 True（允许整段替换）。"""
    _seed_local_history(duckdb_store)
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    with duckdb_store.transaction() as connection:
        verdict = updater._assert_price_full_replace_safe(
            connection, "price_daily_qfq", "price_daily_qfq", CODE,
            _price_result(dates),
        )
    assert verdict is True


def test_guard_still_fails_closed_when_remote_rows_are_truncated(duckdb_store) -> None:
    """远端只有本地的 10%（< ratio）→ 疑似源侧截断/坏包，仍然 ValueError。"""
    _seed_local_history(duckdb_store)
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    truncated = _price_result(REMOTE_DATES[:1])
    with duckdb_store.transaction() as connection, pytest.raises(ValueError, match="truncated"):
        updater._assert_price_full_replace_safe(
            connection, "price_daily_qfq", "price_daily_qfq", CODE, truncated,
        )


def test_guard_still_fails_closed_when_remote_has_no_trade_date(duckdb_store) -> None:
    """远端 trade_date 全空 → 行数够也不能当真，仍然 ValueError。"""
    _seed_local_history(duckdb_store)
    updater = IncrementalUpdater.__new__(IncrementalUpdater)
    empty_dates = _price_result([None] * len(LOCAL_DATES))
    with duckdb_store.transaction() as connection, pytest.raises(
        ValueError, match="no trade_date",
    ):
        updater._assert_price_full_replace_safe(
            connection, "price_daily_qfq", "price_daily_qfq", CODE, empty_dates,
        )


def test_per_stock_full_replace_keeps_oldest_local_rows(duckdb_store, sqlite_store, caplog):
    """① 逐股事务路径（`价格落库失败` 那条）：降级为合并，1994 老行不丢。"""
    _seed_local_history(duckdb_store)
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store)
    caplog.set_level(logging.WARNING)
    with duckdb_store.transaction() as connection:
        updater._persist_price_pair_in_connection(
            connection, CODE, _price_result(REMOTE_DATES), _price_result(REMOTE_DATES),
            full_replace_raw=True, full_replace_qfq=True,
        )

    for table in PRICE_TABLES:
        assert _local_dates(duckdb_store, table) == sorted(LOCAL_DATES + REMOTE_DATES), (
            f"{table} 必须同时留下本地 1994 历史与远端 2000 新行（合并语义）"
        )
    warnings = "\n".join(record.getMessage() for record in caplog.records)
    assert "降级为合并写入" in warnings, "降级必须先自证一条 WARNING，别静默改了语义"


def test_grouped_full_replace_merges_shorter_side_and_replaces_covered_side(
    duckdb_store, sqlite_store,
):
    """① 批量事务路径（`已整批回滚，回退逐股事务` 那条）：同一批里两种语义各自生效。"""
    for code in (CODE, CODE_SAFE):
        _seed_local_history(duckdb_store, code)
    updater = IncrementalUpdater(duck=duckdb_store, sqlite=sqlite_store)
    # CODE_SAFE 的远端覆盖到本地最早日期（本地 10 + 1 新行），允许真替换。
    covered_dates = [*LOCAL_DATES, "2000-01-01"]
    items = [
        (CODE, _price_result(REMOTE_DATES), _price_result(REMOTE_DATES), True, True),
        (CODE_SAFE, _price_result(covered_dates), _price_result(covered_dates), True, True),
    ]
    with duckdb_store.transaction() as connection:
        updater._persist_price_replace_group_in_connection(connection, items)

    for table in PRICE_TABLES:
        assert _local_dates(duckdb_store, table) == sorted(LOCAL_DATES + REMOTE_DATES), (
            f"{table}：{CODE} 起点更晚 → 合并，旧行一条都不能少"
        )
        assert _local_dates(duckdb_store, table, CODE_SAFE) == covered_dates, (
            f"{table}：{CODE_SAFE} 覆盖到本地最早 → 仍是整段替换，不留旧行/无重复"
        )
