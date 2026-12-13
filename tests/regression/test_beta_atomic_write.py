"""个股 beta 写入的事务边界与清理范围回归（reports/211 I3c 核查 / task-44）。

行为契约（全部在真实 DuckDB 上验证，不 mock SQL 或事务）：

1. ``write_rows(purge_other=True)`` 只清理「本次 frame 的
   ``(stock_code, report_date, window_days)`` 键」内、``benchmark`` 不同于本次基准的旧行；
   frame 之外的哨兵行（别的股票 / 别的 report_date / 别的 window_days）逐字段不变。
   旧实现 ``DELETE ... WHERE benchmark <> ?`` 是全表清场，会把本批之外的行一起删掉。
2. ``DELETE`` 与 ``INSERT ... ON CONFLICT`` 必须落在同一个 DuckDB 事务里：
   写入失败（真实 ``NOT NULL`` 约束）时清理必须一起回滚，表回到 before 快照；
   frame 为空时不得删除任何行（缺行不等于「别的 benchmark 都该删」）。
3. 报告的 ``inserted`` / ``updated`` / ``purged_other_benchmarks`` 是真实 SQL 计数，
   不是 ``after - before``；事务内闭环 ``before - purged + inserted == after``。
4. 备份与写入对账：``backup_table`` 把 parquet 读回并与表行数比对；
   ``write_rows(..., backup_rows=N)`` 在事务内复核写前行数，不一致就整体中止。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import DatabasePathSet
from scripts import compute_stock_beta as beta

BENCH_KEEP = beta.CAPW_MARKET
BENCH_OTHER = beta.EW_MARKET
FETCH_TIME = datetime(2026, 12, 13, 0, 0, 0)

_SEED_SQL = """
INSERT INTO stock_beta
    (stock_code, report_date, benchmark, window_days, beta, alpha, r2,
     n_obs, source, fetch_time, raw_hash, confidence, batch_id)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SNAPSHOT_SQL = """
SELECT stock_code, report_date, benchmark, window_days, beta, alpha, r2,
       n_obs, source, fetch_time, raw_hash, confidence, batch_id
FROM stock_beta
ORDER BY ALL
"""

# 端到端用例的最小真实输入：300 只 × 1 年工作日（满足 EW 基准 MIN_BREADTH=300）。
_PRICE_SEED_SQL = """
INSERT INTO price_daily_qfq (stock_code, trade_date, close)
SELECT printf('%06d', i), cal.trade_date,
       10 + (i % 7) * 0.1 + 0.5 * sin((i + 3) * 0.7 + CAST(day(cal.trade_date) AS DOUBLE) * 0.13)
FROM range(300) AS t(i)
CROSS JOIN (
    SELECT generate_series AS trade_date
    FROM generate_series(DATE '2025-01-01', DATE '2025-12-31', INTERVAL '1 day')
    WHERE EXTRACT(ISODOW FROM generate_series) < 6
) AS cal
"""

_REPORT_SEED_SQL = """
INSERT INTO indicator_snapshot (stock_code, report_date, total_market_cap)
SELECT printf('%06d', i), DATE '2025-09-30', 1e10 + i
FROM range(300) AS t(i)
"""


def _row(
    stock_code: str,
    report_date: str,
    benchmark: str,
    window_days: int,
    *,
    beta_value: float = 1.0,
    source: str | None = "self:test",
) -> dict[str, Any]:
    """一条 stock_beta 行（13 列与 schema.py 逐字一致，主键四列齐全）。"""
    return {
        "stock_code": stock_code,
        "report_date": date.fromisoformat(report_date),
        "benchmark": benchmark,
        "window_days": window_days,
        "beta": beta_value,
        "alpha": 0.01,
        "r2": 0.5,
        "n_obs": window_days,
        "source": source,
        "fetch_time": FETCH_TIME,
        "raw_hash": f"hash:{stock_code}:{benchmark}:{window_days}",
        "confidence": "derived",
        "batch_id": "test-batch",
    }


def _seed(duck: DuckDBStore, rows: list[dict[str, Any]]) -> None:
    """直接 SQL 落库（绕过被测 write_rows，作为 before 事实）。"""
    with duck.write_connection() as conn:
        for row in rows:
            conn.execute(
                _SEED_SQL,
                [
                    row["stock_code"], row["report_date"], row["benchmark"],
                    row["window_days"], row["beta"], row["alpha"], row["r2"],
                    row["n_obs"], row["source"], row["fetch_time"], row["raw_hash"],
                    row["confidence"], row["batch_id"],
                ],
            )


def _snapshot(duck: DuckDBStore) -> list[dict[str, Any]]:
    return duck.read_query(_SNAPSHOT_SQL)


def _key(row: dict[str, Any]) -> tuple[str, date, str, int]:
    return (row["stock_code"], row["report_date"], row["benchmark"], row["window_days"])


def _rows_with_keys(
    duck: DuckDBStore, keys: list[tuple[str, date, str, int]]
) -> list[dict[str, Any]]:
    """按 (stock, report_date, benchmark, window) 精确取快照，用来证明逐字段未变。"""
    wanted = set(keys)
    return [row for row in _snapshot(duck) if _key(row) in wanted]


def _count(duck: DuckDBStore, sql: str, params: list[Any] | None = None) -> int:
    return int(duck.read_query(sql, params or [])[0]["n"])


def _seed_price_inputs(duck: DuckDBStore) -> None:
    with duck.write_connection() as conn:
        conn.execute(_PRICE_SEED_SQL)
        conn.execute(_REPORT_SEED_SQL)


def test_purge_other_only_touches_current_frame_keys(duckdb_store: DuckDBStore) -> None:
    """清理只能落在本批 ``(stock, report_date, window_days)`` 键内。

    before=5：1 行本批键旧基准（应清理）+ 3 行 scope 外哨兵（必须原样保留）
    + 1 行本批键的同基准旧行（应更新）。frame 另插 1 行新股票：
    ``after - before == 0``，但真实 ``inserted == 1`` —— 这正是旧实现
    用 ``after - before`` 当 insert 数会撒谎的地方。
    """
    duck = duckdb_store
    sentinels = [
        _row("000001", "2025-09-30", BENCH_OTHER, 500, beta_value=8.0),
        _row("000001", "2024-12-31", BENCH_OTHER, 250, beta_value=7.0),
        _row("000002", "2025-09-30", BENCH_OTHER, 250, beta_value=6.0),
    ]
    _seed(
        duck,
        [
            _row("000001", "2025-09-30", BENCH_OTHER, 250, beta_value=9.0),
            *sentinels,
            _row("000001", "2025-09-30", BENCH_KEEP, 250, beta_value=1.0),
        ],
    )
    sentinel_keys = [_key(row) for row in sentinels]
    sentinel_before = _rows_with_keys(duck, sentinel_keys)
    assert len(sentinel_before) == 3

    frame = [
        _row("000001", "2025-09-30", BENCH_KEEP, 250, beta_value=2.0),
        _row("000003", "2025-09-30", BENCH_KEEP, 250, beta_value=1.25),
    ]
    report = beta.write_rows(duck, frame, purge_other=True, keep_benchmark=BENCH_KEEP)

    assert report["before"] == 5
    assert report["purged_other_benchmarks"] == 1
    assert report["updated"] == 1
    assert report["inserted"] == 1
    assert report["after"] == 5
    assert report["after"] - report["before"] == 0  # 行数净变化为 0
    assert report["inserted"] != report["after"] - report["before"]  # 不是 after-before
    reconciled = report["before"] - report["purged_other_benchmarks"] + report["inserted"]
    assert reconciled == report["after"]

    assert _rows_with_keys(duck, sentinel_keys) == sentinel_before
    rows = {_key(row): row for row in _snapshot(duck)}
    assert ("000001", date(2025, 9, 30), BENCH_OTHER, 250) not in rows
    assert rows[("000001", date(2025, 9, 30), BENCH_KEEP, 250)]["beta"] == 2.0
    assert rows[("000003", date(2025, 9, 30), BENCH_KEEP, 250)]["beta"] == 1.25


def test_failed_upsert_rolls_back_scoped_purge(duckdb_store: DuckDBStore) -> None:
    """真实 NOT NULL 约束失败时，同事务里的清理必须一起回滚。"""
    duck = duckdb_store
    _seed(
        duck,
        [
            _row("000001", "2025-09-30", BENCH_OTHER, 250, beta_value=9.0),
            _row("000001", "2025-09-30", BENCH_OTHER, 500, beta_value=8.0),
            _row("000001", "2025-09-30", BENCH_KEEP, 250, beta_value=1.0),
        ],
    )
    before = _snapshot(duck)
    bad_frame = [
        _row("000001", "2025-09-30", BENCH_KEEP, 250, beta_value=3.0),
        _row("000003", "2025-09-30", BENCH_KEEP, 250, beta_value=1.25, source=None),
    ]

    with pytest.raises(duckdb.ConstraintException, match="NOT NULL"):
        beta.write_rows(duck, bad_frame, purge_other=True, keep_benchmark=BENCH_KEEP)

    assert _snapshot(duck) == before


def test_empty_frame_never_deletes_rows(duckdb_store: DuckDBStore) -> None:
    """空 frame（缺行）不等于「别的 benchmark 都该删」：一行都不能清。"""
    duck = duckdb_store
    _seed(
        duck,
        [
            _row("000001", "2025-09-30", BENCH_OTHER, 250),
            _row("000001", "2025-09-30", BENCH_OTHER, 500),
            _row("000001", "2025-09-30", BENCH_KEEP, 250),
        ],
    )
    before = _snapshot(duck)

    report = beta.write_rows(duck, [], purge_other=True, keep_benchmark=BENCH_KEEP)

    assert report["purged_other_benchmarks"] == 0
    assert report["inserted"] == 0
    assert report["updated"] == 0
    assert report["upserted"] == 0
    assert report["before"] == report["after"] == 3
    assert _snapshot(duck) == before


def test_backup_row_count_reconciles_before_write(
    duckdb_store: DuckDBStore, tmp_path: Path
) -> None:
    """备份行数读回对账；写事务内 before 与备份不一致时一行都不改。"""
    duck = duckdb_store
    _seed(
        duck,
        [
            _row("000001", "2025-09-30", BENCH_OTHER, 250),
            _row("000001", "2024-12-31", BENCH_OTHER, 250),
            _row("000001", "2025-09-30", BENCH_KEEP, 250),
        ],
    )
    backup = beta.backup_table(duck, tmp_path / "backup")
    assert backup["rows"] == 3
    assert backup["parquet_rows"] == 3
    assert Path(backup["path"]).is_file()

    before = _snapshot(duck)
    frame = [_row("000001", "2025-09-30", BENCH_KEEP, 250, beta_value=2.0)]
    with pytest.raises(RuntimeError, match="对账"):
        beta.write_rows(
            duck,
            frame,
            purge_other=True,
            keep_benchmark=BENCH_KEEP,
            backup_rows=backup["rows"] + 1,
        )
    assert _snapshot(duck) == before

    report = beta.write_rows(
        duck,
        frame,
        purge_other=True,
        keep_benchmark=BENCH_KEEP,
        backup_rows=backup["rows"],
    )
    assert report["before"] == backup["rows"] == 3
    assert report["purged_other_benchmarks"] == 1
    assert report["updated"] == 1
    assert report["inserted"] == 0
    assert report["after"] == 2


def test_main_write_path_purges_scope_and_reconciles_backup(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """端到端：真实 CLI 写路径只清本批键、备份行数与写入 before 对账。"""
    duck = duckdb_store
    _seed_price_inputs(duck)
    old_bench = beta.CAPW_MARKET  # 本次 --benchmark ew 会选 EW_MARKET，故旧基准用 CAPW
    in_scope_old = [
        _row(f"00000{index}", "2025-09-30", old_bench, 250) for index in range(5)
    ]
    sentinels = [
        _row("000300", "2025-09-30", old_bench, 250, beta_value=6.0),
        _row("000000", "2024-12-31", old_bench, 250, beta_value=7.0),
        _row("000000", "2025-09-30", old_bench, 500, beta_value=8.0),
    ]
    _seed(duck, [*in_scope_old, *sentinels])
    sentinel_keys = [_key(row) for row in sentinels]
    sentinel_before = _rows_with_keys(duck, sentinel_keys)

    exit_code = beta.main([
        "--yes",
        "--db", str(database_paths.duckdb_path),
        "--benchmark", "ew",
        "--windows", "250",
        "--codes", "000000,000001,000002,000003,000004",
        "--purge-other-benchmarks",
        "--backup-dir", str(tmp_path / "backup"),
        "--json",
    ])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is False
    assert payload["benchmark"]["code"] == beta.EW_MARKET
    written = payload["summary"]["written"]
    assert written == {
        "before": 8,
        "after": 8,
        "upserted": 5,
        "inserted": 5,
        "updated": 0,
        "purged_other_benchmarks": 5,
        "backup_rows": 8,
    }
    assert written["inserted"] != written["after"] - written["before"]
    backup_file = Path(payload["summary"]["backup_path"])
    assert _count(duck, "SELECT COUNT(*) AS n FROM read_parquet(?)", [str(backup_file)]) == 8

    assert _rows_with_keys(duck, sentinel_keys) == sentinel_before
    keys_after = {_key(row) for row in _snapshot(duck)}
    for index in range(5):
        code = f"00000{index}"
        assert (code, date(2025, 9, 30), beta.EW_MARKET, 250) in keys_after
        assert (code, date(2025, 9, 30), old_bench, 250) not in keys_after
