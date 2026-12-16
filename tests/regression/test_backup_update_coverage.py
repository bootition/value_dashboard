"""task-259：UPDATE 写前真实主键备份覆盖（runtime coverage，不是行数匹配）。

覆盖真实缺陷：旧备份检查只看 count / code cohort，无法证明 UPDATE 将触及的
旧主键都在对应 parquet 里。本文件用隔离临时 DuckDB + 临时 run_root 文件系统验证：

1. shared helper 从**同一 UPDATE SQL 原文**构造目标主键查询（CTE/target+alias/
   FROM+JOIN/WHERE 原样保留，SET 的 ? 参数被剔除且 CTE/WHERE 参数保留），再用
   ANTI JOIN read_parquet(?) 检查缺失；NULL 主键/缺行/同 count 换 key/错表/
   schema 错/路径越界/文件被替换都在任何 DML 前失败；
2. repair_star_volume_rows.py 的 raw / 两次 qfq / 可选 avg_volume UPDATE 全部
   接 guard；备份缺行时 DML_CALLS=[] 且 DB 不变；qfq 谓词扩 OR 命中备份外 682
   时在 x100 UPDATE 前失败并整体回滚先前 raw/qfq 写入；
3. repair_star_volume_x100.py 的 _apply_table 先完成全部 item 的覆盖证明再
   执行任何 UPDATE；同 count 错 key 与谓词扩 OR 都 DML_CALLS=[]；indicator
   backup 错 key 时在 avg_volume UPDATE 前失败并回滚先前 raw 写入。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

import scripts.repair_star_volume_rows as rows_module
import scripts.repair_star_volume_x100 as x100_module
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import DatabasePathSet, VdEnv, canonicalize_path
from scripts._maintenance_safety import (
    BackupCoverageError,
    BackupUpdateCoverage,
    require_update_backup_coverage,
)

_RAW = "price_daily_raw"
_QFQ = "price_daily_qfq"
_SNAP = "indicator_snapshot"
_UPDATE_LOCK = ".value-dashboard.update.lock"
_WRITE_LOCK = ".duckdb.write.lock"
_LEASE_REL = (".locks", "db-write.lease.json")

_RAW_UPDATE_SQL = (
    "UPDATE price_daily_raw SET volume = volume / 100.0 "
    "WHERE (price_daily_raw.stock_code LIKE '688%' OR price_daily_raw.stock_code LIKE '689%') "
    "AND turnover IS NOT NULL AND volume > 0 AND close > 0 "
    "AND turnover/(volume*close) BETWEEN ? AND ?"
)
_RAW_PARAMS = [0.005, 0.05]
_QFQ_DIV100_SQL = (
    "UPDATE price_daily_qfq AS q SET volume = q.volume / 100.0 "
    "FROM price_daily_raw AS r "
    "WHERE q.stock_code = r.stock_code AND q.trade_date = r.trade_date "
    "AND (r.stock_code LIKE '688%' OR r.stock_code LIKE '689%') AND r.volume > 0 AND q.volume > 0 "
    "AND q.volume / r.volume BETWEEN ? AND ?"
)
_QFQ_PARAMS = [50.0, 200.0]
_CTE_UPDATE_SQL = (
    "WITH w AS ("
    "SELECT p.stock_code, AVG(p.volume) AS avg_v "
    "FROM (SELECT stock_code, volume, ROW_NUMBER() OVER (PARTITION BY stock_code "
    "ORDER BY trade_date DESC) AS rn FROM price_daily_raw WHERE stock_code IN (?)) p "
    "WHERE p.rn <= 20 GROUP BY p.stock_code) "
    "UPDATE indicator_snapshot AS s SET avg_volume = w.avg_v "
    "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL"
)
_CTE_SET_UPDATE_SQL = (
    "WITH w AS (SELECT stock_code FROM price_daily_raw WHERE stock_code = ?) "
    "UPDATE indicator_snapshot AS s SET avg_volume = s.avg_volume / ? "
    "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL"
)

_DML_HEADS = frozenset({"update", "insert", "delete", "merge", "replace", "truncate"})
_DDL_HEADS = frozenset({"create", "drop", "alter", "copy", "attach", "detach"})


def _head(sql: str) -> str:
    text = sql.lstrip()
    word = ""
    for char in text:
        if char.isalpha() or char == "_":
            word += char
        else:
            break
    return word.lower()


class _TraceConnection:
    """记录所有 execute SQL 的真实连接代理（用于证明失败路径 DML_CALLS=[]）。"""

    def __init__(self, conn) -> None:
        self._conn = conn
        self.calls: list[str] = []

    def execute(self, sql, params=None):
        self.calls.append(str(sql))
        if params is None:
            return self._conn.execute(sql)
        return self._conn.execute(sql, params)

    def executemany(self, sql, params):
        self.calls.append(str(sql))
        return self._conn.executemany(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _dml_calls(calls: list[str]) -> list[str]:
    # 排除 x100 的临时键表 INSERT（_star_fix_* 是锁内 staging，不是目标表 DML）
    result: list[str] = []
    for sql in calls:
        head = _head(sql)
        if "INSERT INTO _star_fix_" in sql:
            continue
        if (
            head in _DML_HEADS
            or head == "with"
            and re.search(r"\bUPDATE\s+indicator_snapshot\b", sql, re.I)
        ):
            result.append(sql)
    return result


def _sql_literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _copy_to(conn, select_sql: str, path: Path, params=()) -> Path:
    conn.execute(
        f"COPY ({select_sql}) TO {_sql_literal(path)} (FORMAT PARQUET)",
        list(params),
    )
    return path


def _rewrite_parquet(path: Path, transform) -> None:
    mem = duckdb.connect()
    try:
        mem.execute("CREATE TABLE t AS SELECT * FROM read_parquet(?)", [str(path)])
        transform(mem)
        temp = path.with_name(path.name + ".tmp")
        mem.execute(f"COPY t TO {_sql_literal(temp)} (FORMAT PARQUET)")
    finally:
        mem.close()
    os.replace(temp, path)


def _drop_row(code: str, date_col: str, value: str):
    def _mutate(mem) -> None:
        mem.execute(
            f"DELETE FROM t WHERE stock_code = ? AND {date_col} = CAST(? AS DATE)",
            [code, value],
        )

    return _mutate


@pytest.fixture(autouse=True)
def _assert_temp_isolation(database_paths: DatabasePathSet) -> None:
    assert database_paths.env is VdEnv.TEST
    root = canonicalize_path(database_paths.run_root)
    env_root = canonicalize_path(os.environ["VD_TEST_RUN_ROOT"])
    assert env_root in root.parents, (env_root, root)
    repo = canonicalize_path(Path(__file__).resolve().parents[2])
    formal_data = canonicalize_path(repo / "data")
    assert root != repo and repo not in root.parents
    assert root != formal_data and formal_data not in root.parents


@pytest.fixture
def cov(database_paths: DatabasePathSet, tmp_path: Path):
    backup_dir = tmp_path / "backup" / "maintenance-backup-star-volume-rows-task259"
    backup_dir.mkdir(parents=True)
    return database_paths, backup_dir


def _new_price_conn():
    conn = duckdb.connect()
    conn.execute(
        "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, "
        "volume DOUBLE, turnover DOUBLE, close DOUBLE)"
    )
    conn.execute(
        "CREATE TABLE price_daily_qfq(stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
    )
    conn.executemany(
        "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?, ?, ?)",
        [
            ("688111", "2026-07-31", 100_000_000.0, 10_000_000.0, 10.0),
            ("688111", "2026-08-03", 2_000_000.0, 20_000_000.0, 10.0),
            ("688222", "2026-07-31", 5_000_000.0, 100_000_000.0, 20.0),
            ("600519", "2026-07-31", 100_000_000.0, 15_000_000.0, 15.0),
            ("682001", "2026-07-31", 1_000_000.0, 10_000_000.0, 10.0),
        ],
    )
    conn.executemany(
        "INSERT INTO price_daily_qfq VALUES (?, CAST(? AS DATE), ?)",
        [
            ("688111", "2026-07-31", 100_000_000.0),
            ("688111", "2026-08-03", 200_000_000.0),
            ("688222", "2026-07-31", 50_000.0),
            ("600519", "2026-07-31", 100_000_000.0),
            ("682001", "2026-07-31", 10_000.0),
        ],
    )
    return conn


def _begin(conn) -> _TraceConnection:
    conn.execute("BEGIN TRANSACTION")
    return _TraceConnection(conn)


def _state(conn, table: str, order: str) -> list[tuple]:
    return conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()


def _guard(conn: _TraceConnection, **kwargs):
    return require_update_backup_coverage(conn, **kwargs)


# ─── 1) 覆盖成功路径：原 SQL/参数/结果不变 ─────────────────────────────


def test_covered_raw_or_update_and_extra_null_backup_rows_allowed(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    backup = _copy_to(conn, "SELECT * FROM price_daily_raw", backup_dir / "price_daily_raw.parquet")
    _rewrite_parquet(
        backup,
        lambda m: m.execute(
            "INSERT INTO t VALUES (NULL, NULL, 1.0, 1.0, 10.0), "
            "('688999', NULL, 1.0, 1.0, 10.0), ('600519', DATE '2026-07-31', 5.0, 5.0, 15.0)"
        ),
    )
    before = _state(conn, _RAW, "stock_code, trade_date")
    trace = _begin(conn)
    report = _guard(
        trace,
        table=_RAW,
        update_sql=_RAW_UPDATE_SQL,
        params=_RAW_PARAMS,
        primary_key=("stock_code", "trade_date"),
        backup_path=backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    assert isinstance(report, BackupUpdateCoverage)
    assert report.target_row_count == 1
    assert report.backup_row_count == 8  # 原 5 + 3 条额外/含 NULL key 行
    assert report.backup_path == backup
    assert len(report.backup_sha256) == 64
    assert _dml_calls(trace.calls) == []
    trace.execute(_RAW_UPDATE_SQL, _RAW_PARAMS)
    assert _dml_calls(trace.calls) == [_RAW_UPDATE_SQL]
    conn.execute("COMMIT")
    after = _state(conn, _RAW, "stock_code, trade_date")
    expected = [
        row for row in before
    ]
    # 只有 688111/2026-07-31 被 /100；其他行（含非星 600519、682001）不变
    assert after[0][0] == "600519" and after[0][2] == before[0][2]
    mapping = {(row[0], str(row[1])): row[2] for row in after}
    assert mapping[("688111", "2026-07-31")] == pytest.approx(1_000_000.0)
    assert mapping[("688111", "2026-08-03")] == pytest.approx(2_000_000.0)
    assert mapping[("688222", "2026-07-31")] == pytest.approx(5_000_000.0)
    assert mapping[("600519", "2026-07-31")] == pytest.approx(100_000_000.0)
    assert mapping[("682001", "2026-07-31")] == pytest.approx(1_000_000.0)
    assert len(expected) == len(after)
    conn.close()


def test_covered_qfq_join_or_update_subset_allowed(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    backup = _copy_to(conn, "SELECT * FROM price_daily_qfq", backup_dir / "price_daily_qfq.parquet")
    trace = _begin(conn)
    report = _guard(
        trace,
        table=_QFQ,
        update_sql=_QFQ_DIV100_SQL,
        params=_QFQ_PARAMS,
        primary_key=("stock_code", "trade_date"),
        backup_path=backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    # 688111 8/03 比值 100 命中；7/31 比值 1、688222 比值 0.01 不在区间；600519 非星被 OR 过滤
    assert report.target_row_count == 1
    assert _dml_calls(trace.calls) == []
    conn.execute(_QFQ_DIV100_SQL, _QFQ_PARAMS)
    conn.execute("COMMIT")
    rows = conn.execute(
        "SELECT stock_code, CAST(trade_date AS VARCHAR), volume FROM price_daily_qfq"
    ).fetchall()
    mapping = {(r[0], r[1]): r[2] for r in rows}
    assert mapping[("688111", "2026-07-31")] == pytest.approx(100_000_000.0)
    assert mapping[("688111", "2026-08-03")] == pytest.approx(2_000_000.0)
    assert mapping[("688222", "2026-07-31")] == pytest.approx(50_000.0)
    assert mapping[("600519", "2026-07-31")] == pytest.approx(100_000_000.0)
    assert mapping[("682001", "2026-07-31")] == pytest.approx(10_000.0)
    conn.close()


def test_cte_and_set_placeholder_params_kept_in_order(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    conn.execute(
        "CREATE TABLE indicator_snapshot(stock_code VARCHAR, report_date DATE, avg_volume DOUBLE)"
    )
    conn.executemany(
        "INSERT INTO indicator_snapshot VALUES (?, CAST(? AS DATE), ?)",
        [
            ("688111", "2026-09-30", 1_000_000.0),
            ("688111", "2026-06-30", None),
            ("688222", "2026-09-30", 5_000_000.0),
        ],
    )
    backup = _copy_to(
        conn,
        "SELECT * FROM indicator_snapshot WHERE stock_code IN ('688111') "
        "AND avg_volume IS NOT NULL",
        backup_dir / "indicator_snapshot.parquet",
    )
    # CTE 占位符保留（stock_code IN (?)），无 SET ?；目标主键 1 行
    trace = _begin(conn)
    report = _guard(
        trace,
        table=_SNAP,
        update_sql=_CTE_UPDATE_SQL,
        params=["688111"],
        primary_key=("stock_code", "report_date"),
        backup_path=backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    assert report.target_row_count == 1
    assert _dml_calls(trace.calls) == []
    conn.execute(_CTE_UPDATE_SQL, ["688111"])
    conn.execute("COMMIT")
    avg = dict(
        ((r[0], str(r[1])), r[2])
        for r in conn.execute(
            "SELECT stock_code, CAST(report_date AS VARCHAR), avg_volume FROM indicator_snapshot"
        ).fetchall()
    )
    # (100M + 2M) / 2 = 51M? raw 表只有 688111 7/31=100M、8/03=2M -> AVG=51M
    assert avg[("688111", "2026-09-30")] == pytest.approx(51_000_000.0)
    assert avg[("688111", "2026-06-30")] is None
    assert avg[("688222", "2026-09-30")] == pytest.approx(5_000_000.0)

    # CTE ? + SET ? 同时存在：CTE 参数保留、SET 参数剔除，WHERE 参数仍绑定
    trace2 = _begin(conn)
    report2 = _guard(
        trace2,
        table=_SNAP,
        update_sql=_CTE_SET_UPDATE_SQL,
        params=["688111", 100.0],
        primary_key=("stock_code", "report_date"),
        backup_path=backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    assert report2.target_row_count == 1
    conn.execute(_CTE_SET_UPDATE_SQL, ["688111", 100.0])
    conn.execute("COMMIT")
    new_avg = conn.execute(
        "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111' "
        "AND report_date = CAST('2026-09-30' AS DATE)"
    ).fetchone()[0]
    assert new_avg == pytest.approx(510_000.0)
    conn.close()


# ─── 2) 参数与 SQL 形状 fail closed ────────────────────────────────────


def test_parameter_count_and_question_in_literals_fail_before_dml(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    backup = _copy_to(conn, "SELECT * FROM price_daily_raw", backup_dir / "price_daily_raw.parquet")
    # 字符串字面量/注释里的 ? 不计入槽位；参数值可含 ? # * 且仍按参数绑定
    sql = (
        "UPDATE price_daily_raw SET volume = volume / 100.0 "
        "WHERE stock_code = ? AND stock_code <> '?' /* ? */ "
        "AND close > 0 -- ?\n"
    )
    trace = _begin(conn)
    report = _guard(
        trace,
        table=_RAW,
        update_sql=sql,
        params=["688111' OR '1'='1", "#*?"][:1],
        primary_key=("stock_code", "trade_date"),
        backup_path=backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    assert report.target_row_count == 0  # 注入样式值只作为参数，不匹配任何行
    assert _dml_calls(trace.calls) == []
    conn.execute("ROLLBACK")
    trace2 = _begin(conn)
    report2 = _guard(
        trace2,
        table=_RAW,
        update_sql=sql,
        params=["688111"],
        primary_key=("stock_code", "trade_date"),
        backup_path=backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    assert report2.target_row_count == 2
    assert _dml_calls(trace2.calls) == []

    before = _state(conn, _RAW, "stock_code, trade_date")
    conn.execute("ROLLBACK")
    for bad in ([], ["688111", "extra"]):
        trace3 = _begin(conn)
        with pytest.raises(BackupCoverageError):
            _guard(
                trace3,
                table=_RAW,
                update_sql=sql,
                params=bad,
                primary_key=("stock_code", "trade_date"),
                backup_path=backup,
                backup_dir=backup_dir,
                paths=paths,
            )
        assert _dml_calls(trace3.calls) == []
        conn.execute("ROLLBACK")
        assert _state(conn, _RAW, "stock_code, trade_date") == before
    # 中性参数值 #*? 作为唯一参数合法且不匹配任何行（仍按绑定参数处理）
    trace4 = _begin(conn)
    report4 = _guard(
        trace4,
        table=_RAW,
        update_sql=sql,
        params=["#*?"],
        primary_key=("stock_code", "trade_date"),
        backup_path=backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    assert report4.target_row_count == 0
    assert _dml_calls(trace4.calls) == []
    conn.execute("ROLLBACK")
    conn.close()


def test_backup_missing_or_wrong_key_same_count_fail_before_dml(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    before = _state(conn, _RAW, "stock_code, trade_date")
    sql = (
        "UPDATE price_daily_raw SET volume = volume / 100.0 "
        "WHERE stock_code IN ('688111', '688222') AND trade_date >= CAST('2026-07-31' AS DATE) "
        "AND volume > 0"
    )

    def _run(mutator) -> None:
        backup_dir_iter = backup_dir / f"case-{sum(1 for _ in backup_dir.iterdir())}"
        backup_dir_iter.mkdir()
        backup = _copy_to(
            conn, "SELECT * FROM price_daily_raw", backup_dir_iter / "price_daily_raw.parquet"
        )
        _rewrite_parquet(backup, mutator)
        trace = _begin(conn)
        with pytest.raises(BackupCoverageError):
            _guard(
                trace,
                table=_RAW,
                update_sql=sql,
                params=[],
                primary_key=("stock_code", "trade_date"),
                backup_path=backup,
                backup_dir=backup_dir_iter,
                paths=paths,
            )
        assert _dml_calls(trace.calls) == []
        conn.execute("ROLLBACK")
        assert _state(conn, _RAW, "stock_code, trade_date") == before

    # 少一条目标行
    _run(_drop_row("688222", "trade_date", "2026-07-31"))
    # count 相同但 key 不同：688111/2026-07-31 改成 2026-07-01
    def _same_count_wrong_key(mem) -> None:
        mem.execute(
            "UPDATE t SET trade_date = DATE '2026-07-01' "
            "WHERE stock_code = '688111' AND trade_date = DATE '2026-07-31'"
        )

    _run(_same_count_wrong_key)
    # 只备份不相关股票（688333）
    def _unrelated(mem) -> None:
        mem.execute("DELETE FROM t WHERE stock_code IN ('688111', '688222')")
        mem.execute(
            "INSERT INTO t VALUES ('688333', DATE '2026-07-31', 1.0, 1.0, 10.0)"
        )

    _run(_unrelated)
    # 只缺一个日期：保留 688111/7-31，删 688222/7-31、补 688222/7-30（count 相同）
    def _missing_one_date(mem) -> None:
        mem.execute(
            "UPDATE t SET trade_date = DATE '2026-07-30' "
            "WHERE stock_code = '688222' AND trade_date = DATE '2026-07-31'"
        )

    _run(_missing_one_date)
    conn.close()


def test_or_expanded_target_not_in_backup_fails_but_subset_allowed(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    before = _state(conn, _RAW, "stock_code, trade_date")
    backup_dir_missing = backup_dir / "missing-682"
    backup_dir_missing.mkdir()
    backup_missing = _copy_to(
        conn,
        "SELECT * FROM price_daily_raw WHERE stock_code IN ('688111', '688222')",
        backup_dir_missing / "price_daily_raw.parquet",
    )
    sql = (
        "UPDATE price_daily_raw SET volume = volume / 100.0 "
        "WHERE stock_code IN ('688111', '688222') OR stock_code = '682001'"
    )
    trace = _begin(conn)
    with pytest.raises(BackupCoverageError, match="不在备份"):
        _guard(
            trace,
            table=_RAW,
            update_sql=sql,
            params=[],
            primary_key=("stock_code", "trade_date"),
            backup_path=backup_missing,
            backup_dir=backup_dir_missing,
            paths=paths,
        )
    assert _dml_calls(trace.calls) == []
    conn.execute("ROLLBACK")
    assert _state(conn, _RAW, "stock_code, trade_date") == before

    # 备份包含 OR 额外命中的 682001 行时允许（合法的 target subset of backup）
    backup_dir_ok = backup_dir / "with-682"
    backup_dir_ok.mkdir()
    backup_ok = _copy_to(
        conn,
        "SELECT * FROM price_daily_raw",
        backup_dir_ok / "price_daily_raw.parquet",
    )
    trace2 = _begin(conn)
    report = _guard(
        trace2,
        table=_RAW,
        update_sql=sql,
        params=[],
        primary_key=("stock_code", "trade_date"),
        backup_path=backup_ok,
        backup_dir=backup_dir_ok,
        paths=paths,
    )
    assert report.target_row_count == 4  # 688111(2 日期), 688222, 682001 命中 OR 谓词
    conn.execute(sql)
    conn.execute("COMMIT")
    mapping = {
        (r[0], str(r[1])): r[2]
        for r in conn.execute("SELECT * FROM price_daily_raw").fetchall()
    }
    assert mapping[("682001", "2026-07-31")] == pytest.approx(10_000.0)
    conn.close()


# ─── 3) NULL key / 文件/schema/路径/表/事务/替换 fail closed ─────────


def test_null_target_key_fails_before_dml(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    conn.execute(
        "INSERT INTO price_daily_raw VALUES ('689001', NULL, 100.0, 10.0, 10.0)"
    )
    backup = _copy_to(conn, "SELECT * FROM price_daily_raw", backup_dir / "price_daily_raw.parquet")
    before = _state(conn, _RAW, "stock_code, trade_date")
    trace = _begin(conn)
    with pytest.raises(BackupCoverageError, match="NULL"):
        _guard(
            trace,
            table=_RAW,
            update_sql="UPDATE price_daily_raw SET volume = volume / 100.0 WHERE stock_code = '689001'",
            params=[],
            primary_key=("stock_code", "trade_date"),
            backup_path=backup,
            backup_dir=backup_dir,
            paths=paths,
        )
    assert _dml_calls(trace.calls) == []
    conn.execute("ROLLBACK")
    assert _state(conn, _RAW, "stock_code, trade_date") == before
    conn.close()


def test_missing_empty_schema_wrong_artifact_fail_before_dml(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    before = _state(conn, _RAW, "stock_code, trade_date")
    cases: list[tuple[Path, Path, str, str, tuple[str, ...]]] = []
    # 缺文件
    missing_dir = backup_dir / "missing-file"
    missing_dir.mkdir()
    cases.append(
        (missing_dir, missing_dir / "price_daily_raw.parquet", _RAW_UPDATE_SQL, _RAW, ("stock_code", "trade_date"))
    )
    # 空 0 字节文件
    empty_dir = backup_dir / "empty-file"
    empty_dir.mkdir()
    empty_file = empty_dir / "price_daily_raw.parquet"
    empty_file.write_bytes(b"")
    cases.append((empty_dir, empty_file, _RAW_UPDATE_SQL, _RAW, ("stock_code", "trade_date")))
    # 缺 key 列 schema
    schema_dir = backup_dir / "bad-schema"
    schema_dir.mkdir()
    schema_file = schema_dir / "price_daily_raw.parquet"
    mem = duckdb.connect()
    mem.execute("CREATE TABLE t(stock_code VARCHAR, volume DOUBLE)")
    mem.execute("INSERT INTO t VALUES ('688111', 1.0)")
    mem.execute(f"COPY t TO {_sql_literal(schema_file)} (FORMAT PARQUET)")
    mem.close()
    cases.append((schema_dir, schema_file, _RAW_UPDATE_SQL, _RAW, ("stock_code", "trade_date")))
    # key 类型错（trade_date VARCHAR）
    type_dir = backup_dir / "bad-type"
    type_dir.mkdir()
    type_file = type_dir / "price_daily_raw.parquet"
    mem = duckdb.connect()
    mem.execute("CREATE TABLE t(stock_code VARCHAR, trade_date VARCHAR, volume DOUBLE)")
    mem.execute("INSERT INTO t VALUES ('688111', '2026-07-31', 1.0)")
    mem.execute(f"COPY t TO {_sql_literal(type_file)} (FORMAT PARQUET)")
    mem.close()
    cases.append((type_dir, type_file, _RAW_UPDATE_SQL, _RAW, ("stock_code", "trade_date")))
    # 错表：SQL 更新 qfq 但声明 raw，且备份是 raw parquet
    good_backup = _copy_to(conn, "SELECT * FROM price_daily_raw", backup_dir / "price_daily_raw.parquet")
    cases.append((backup_dir, good_backup, _QFQ_DIV100_SQL, _RAW, ("stock_code", "trade_date")))
    # 错 artifact 名：表 raw 却传 qfq 文件名
    qfq_named = backup_dir / "price_daily_qfq.parquet"
    _copy_to(conn, "SELECT * FROM price_daily_raw", qfq_named)
    cases.append((backup_dir, qfq_named, _RAW_UPDATE_SQL, _RAW, ("stock_code", "trade_date")))
    # 路径越界：备份目录在 anchor 外（tmp_path.parent / outside）
    outside = backup_dir.parent.parent.parent / f"outside-anchor-task259-{os.getpid()}"
    outside.mkdir(exist_ok=True)
    outside_file = outside / "price_daily_raw.parquet"
    _copy_to(conn, "SELECT * FROM price_daily_raw", outside_file)
    cases.append((outside, outside_file, _RAW_UPDATE_SQL, _RAW, ("stock_code", "trade_date")))

    for backup_dir_case, backup_path, sql, table, pk in cases:
        trace = _begin(conn)
        with pytest.raises(BackupCoverageError):
            _guard(
                trace,
                table=table,
                update_sql=sql,
                params=list(_RAW_PARAMS) if sql is _RAW_UPDATE_SQL else list(_QFQ_PARAMS),
                primary_key=pk,
                backup_path=backup_path,
                backup_dir=backup_dir_case,
                paths=paths,
            )
        assert _dml_calls(trace.calls) == []
        conn.execute("ROLLBACK")
        assert _state(conn, _RAW, "stock_code, trade_date") == before
    shutil.rmtree(outside, ignore_errors=True)
    conn.close()


def test_wrong_source_cte_dataset_fails_before_dml(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    conn.execute(
        "CREATE TABLE indicator_snapshot(stock_code VARCHAR, report_date DATE, avg_volume DOUBLE)"
    )
    conn.executemany(
        "INSERT INTO indicator_snapshot VALUES (?, CAST(? AS DATE), ?)",
        [("688111", "2026-09-30", 10.0), ("688222", "2026-09-30", 20.0)],
    )
    # 备份只有 688222 的 indicator 行；CTE 源选 688111 -> 目标 key 不在备份
    backup = _copy_to(
        conn,
        "SELECT * FROM indicator_snapshot WHERE stock_code = '688222' AND avg_volume IS NOT NULL",
        backup_dir / "indicator_snapshot.parquet",
    )
    sql = (
        "WITH w AS (SELECT stock_code FROM price_daily_raw WHERE stock_code = ?) "
        "UPDATE indicator_snapshot AS s SET avg_volume = s.avg_volume / ? "
        "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL"
    )
    before = conn.execute("SELECT * FROM indicator_snapshot ORDER BY stock_code").fetchall()
    trace = _begin(conn)
    with pytest.raises(BackupCoverageError, match="不在备份"):
        _guard(
            trace,
            table=_SNAP,
            update_sql=sql,
            params=["688111", 100.0],
            primary_key=("stock_code", "report_date"),
            backup_path=backup,
            backup_dir=backup_dir,
            paths=paths,
        )
    assert _dml_calls(trace.calls) == []
    conn.execute("ROLLBACK")
    assert conn.execute("SELECT * FROM indicator_snapshot ORDER BY stock_code").fetchall() == before
    conn.close()


def test_zero_target_is_truthful_noop(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    before = _state(conn, _RAW, "stock_code, trade_date")
    # 合法的 0 行 parquet + 额外无关行都允许零目标 noop
    empty_backup = _copy_to(
        conn,
        "SELECT * FROM price_daily_raw WHERE FALSE",
        backup_dir / "price_daily_raw.parquet",
    )
    trace = _begin(conn)
    report = _guard(
        trace,
        table=_RAW,
        update_sql=(
            "UPDATE price_daily_raw SET volume = volume / 100.0 "
            "WHERE stock_code = ? AND trade_date >= CAST('2026-07-31' AS DATE)"
        ),
        params=["689999"],
        primary_key=("stock_code", "trade_date"),
        backup_path=empty_backup,
        backup_dir=backup_dir,
        paths=paths,
    )
    assert report.target_row_count == 0
    assert report.backup_row_count == 0
    assert _dml_calls(trace.calls) == []
    conn.execute("ROLLBACK")
    assert _state(conn, _RAW, "stock_code, trade_date") == before
    conn.close()


def test_transaction_parser_and_alias_rejections(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    backup = _copy_to(conn, "SELECT * FROM price_daily_raw", backup_dir / "price_daily_raw.parquet")
    # 未显式 BEGIN -> 不是真实事务连接
    with pytest.raises(BackupCoverageError, match="事务"):
        _guard(
            _TraceConnection(conn),
            table=_RAW,
            update_sql=_RAW_UPDATE_SQL,
            params=_RAW_PARAMS,
            primary_key=("stock_code", "trade_date"),
            backup_path=backup,
            backup_dir=backup_dir,
            paths=paths,
        )
    bad_sqls = [
        "DELETE FROM price_daily_raw WHERE stock_code = '688111'",
        "DROP TABLE price_daily_raw",
        "SELECT * FROM price_daily_raw",
        "UPDATE price_daily_raw SET volume = volume / 100.0; DELETE FROM price_daily_raw",
        "UPDATE price_daily_raw SET volume = volume / 100.0",  # 缺 WHERE
        "UPDATE price_daily_raw AS set SET volume = 1 WHERE stock_code = 'x'",
        "UPDATE price_daily_raw SET volume = 1 WHERE stock_code = 'x' RETURNING *",
        "UPDATE price_daily_raw SET volume = FROM price_daily_raw WHERE stock_code = 'x'",
    ]
    for sql in bad_sqls:
        trace = _begin(conn)
        with pytest.raises((BackupCoverageError, duckdb.ParserException)):
            _guard(
                trace,
                table=_RAW,
                update_sql=sql,
                params=[0.005, 0.05] if sql == _RAW_UPDATE_SQL else [],
                primary_key=("stock_code", "trade_date"),
                backup_path=backup,
                backup_dir=backup_dir,
                paths=paths,
            )
        assert _dml_calls(trace.calls) == []
        conn.execute("ROLLBACK")
    # 表/主键白名单
    trace = _begin(conn)
    for kwargs in (
        dict(table="balance_sheet"),
        dict(table=_RAW, primary_key=("stock_code", "report_date")),
        dict(table=_RAW, primary_key="stock_code"),
    ):
        params = dict(
            table=_RAW,
            update_sql=_RAW_UPDATE_SQL,
            params=_RAW_PARAMS,
            primary_key=("stock_code", "trade_date"),
            backup_path=backup,
            backup_dir=backup_dir,
            paths=paths,
        )
        params.update(kwargs)
        with pytest.raises(BackupCoverageError):
            _guard(trace, **params)
    assert _dml_calls(trace.calls) == []
    conn.execute("ROLLBACK")
    conn.close()


def test_backup_file_replaced_during_check_fails_closed(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    backup = _copy_to(conn, "SELECT * FROM price_daily_raw", backup_dir / "price_daily_raw.parquet")
    replaced = {"done": False}

    class _RacingConnection(_TraceConnection):
        def execute(self, sql, params=None):
            if not replaced["done"] and str(sql).startswith("DESCRIBE"):
                replaced["done"] = True
                _rewrite_parquet(
                    backup,
                    lambda m: m.execute("DELETE FROM t WHERE stock_code = '688111'"),
                )
            return super().execute(sql, params)

    conn.execute("BEGIN TRANSACTION")
    trace = _RacingConnection(conn)
    trace.calls = []
    with pytest.raises(BackupCoverageError, match="替换|修改"):
        _guard(
            trace,
            table=_RAW,
            update_sql=_RAW_UPDATE_SQL,
            params=_RAW_PARAMS,
            primary_key=("stock_code", "trade_date"),
            backup_path=backup,
            backup_dir=backup_dir,
            paths=paths,
        )
    assert _dml_calls(trace.calls) == []
    conn.close()


def test_link_or_junction_backup_dir_rejected(cov) -> None:
    paths, backup_dir = cov
    conn = _new_price_conn()
    real_dir = backup_dir / "real-artifact"
    real_dir.mkdir()
    _copy_to(
        conn, "SELECT * FROM price_daily_raw", real_dir / "price_daily_raw.parquet"
    )
    link_dir = backup_dir / "linked-artifact"
    created = False
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
                capture_output=True,
                text=True,
            )
            created = result.returncode == 0
        else:
            os.symlink(real_dir, link_dir, target_is_directory=True)
            created = True
    except OSError:
        created = False
    if not created:
        pytest.skip("当前临时环境无法创建 junction/symlink")
    try:
        linked_backup = link_dir / "price_daily_raw.parquet"
        trace = _begin(conn)
        with pytest.raises(BackupCoverageError):
            _guard(
                trace,
                table=_RAW,
                update_sql=_RAW_UPDATE_SQL,
                params=_RAW_PARAMS,
                primary_key=("stock_code", "trade_date"),
                backup_path=linked_backup,
                backup_dir=link_dir,
                paths=paths,
            )
        assert _dml_calls(trace.calls) == []
        conn.execute("ROLLBACK")
    finally:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "rmdir", str(link_dir)], capture_output=True)
        elif link_dir.is_symlink():
            link_dir.unlink()
    conn.close()


# ─── 4) 真实 rows / x100 产品路径集成（隔离 DuckDB + 真实文件）─────────


def _seed_rows_db(store: DuckDBStore) -> None:
    with store.write_connection() as conn:
        conn.executemany(
            "INSERT INTO price_daily_raw (stock_code, trade_date, open, close, volume, turnover) "
            "VALUES (?, CAST(? AS DATE), 1.0, ?, ?, ?)",
            [
                ("688111", "2026-07-31", 10.0, 100_000_000.0, 10_000_000.0),
                ("688111", "2026-08-03", 10.0, 2_000_000.0, 20_000_000.0),
                ("688222", "2026-07-31", 20.0, 5_000_000.0, 100_000_000.0),
                ("600519", "2026-07-31", 15.0, 100_000_000.0, 15_000_000.0),
                ("682001", "2026-07-31", 10.0, 1_000_000.0, 10_000_000.0),
            ],
        )
        conn.executemany(
            "INSERT INTO price_daily_qfq (stock_code, trade_date, open, close, volume) "
            "VALUES (?, CAST(? AS DATE), 1.0, ?, ?)",
            [
                ("688111", "2026-07-31", 9.9, 100_000_000.0),
                ("688111", "2026-08-03", 9.9, 200_000_000.0),
                ("688222", "2026-07-31", 19.9, 50_000.0),
                ("600519", "2026-07-31", 14.9, 100_000_000.0),
                ("682001", "2026-07-31", 9.9, 10_000.0),
            ],
        )
        conn.executemany(
            "INSERT INTO indicator_snapshot (stock_code, report_date, avg_volume) "
            "VALUES (?, CAST(? AS DATE), ?)",
            [
                ("688111", "2026-09-30", 50_000_000.0),
                ("688111", "2026-06-30", None),
                ("688222", "2026-09-30", 7_000_000.0),
                ("600519", "2026-09-30", 99_000_000.0),
                ("682001", "2026-09-30", 5_000_000.0),
            ],
        )
        conn.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, circ_shares) "
            "VALUES (?, ?, 'SSE', ?)",
            [
                ("688111", "金山办公", 10_000_000_000.0),
                ("688222", "号百控股", 10_000_000_000.0),
            ],
        )


def _state_store(store: DuckDBStore) -> dict[str, list[tuple]]:
    return {
        table: store.read_query(
            f"SELECT * FROM {table} ORDER BY stock_code, "
            + ("report_date" if table == _SNAP else "trade_date")
        )
        for table in (_RAW, _QFQ, _SNAP)
    }


def _install_transaction_trace(monkeypatch: pytest.MonkeyPatch) -> list[_TraceConnection]:
    traces: list[_TraceConnection] = []
    real = DuckDBStore.transaction

    @contextlib.contextmanager
    def traced(self, *args, **kwargs):
        with real(self, *args, **kwargs) as conn:
            trace = _TraceConnection(conn)
            traces.append(trace)
            yield trace

    monkeypatch.setattr(DuckDBStore, "transaction", traced)
    return traces


def _rows_env(monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, tmp_path: Path) -> Path:
    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.setattr(rows_module, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(rows_module, "PROJECT_ROOT", project_root)
    return project_root


def _run_rows(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["repair_star_volume_rows.py", *argv])
    rows_module.main()


def test_rows_main_covers_raw_qfq_avg_and_keeps_results(
    duckdb_store, database_paths, tmp_path, monkeypatch, caplog
) -> None:
    _seed_rows_db(duckdb_store)
    project_root = _rows_env(monkeypatch, database_paths, tmp_path)
    traces = _install_transaction_trace(monkeypatch)
    caplog.set_level(logging.INFO, logger=rows_module.__name__)
    _state_store(duckdb_store)
    _run_rows(monkeypatch, "--yes", "--recompute-avg-volume")
    raw = {
        (r["stock_code"], str(r["trade_date"])): r["volume"]
        for r in duckdb_store.read_query(
            "SELECT stock_code, CAST(trade_date AS VARCHAR) AS trade_date, volume FROM price_daily_raw"
        )
    }
    qfq = {
        (r["stock_code"], str(r["trade_date"])): r["volume"]
        for r in duckdb_store.read_query(
            "SELECT stock_code, CAST(trade_date AS VARCHAR) AS trade_date, volume FROM price_daily_qfq"
        )
    }
    snap = {
        (r["stock_code"], str(r["report_date"])): r["avg_volume"]
        for r in duckdb_store.read_query(
            "SELECT stock_code, CAST(report_date AS VARCHAR) AS report_date, avg_volume "
            "FROM indicator_snapshot"
        )
    }
    assert raw[("688111", "2026-07-31")] == pytest.approx(1_000_000.0)
    assert raw[("688111", "2026-08-03")] == pytest.approx(2_000_000.0)
    assert raw[("600519", "2026-07-31")] == pytest.approx(100_000_000.0)
    assert qfq[("688111", "2026-07-31")] == pytest.approx(1_000_000.0)
    assert qfq[("688111", "2026-08-03")] == pytest.approx(2_000_000.0)
    assert qfq[("688222", "2026-07-31")] == pytest.approx(5_000_000.0)
    assert qfq[("600519", "2026-07-31")] == pytest.approx(100_000_000.0)
    assert snap[("688111", "2026-09-30")] == pytest.approx(1_500_000.0)
    assert snap[("688111", "2026-06-30")] is None
    assert snap[("688222", "2026-09-30")] == pytest.approx(5_000_000.0)
    assert snap[("600519", "2026-09-30")] == pytest.approx(99_000_000.0)
    assert traces and len(traces) == 1
    dml = _dml_calls(traces[0].calls)
    assert len(dml) == 4  # raw, qfq div100, qfq x100, indicator CTE
    assert "UPDATE price_daily_raw" in dml[0]
    assert "indicator_snapshot" in dml[-1]
    messages = [r.getMessage() for r in caplog.records]
    assert any("[COVERAGE] price_daily_raw" in m and "写前目标 1 行" in m for m in messages)
    assert any("[COVERAGE] indicator_snapshot" in m and "写前目标 2 行" in m for m in messages)
    backups = sorted((project_root / ".planning").glob("maintenance-backup-star-volume-rows-*"))
    assert len(backups) == 1
    assert sorted(p.name for p in backups[0].glob("*.parquet")) == [
        "indicator_snapshot.parquet",
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    db_path = database_paths.duckdb_path
    for lock in (
        db_path.parent / _UPDATE_LOCK,
        db_path.parent / _WRITE_LOCK,
        db_path.parent.joinpath(*_LEASE_REL),
    ):
        assert not lock.exists(), lock
    assert rows_module._recompute_coverage_binding.get() is None


def test_rows_main_missing_backup_row_fails_before_any_update(
    duckdb_store, database_paths, tmp_path, monkeypatch
) -> None:
    _seed_rows_db(duckdb_store)
    project_root = _rows_env(monkeypatch, database_paths, tmp_path)
    traces = _install_transaction_trace(monkeypatch)
    before = _state_store(duckdb_store)
    real = rows_module.require_update_backup_coverage
    tampered = {"done": False}

    def _tamper(conn, **kwargs):
        if kwargs["table"] == _RAW and not tampered["done"]:
            tampered["done"] = True
            _rewrite_parquet(
                kwargs["backup_path"],
                _drop_row("688111", "trade_date", "2026-07-31"),
            )
        return real(conn, **kwargs)

    monkeypatch.setattr(rows_module, "require_update_backup_coverage", _tamper)
    with pytest.raises(BackupCoverageError, match="不在备份"):
        _run_rows(monkeypatch, "--yes", "--recompute-avg-volume")
    assert tampered["done"] is True
    assert traces and _dml_calls(traces[0].calls) == []
    assert _state_store(duckdb_store) == before
    # 文件 artifact 保留真实备份（未被 DML 写坏）；锁释放
    backups = sorted((project_root / ".planning").glob("maintenance-backup-star-volume-rows-*"))
    assert len(backups) == 1
    assert (backups[0] / "price_daily_raw.parquet").is_file()
    db_path = database_paths.duckdb_path
    for lock in (
        db_path.parent / _UPDATE_LOCK,
        db_path.parent / _WRITE_LOCK,
        db_path.parent.joinpath(*_LEASE_REL),
    ):
        assert not lock.exists(), lock


def test_rows_main_or_expanded_qfq_extra_682_fails_and_rolls_back(
    duckdb_store, database_paths, tmp_path, monkeypatch
) -> None:
    _seed_rows_db(duckdb_store)
    project_root = _rows_env(monkeypatch, database_paths, tmp_path)
    traces = _install_transaction_trace(monkeypatch)
    before = _state_store(duckdb_store)
    monkeypatch.setattr(
        rows_module,
        "_QFQ_X100_UPDATE_SQL",
        rows_module._QFQ_X100_UPDATE_SQL + " OR r.stock_code = '682001'",
    )
    with pytest.raises(BackupCoverageError, match="不在备份"):
        _run_rows(monkeypatch, "--yes")
    assert traces
    dml = _dml_calls(traces[0].calls)
    # raw 与 qfq div100 已执行；扩展 OR 的 qfq x100 UPDATE 在任何写入前被拒绝
    assert len(dml) == 2, dml
    assert "UPDATE price_daily_raw" in dml[0]
    assert "SET volume = q.volume / 100.0" in dml[1]
    assert not any("q.volume * 100.0" in sql for sql in dml)
    assert _state_store(duckdb_store) == before
    db_path = database_paths.duckdb_path
    for lock in (
        db_path.parent / _UPDATE_LOCK,
        db_path.parent / _WRITE_LOCK,
        db_path.parent.joinpath(*_LEASE_REL),
    ):
        assert not lock.exists(), lock
    assert rows_module._recompute_coverage_binding.get() is None
    assert sorted((project_root / ".planning").glob("maintenance-backup-star-volume-rows-*"))


def test_rows_main_missing_indicator_backup_key_rolls_back_and_resets_binding(
    duckdb_store, database_paths, tmp_path, monkeypatch
) -> None:
    _seed_rows_db(duckdb_store)
    project_root = _rows_env(monkeypatch, database_paths, tmp_path)
    traces = _install_transaction_trace(monkeypatch)
    before = _state_store(duckdb_store)
    real = rows_module.require_update_backup_coverage
    tampered = {"done": False}

    def _tamper_indicator(conn, **kwargs):
        if kwargs["table"] == _SNAP and not tampered["done"]:
            tampered["done"] = True
            _rewrite_parquet(
                kwargs["backup_path"],
                _drop_row("688111", "report_date", "2026-09-30"),
            )
        return real(conn, **kwargs)

    monkeypatch.setattr(rows_module, "require_update_backup_coverage", _tamper_indicator)
    with pytest.raises(BackupCoverageError, match="不在备份"):
        _run_rows(monkeypatch, "--yes", "--recompute-avg-volume")
    assert tampered["done"] is True
    assert rows_module._recompute_coverage_binding.get() is None
    assert traces
    dml = _dml_calls(traces[0].calls)
    # raw / qfq div100 / qfq x100 已执行；indicator CTE UPDATE 在写前被拒绝并整体回滚
    assert len(dml) == 3, dml
    assert "UPDATE price_daily_raw" in dml[0]
    assert not any(sql.lstrip().startswith("WITH ") for sql in dml)
    assert _state_store(duckdb_store) == before
    db_path = database_paths.duckdb_path
    for lock in (
        db_path.parent / _UPDATE_LOCK,
        db_path.parent / _WRITE_LOCK,
        db_path.parent.joinpath(*_LEASE_REL),
    ):
        assert not lock.exists(), lock
    assert sorted((project_root / ".planning").glob("maintenance-backup-star-volume-rows-*"))


def _x100_plan(raw_rows: int, boundary: str = "2026-07-31") -> list[x100_module.TablePlan]:
    item = x100_module.FixItem(
        stock_code="688111",
        boundary=boundary,
        rows=raw_rows,
        reason="ratio",
        ratio=None,
        pre_median=None,
        post_median=1.0,
        pre_turnover=None,
        post_turnover=None,
    )
    raw_plan = x100_module.TablePlan(table=_RAW, items=[item])
    qfq_plan = x100_module.TablePlan(table=_QFQ)
    return [raw_plan, qfq_plan]


def _seed_x100_db(store: DuckDBStore) -> None:
    with store.write_connection() as conn:
        conn.executemany(
            "INSERT INTO price_daily_raw (stock_code, trade_date, open, close, volume, turnover) "
            "VALUES (?, CAST(? AS DATE), 1.0, ?, ?, ?)",
            [
                ("688111", "2026-07-31", 10.0, 100_000_000.0, 10_000_000.0),
                ("688111", "2026-08-03", 10.0, 2_000_000.0, 20_000_000.0),
                ("688111", "2026-08-04", 10.0, 2_000_000.0, 20_000_000.0),
                ("600519", "2026-07-31", 15.0, 100_000_000.0, 15_000_000.0),
            ],
        )
        conn.executemany(
            "INSERT INTO price_daily_qfq (stock_code, trade_date, open, close, volume) "
            "VALUES (?, CAST(? AS DATE), 1.0, ?, ?)",
            [("688111", "2026-07-31", 9.9, 100_000_000.0)],
        )
        conn.executemany(
            "INSERT INTO indicator_snapshot (stock_code, report_date, avg_volume) "
            "VALUES (?, CAST(? AS DATE), ?)",
            [("688111", "2026-09-30", 50_000_000.0), ("688111", "2026-06-30", None)],
        )
        conn.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, circ_shares) "
            "VALUES (?, ?, 'SSE', ?)",
            [("688111", "金山办公", 10_000_000_000.0)],
        )


def _x100_env(monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, tmp_path: Path):
    monkeypatch.setenv("VD_ENV", "test")
    monkeypatch.setenv("VD_DUCKDB_PATH", str(database_paths.duckdb_path))
    monkeypatch.setenv("VD_SQLITE_PATH", str(database_paths.sqlite_path))
    monkeypatch.setenv("VD_TEST_RUN_ROOT", str(database_paths.run_root))
    backup_root = tmp_path / "x100-backup"
    backup_root.mkdir()
    options = x100_module.Options(since=x100_module.DEFAULT_SINCE)
    return backup_root, options


def test_x100_apply_plan_same_count_wrong_key_fails_before_any_update(
    duckdb_store, database_paths, tmp_path, monkeypatch
) -> None:
    _seed_x100_db(duckdb_store)
    backup_root, options = _x100_env(monkeypatch, database_paths, tmp_path)
    traces = _install_transaction_trace(monkeypatch)
    before = _state_store(duckdb_store)
    real_backup = x100_module._backup_table
    tampered = {"done": False}

    def _tamper_backup(conn, table, plan, target):
        count = real_backup(conn, table, plan, target)
        if table == _RAW and not tampered["done"]:
            tampered["done"] = True
            _rewrite_parquet(
                target,
                lambda m: m.execute(
                    "UPDATE t SET trade_date = DATE '2026-07-01' "
                    "WHERE stock_code = '688111' AND trade_date = DATE '2026-07-31'"
                ),
            )
        return count

    monkeypatch.setattr(x100_module, "_backup_table", _tamper_backup)
    with pytest.raises(BackupCoverageError, match="不在备份"):
        x100_module.apply_plan(
            duckdb_store,
            database_paths,
            _x100_plan(1),
            options=options,
            backup_root=backup_root,
            recompute_avg_volume=False,
        )
    assert tampered["done"] is True
    assert traces and _dml_calls(traces[0].calls) == []
    assert _state_store(duckdb_store) == before
    db_path = database_paths.duckdb_path
    for lock in (
        db_path.parent / _UPDATE_LOCK,
        db_path.parent / _WRITE_LOCK,
        db_path.parent.joinpath(*_LEASE_REL),
    ):
        assert not lock.exists(), lock
    assert x100_module._indicator_coverage_binding.get() is None


def test_x100_apply_plan_or_extra_600519_fails_before_any_update(
    duckdb_store, database_paths, tmp_path, monkeypatch
) -> None:
    _seed_x100_db(duckdb_store)
    backup_root, options = _x100_env(monkeypatch, database_paths, tmp_path)
    traces = _install_transaction_trace(monkeypatch)
    before = _state_store(duckdb_store)
    monkeypatch.setattr(
        x100_module,
        "_APPLY_SQL_RAW",
        x100_module._APPLY_SQL_RAW + " OR (t.stock_code = '600519')",
    )
    with pytest.raises(BackupCoverageError, match="不在备份"):
        x100_module.apply_plan(
            duckdb_store,
            database_paths,
            _x100_plan(1),
            options=options,
            backup_root=backup_root,
            recompute_avg_volume=False,
        )
    assert traces and _dml_calls(traces[0].calls) == []
    assert _state_store(duckdb_store) == before
    assert x100_module._indicator_coverage_binding.get() is None


def test_x100_indicator_backup_wrong_key_fails_and_rolls_back_raw(
    duckdb_store, database_paths, tmp_path, monkeypatch
) -> None:
    _seed_x100_db(duckdb_store)
    backup_root, options = _x100_env(monkeypatch, database_paths, tmp_path)
    traces = _install_transaction_trace(monkeypatch)
    before = _state_store(duckdb_store)
    real_indicator_backup = x100_module._backup_indicator_snapshot
    tampered = {"done": False}

    def _tamper_indicator(conn, stock_codes, target):
        count = real_indicator_backup(conn, stock_codes, target)
        if not tampered["done"]:
            tampered["done"] = True
            _rewrite_parquet(
                target,
                lambda m: m.execute(
                    "UPDATE t SET report_date = DATE '2026-06-30' "
                    "WHERE stock_code = '688111' AND report_date = DATE '2026-09-30'"
                ),
            )
        return count

    monkeypatch.setattr(x100_module, "_backup_indicator_snapshot", _tamper_indicator)
    with pytest.raises(BackupCoverageError, match="不在备份"):
        x100_module.apply_plan(
            duckdb_store,
            database_paths,
            _x100_plan(1),
            options=options,
            backup_root=backup_root,
            recompute_avg_volume=True,
        )
    assert tampered["done"] is True
    assert traces
    dml = _dml_calls(traces[0].calls)
    # raw UPDATE 已执行但 guard 失败后整体回滚；indicator avg UPDATE 未执行
    assert len(dml) == 1, dml
    assert "UPDATE price_daily_raw" in dml[0]
    assert not any("indicator_snapshot" in sql for sql in dml)
    assert _state_store(duckdb_store) == before
    db_path = database_paths.duckdb_path
    for lock in (
        db_path.parent / _UPDATE_LOCK,
        db_path.parent / _WRITE_LOCK,
        db_path.parent.joinpath(*_LEASE_REL),
    ):
        assert not lock.exists(), lock
    assert x100_module._indicator_coverage_binding.get() is None


def test_unbound_recompute_rejects_writes_and_zero_target_is_safe_noop() -> None:
    """无 path/binding：target>0 必须在 UPDATE 前抛错；原 count=0 才安全 noop。"""
    conn = duckdb.connect()
    try:
        conn.execute(
            "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
        )
        conn.execute(
            "CREATE TABLE stock_meta(stock_code VARCHAR, name VARCHAR, exchange VARCHAR, "
            "circ_shares DOUBLE)"
        )
        conn.execute(
            "CREATE TABLE indicator_snapshot(stock_code VARCHAR, report_date DATE, avg_volume DOUBLE)"
        )
        conn.executemany(
            "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?)",
            [("688111", "2026-07-31", 1_000_000.0), ("688111", "2026-08-03", 2_000_000.0)],
        )
        conn.execute(
            "INSERT INTO stock_meta VALUES ('688111', 'x', 'SSE', 10000000000.0)"
        )
        conn.execute(
            "INSERT INTO indicator_snapshot VALUES ('688111', DATE '2026-09-30', 50_000_000.0)"
        )
        assert rows_module._recompute_coverage_binding.get() is None
        assert x100_module._indicator_coverage_binding.get() is None

        # rows 无 path/binding 且原 count=1 -> 写前拒绝，DML_CALLS=[]、旧值不变
        trace_rows = _TraceConnection(conn)
        with pytest.raises(BackupCoverageError, match="未提供写前备份"):
            rows_module.recompute_avg_volume(trace_rows, ["688111"])
        assert _dml_calls(trace_rows.calls) == []
        avg = conn.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0]
        assert avg == pytest.approx(50_000_000.0)

        # x100 无 binding 且目标行存在 -> 写前拒绝，DML_CALLS=[]、旧值不变
        trace_x100 = _TraceConnection(conn)
        with pytest.raises(BackupCoverageError, match="未提供写前备份"):
            x100_module._recompute_avg_volume(trace_x100, ["688111"], 20, 0.5)
        assert _dml_calls(trace_x100.calls) == []
        assert conn.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] == pytest.approx(50_000_000.0)

        # 目标行为空（avg NULL）-> 原 count=0 可安全返回 0/无 UPDATE
        conn.execute(
            "UPDATE indicator_snapshot SET avg_volume = NULL WHERE stock_code = '688111'"
        )
        trace_rows0 = _TraceConnection(conn)
        assert rows_module.recompute_avg_volume(trace_rows0, ["688111"]) == 0
        assert _dml_calls(trace_rows0.calls) == []
        trace_x100_zero = _TraceConnection(conn)
        handled, needs_full = x100_module._recompute_avg_volume(
            trace_x100_zero, ["688111"], 20, 0.5
        )
        assert handled == 1 and needs_full == []
        assert _dml_calls(trace_x100_zero.calls) == []
        assert conn.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] is None
    finally:
        conn.close()


def test_rows_recompute_explicit_backup_path_guards_before_update(cov, caplog) -> None:
    paths, backup_dir = cov
    conn = duckdb.connect()
    try:
        conn.execute(
            "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
        )
        conn.executemany(
            "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?)",
            [("688111", "2026-07-31", 1_000_000.0), ("688111", "2026-08-03", 2_000_000.0)],
        )
        conn.execute(
            "CREATE TABLE indicator_snapshot(stock_code VARCHAR, report_date DATE, avg_volume DOUBLE)"
        )
        conn.executemany(
            "INSERT INTO indicator_snapshot VALUES (?, CAST(? AS DATE), ?)",
            [("688111", "2026-09-30", 50_000_000.0), ("688222", "2026-09-30", 7_000_000.0)],
        )
        backup = _copy_to(
            conn,
            "SELECT * FROM indicator_snapshot WHERE stock_code = '688111'",
            backup_dir / "indicator_snapshot.parquet",
        )
        conn.execute("BEGIN TRANSACTION")
        trace = _TraceConnection(conn)
        assert rows_module.recompute_avg_volume(
            trace,
            ["688111"],
            backup_indicator_path=backup,
            backup_dir=backup_dir,
            paths=paths,
        ) == 1
        dml = _dml_calls(trace.calls)
        assert len(dml) == 1 and "UPDATE indicator_snapshot" in dml[0]
        assert conn.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] == pytest.approx(1_500_000.0)
        conn.execute("COMMIT")

        # 备份缺目标 key：必须在 UPDATE 前失败且 DML_CALLS=[]
        _rewrite_parquet(backup, _drop_row("688111", "report_date", "2026-09-30"))
        conn.execute("BEGIN TRANSACTION")
        trace2 = _TraceConnection(conn)
        with pytest.raises(BackupCoverageError, match="备份 parquet 为 0 行|不在备份"):
            rows_module.recompute_avg_volume(
                trace2,
                ["688111"],
                backup_indicator_path=backup,
                backup_dir=backup_dir,
                paths=paths,
            )
        assert _dml_calls(trace2.calls) == []
        conn.execute("ROLLBACK")
        assert conn.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] == pytest.approx(1_500_000.0)

        # 显式给 path 但不给已验证 paths -> 明确异常
        conn.execute("BEGIN TRANSACTION")
        with pytest.raises(BackupCoverageError, match="paths"):
            rows_module.recompute_avg_volume(
                _TraceConnection(conn), ["688111"], backup_indicator_path=backup
            )
        conn.execute("ROLLBACK")
        assert "未提供" not in " ".join(r.getMessage() for r in caplog.records)
    finally:
        conn.close()


def test_x100_bound_artifact_guards_before_indicator_update(cov) -> None:
    paths, backup_dir = cov
    conn = duckdb.connect()
    try:
        conn.execute(
            "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
        )
        conn.executemany(
            "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?)",
            [("688111", "2026-07-31", 1_000_000.0), ("688111", "2026-08-03", 2_000_000.0)],
        )
        conn.execute(
            "CREATE TABLE stock_meta(stock_code VARCHAR, name VARCHAR, exchange VARCHAR, "
            "circ_shares DOUBLE)"
        )
        conn.execute("INSERT INTO stock_meta VALUES ('688111', 'x', 'SSE', 10000000000.0)")
        conn.execute(
            "CREATE TABLE indicator_snapshot(stock_code VARCHAR, report_date DATE, avg_volume DOUBLE)"
        )
        conn.execute(
            "INSERT INTO indicator_snapshot VALUES ('688111', DATE '2026-09-30', 50_000_000.0)"
        )
        backup = _copy_to(
            conn, "SELECT * FROM indicator_snapshot", backup_dir / "indicator_snapshot.parquet"
        )
        conn.execute("BEGIN TRANSACTION")
        trace = _TraceConnection(conn)
        token = x100_module._bind_indicator_coverage(
            trace, backup_dir=backup_dir, backup_path=backup, paths=paths
        )
        try:
            handled, needs_full = x100_module._recompute_avg_volume(
                trace, ["688111"], 20, 0.5
            )
        finally:
            x100_module._reset_indicator_coverage(token)
        assert x100_module._indicator_coverage_binding.get() is None
        assert handled == 1 and needs_full == []
        dml = _dml_calls(trace.calls)
        assert len(dml) == 1 and "UPDATE indicator_snapshot" in dml[0]
        assert conn.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] == pytest.approx(500_000.0)
        conn.execute("COMMIT")

        # 备份 key 错（count 相同）：在 avg UPDATE 前失败，DML_CALLS=[]
        _rewrite_parquet(
            backup,
            lambda m: m.execute(
                "UPDATE t SET report_date = DATE '2026-06-30' WHERE stock_code = '688111'"
            ),
        )
        conn.execute("BEGIN TRANSACTION")
        trace2 = _TraceConnection(conn)
        token2 = x100_module._bind_indicator_coverage(
            trace2, backup_dir=backup_dir, backup_path=backup, paths=paths
        )
        try:
            with pytest.raises(BackupCoverageError, match="不在备份"):
                x100_module._recompute_avg_volume(trace2, ["688111"], 20, 0.5)
        finally:
            x100_module._reset_indicator_coverage(token2)
        assert x100_module._indicator_coverage_binding.get() is None
        assert _dml_calls(trace2.calls) == []
        conn.execute("ROLLBACK")
        assert conn.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] == pytest.approx(500_000.0)
    finally:
        conn.close()


def test_rows_context_binding_token_reset_mismatch_and_consecutive_cleanup(cov) -> None:
    paths, backup_dir = cov
    conn_a = duckdb.connect()
    conn_b = duckdb.connect()
    try:
        for conn in (conn_a, conn_b):
            conn.execute(
                "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
            )
            conn.execute(
                "CREATE TABLE indicator_snapshot(stock_code VARCHAR, report_date DATE, avg_volume DOUBLE)"
            )
            conn.executemany(
                "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?)",
                [
                    ("688111", "2026-07-31", 1_000_000.0),
                    ("688111", "2026-08-03", 2_000_000.0),
                ],
            )
            conn.execute(
                "INSERT INTO indicator_snapshot VALUES "
                "('688111', DATE '2026-09-30', 50_000_000.0)"
            )
        backup = _copy_to(
            conn_a,
            "SELECT * FROM indicator_snapshot",
            backup_dir / "indicator_snapshot.parquet",
        )
        conn_a.execute("BEGIN TRANSACTION")
        trace_a = _TraceConnection(conn_a)
        trace_b = _TraceConnection(conn_b)
        token = rows_module._bind_recompute_coverage(
            trace_a, backup_dir=backup_dir, backup_path=backup, paths=paths
        )
        try:
            bound = rows_module._recompute_coverage_binding.get()
            assert bound is not None and bound[0] is trace_a
            with pytest.raises(BackupCoverageError, match="不一致"):
                rows_module.recompute_avg_volume(trace_b, ["688111"])
            assert _dml_calls(trace_b.calls) == []
            assert rows_module.recompute_avg_volume(trace_a, ["688111"]) == 1
            assert len(_dml_calls(trace_a.calls)) == 1
        finally:
            rows_module._reset_recompute_coverage(token)
        conn_a.execute("COMMIT")
        assert rows_module._recompute_coverage_binding.get() is None
        avg = conn_a.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0]
        assert avg == pytest.approx(1_500_000.0)

        # 连续调用：Token 复位后无旧绑定，target>0 必须写前拒绝且不写
        trace_c = _TraceConnection(conn_a)
        with pytest.raises(BackupCoverageError, match="未提供写前备份"):
            rows_module.recompute_avg_volume(trace_c, ["688111"])
        assert _dml_calls(trace_c.calls) == []
        assert conn_a.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] == pytest.approx(1_500_000.0)

        # with-scope 内失败也必须按 Token 复位；之后无绑定调用同样拒绝
        bad_dir = backup_dir / "rows-bad-scope"
        bad_dir.mkdir()
        bad_backup = _copy_to(
            conn_a,
            "SELECT * FROM indicator_snapshot WHERE FALSE",
            bad_dir / "indicator_snapshot.parquet",
        )
        with pytest.raises(BackupCoverageError), rows_module._recompute_coverage_scope(
            trace_a,
            backup_dir=bad_dir,
            backup_path=bad_backup,
            paths=paths,
        ):
            conn_a.execute("BEGIN TRANSACTION")
            try:
                rows_module.recompute_avg_volume(trace_a, ["688111"])
            finally:
                conn_a.execute("ROLLBACK")
        assert rows_module._recompute_coverage_binding.get() is None
        trace_d = _TraceConnection(conn_a)
        with pytest.raises(BackupCoverageError, match="未提供写前备份"):
            rows_module.recompute_avg_volume(trace_d, ["688111"])
        assert _dml_calls(trace_d.calls) == []

        # 嵌套 scope：内层退出恢复外层绑定，外层退出恢复 None
        with rows_module._recompute_coverage_scope(
            trace_a, backup_dir=backup_dir, backup_path=backup, paths=paths
        ):
            outer = rows_module._recompute_coverage_binding.get()
            assert outer is not None and outer[0] is trace_a
            with rows_module._recompute_coverage_scope(
                trace_a,
                backup_dir=bad_dir,
                backup_path=bad_backup,
                paths=paths,
            ):
                inner = rows_module._recompute_coverage_binding.get()
                assert inner is not None and inner[2] == bad_backup
            assert rows_module._recompute_coverage_binding.get() == outer
        assert rows_module._recompute_coverage_binding.get() is None
    finally:
        conn_a.close()
        conn_b.close()


def test_x100_context_binding_token_reset_mismatch_and_consecutive_cleanup(cov) -> None:
    paths, backup_dir = cov
    conn_a = duckdb.connect()
    conn_b = duckdb.connect()
    try:
        conn_a.execute(
            "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
        )
        conn_a.executemany(
            "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?)",
            [
                ("688111", "2026-07-31", 1_000_000.0),
                ("688111", "2026-08-03", 2_000_000.0),
            ],
        )
        conn_a.execute(
            "CREATE TABLE stock_meta(stock_code VARCHAR, name VARCHAR, exchange VARCHAR, "
            "circ_shares DOUBLE)"
        )
        conn_a.execute(
            "INSERT INTO stock_meta VALUES ('688111', 'x', 'SSE', 10000000000.0)"
        )
        conn_a.execute(
            "CREATE TABLE indicator_snapshot(stock_code VARCHAR, report_date DATE, avg_volume DOUBLE)"
        )
        conn_a.execute(
            "INSERT INTO indicator_snapshot VALUES "
            "('688111', DATE '2026-09-30', 50_000_000.0)"
        )
        backup = _copy_to(
            conn_a,
            "SELECT * FROM indicator_snapshot",
            backup_dir / "indicator_snapshot.parquet",
        )
        conn_a.execute("BEGIN TRANSACTION")
        trace_a = _TraceConnection(conn_a)
        trace_b = _TraceConnection(conn_b)
        token = x100_module._bind_indicator_coverage(
            trace_a, backup_dir=backup_dir, backup_path=backup, paths=paths
        )
        try:
            bound = x100_module._indicator_coverage_binding.get()
            assert bound is not None and bound[0] is trace_a
            with pytest.raises(BackupCoverageError, match="不一致"):
                x100_module._recompute_avg_volume(trace_b, ["688111"], 20, 0.5)
            assert _dml_calls(trace_b.calls) == []
            handled, needs_full = x100_module._recompute_avg_volume(
                trace_a, ["688111"], 20, 0.5
            )
            assert handled == 1 and needs_full == []
            assert len(_dml_calls(trace_a.calls)) == 1
        finally:
            x100_module._reset_indicator_coverage(token)
        conn_a.execute("COMMIT")
        assert x100_module._indicator_coverage_binding.get() is None
        avg = conn_a.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0]
        assert avg == pytest.approx(500_000.0)

        # 连续调用：复位后无旧绑定；会写行则写前拒绝，DML_CALLS=[]
        trace_c = _TraceConnection(conn_a)
        with pytest.raises(BackupCoverageError, match="未提供写前备份"):
            x100_module._recompute_avg_volume(trace_c, ["688111"], 20, 0.5)
        assert _dml_calls(trace_c.calls) == []
        assert conn_a.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] == pytest.approx(500_000.0)

        # with-scope 内失败也 reset
        bad_dir = backup_dir / "x100-bad-scope"
        bad_dir.mkdir()
        bad_backup = _copy_to(
            conn_a,
            "SELECT * FROM indicator_snapshot WHERE FALSE",
            bad_dir / "indicator_snapshot.parquet",
        )
        with pytest.raises(BackupCoverageError), x100_module._indicator_coverage_scope(
            trace_a,
            backup_dir=bad_dir,
            backup_path=bad_backup,
            paths=paths,
        ):
            conn_a.execute("BEGIN TRANSACTION")
            try:
                x100_module._recompute_avg_volume(trace_a, ["688111"], 20, 0.5)
            finally:
                conn_a.execute("ROLLBACK")
        assert x100_module._indicator_coverage_binding.get() is None
        trace_d = _TraceConnection(conn_a)
        with pytest.raises(BackupCoverageError, match="未提供写前备份"):
            x100_module._recompute_avg_volume(trace_d, ["688111"], 20, 0.5)
        assert _dml_calls(trace_d.calls) == []

        # 目标行为空（avg NULL）：无绑定也可安全 no-op，不执行 UPDATE
        conn_a.execute(
            "UPDATE indicator_snapshot SET avg_volume = NULL WHERE stock_code = '688111'"
        )
        trace_zero = _TraceConnection(conn_a)
        handled, needs_full = x100_module._recompute_avg_volume(
            trace_zero, ["688111"], 20, 0.5
        )
        assert handled == 1 and needs_full == []
        assert _dml_calls(trace_zero.calls) == []
        assert conn_a.execute(
            "SELECT avg_volume FROM indicator_snapshot WHERE stock_code = '688111'"
        ).fetchone()[0] is None

        # 嵌套 scope：内层恢复外层绑定，外层恢复 None
        with x100_module._indicator_coverage_scope(
            trace_a, backup_dir=backup_dir, backup_path=backup, paths=paths
        ):
            outer = x100_module._indicator_coverage_binding.get()
            assert outer is not None and outer[0] is trace_a
            with x100_module._indicator_coverage_scope(
                trace_a,
                backup_dir=bad_dir,
                backup_path=bad_backup,
                paths=paths,
            ):
                inner = x100_module._indicator_coverage_binding.get()
                assert inner is not None and inner[2] == bad_backup
            assert x100_module._indicator_coverage_binding.get() == outer
        assert x100_module._indicator_coverage_binding.get() is None
    finally:
        conn_a.close()
        conn_b.close()
