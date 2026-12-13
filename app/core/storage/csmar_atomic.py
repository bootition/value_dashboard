"""CSMAR 导入脚本的唯一原子写实现（reports/211 I3c；AGENTS R1）。

三个 CSMAR 全量导入脚本（indicator_supplement / statement_items / tables_full）
此前各自复制了同一套「计划校验 → 目标 schema 校验 → 备份并回读 → DELETE
source='csmar' → INSERT BY NAME → 行数/批次对账」逻辑。同一事实只能有一处实现：
本模块是唯一版本。脚本只负责读源文件、做值列清洗、决定计划内表名（KNOWN_TABLES）
与 ADAPTER_VERSION，以及各自 dry-run summary 的形状。

固定顺序与失败语义：

1. ``validate_plans``：计划内表名 + 简单标识符、字段非空、数据非空、无重复表、
   report_date 可解析、主键 (stock_code, report_date) 唯一 —— 在打开事务前拒绝；
2. 同一 ``duck.transaction()`` 内校验目标 schema（缺列会被 BY NAME 静默丢列），
   统计写前 total / source='csmar' 行数，把全表 COPY 到 Parquet 并回读行数；
   回读必须等于写前总数，否则拒绝 DELETE；
3. 逐表 DELETE ``source='csmar'`` + INSERT BY NAME，按
   ``after_total == before_total - before_source + len(data)``、
   ``after_source`` / ``after_other`` 对账，并写入/回读 fetch_batch；
4. 任一步异常 → 事务回滚；回滚后按写前快照复验行数，确认恢复后再抛原异常。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.storage.cold_archive_guard import ensure_writable_tables

logger = logging.getLogger(__name__)

#: 三个脚本共用的来源标记；DELETE 只允许命中这一来源的行。
SOURCE = "csmar"
#: 表名会被拼进 SQL，只允许简单标识符。
_SIMPLE_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_KEY_COLUMNS = ("stock_code", "report_date")
_PROVENANCE_COLUMNS = ("source", "fetch_time", "batch_id")


@dataclass(frozen=True)
class TablePlan:
    """一张表的导入计划：目标表名、字段、已清洗数据、源文件摘要 digest。"""

    table: str
    fields: tuple[str, ...]
    frame: pd.DataFrame
    digest: str


def validate_plans(plans: Sequence[TablePlan], known_tables: Collection[str]) -> None:
    """在备份/DELETE 之前拒绝一切会写坏库的输入（纯内存校验）。"""
    if not plans:
        raise ValueError("没有可导入的表")
    seen: set[str] = set()
    for plan in plans:
        table = plan.table
        if table not in known_tables or not _SIMPLE_IDENT.fullmatch(table):
            raise ValueError(f"目标表不在计划内（拒绝删除/写入）: {table!r}")
        if table in seen:
            raise ValueError(f"目标表重复出现在计划内: {table!r}")
        seen.add(table)
        fields = list(plan.fields)
        if not fields:
            raise ValueError(f"{table}: 字段清单为空")
        frame = plan.frame
        if frame is None or len(frame) == 0:
            raise ValueError(f"{table}: 源数据为空，拒绝先 DELETE 再写 0 行")
        missing = [column for column in (*_KEY_COLUMNS, *fields) if column not in frame.columns]
        if missing:
            raise ValueError(f"{table}: 数据缺少列 {missing}")
        dates = pd.to_datetime(frame["report_date"], errors="coerce")
        if bool(dates.isna().any()):
            raise ValueError(f"{table}: report_date 存在空值/无法解析，拒绝写库")
        duplicated = frame[list(_KEY_COLUMNS)].duplicated(keep=False)
        if bool(duplicated.any()):
            sample = frame.loc[duplicated, list(_KEY_COLUMNS)].head(3).to_dict("records")
            raise ValueError(f"{table}: 主键 (stock_code, report_date) 重复，拒绝写库: {sample}")


def plan_preview(plan: TablePlan) -> dict[str, Any]:
    """dry-run 的公共计划形状；脚本可在此基础上追加自己的字段（如 non_null）。

    只读 DataFrame，不连接数据库 —— dry-run 因此不产生任何 DDL/DML。
    """
    frame = plan.frame
    return {
        "rows": len(frame),
        "columns": len(plan.fields),
        "stocks": int(frame["stock_code"].nunique()),
        "report_date_range": f"{frame['report_date'].min()}~{frame['report_date'].max()}",
        "digest": plan.digest[:12],
    }


def _target_columns(connection: Any, table: str) -> set[str]:
    rows = connection.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchall()
    return {str(row[0]) for row in rows}


def _validate_target_schema(connection: Any, table: str, fields: Sequence[str]) -> None:
    columns = _target_columns(connection, table)
    required = {*_KEY_COLUMNS, *_PROVENANCE_COLUMNS, *fields}
    missing = sorted(required - columns)
    if missing:
        raise ValueError(
            f"{table}: 目标表 schema 缺少列 {missing}；BY NAME 会静默丢列，拒绝写库"
        )


def backup_table(connection: Any, table: str, destination: Path) -> int:
    """备份到 Parquet 并回读行数；返回备份里的实际行数。"""
    if not _SIMPLE_IDENT.fullmatch(table):
        raise ValueError(f"非法表名: {table!r}")
    target = str(destination).replace("'", "''")
    connection.execute(f"COPY (SELECT * FROM {table}) TO '{target}' (FORMAT PARQUET)")
    row = connection.execute("SELECT count(*) FROM read_parquet(?)", [str(destination)]).fetchone()
    return int(row[0])


def delete_source_rows(
    connection: Any, table: str, *, known_tables: Collection[str]
) -> None:
    """只删 source='csmar' 行；表名先过计划内白名单 + 标识符校验（终止写库）。"""
    if table not in known_tables or not _SIMPLE_IDENT.fullmatch(table):
        raise ValueError(f"未登记 DELETE 的目标表（终止写库）: {table!r}")
    connection.execute(f"DELETE FROM {table} WHERE source = ?", [SOURCE])


def build_rows(plan: TablePlan, fetched_at: datetime, batch_id: str) -> pd.DataFrame:
    """把透视图补齐成目标行：主键 + 值列 + 溯源列（source/fetch_time/batch_id）。"""
    data = plan.frame[[*_KEY_COLUMNS, *plan.fields]].copy()
    data["report_date"] = pd.to_datetime(data["report_date"])
    data["source"] = SOURCE
    data["fetch_time"] = fetched_at
    data["batch_id"] = batch_id
    return data


def _counts(connection: Any, table: str) -> tuple[int, int, int]:
    """返回 (总行数, csmar 来源行数, 其他来源行数)。"""
    total = int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    source_rows = int(
        connection.execute(f"SELECT count(*) FROM {table} WHERE source = ?", [SOURCE]).fetchone()[0]
    )
    other_rows = int(
        connection.execute(
            f"SELECT count(*) FROM {table} WHERE source <> ?", [SOURCE]
        ).fetchone()[0]
    )
    return total, source_rows, other_rows


def _write_table(
    connection: Any,
    plan: TablePlan,
    data: pd.DataFrame,
    fetched_at: datetime,
    batch_id: str,
    *,
    known_tables: Collection[str],
    adapter_version: str,
    before_total: int,
    before_source: int,
) -> dict[str, Any]:
    """在调用方事务内 DELETE + INSERT + 写 fetch_batch，并逐项对账。"""
    table = plan.table
    view = f"_csmar_atomic_{table[:20]}"
    connection.register(view, data)
    try:
        delete_source_rows(connection, table, known_tables=known_tables)
        connection.execute(f"INSERT INTO {table} BY NAME SELECT * FROM {view}")
    finally:
        connection.unregister(view)

    after_total, after_source, after_other = _counts(connection, table)
    expected_total = before_total - before_source + len(data)
    if after_total != expected_total:
        raise RuntimeError(
            f"{table}: 行数对账失败 after={after_total} != "
            f"before({before_total}) - before_source({before_source}) + inserted({len(data)})"
        )
    if after_source != len(data):
        raise RuntimeError(f"{table}: csmar 来源行数 {after_source} != 本次写入 {len(data)}")
    if after_other != before_total - before_source:
        raise RuntimeError(
            f"{table}: 非 csmar 来源被误删/误增（{after_other} != {before_total - before_source}）"
        )

    batch_key = f"{batch_id}-{table}"
    report_range = f"{data['report_date'].min().date()}~{data['report_date'].max().date()}"
    connection.execute(
        """INSERT INTO fetch_batch (batch_id, data_type, source, adapter_version, fetch_time,
           raw_response_hash, row_count, report_date_range, confidence)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [batch_key, table, SOURCE, adapter_version, fetched_at, plan.digest[:32], len(data),
         report_range, "strict"],
    )
    row = connection.execute(
        """SELECT data_type, source, row_count, raw_response_hash, report_date_range
           FROM fetch_batch WHERE batch_id = ?""",
        [batch_key],
    ).fetchall()
    if len(row) != 1:
        raise RuntimeError(f"{table}: fetch_batch 回读行数异常: {len(row)}")
    got = row[0]
    if (str(got[0]), str(got[1]), int(got[2]), str(got[3]), str(got[4])) != (
        table, SOURCE, len(data), plan.digest[:32], report_range
    ):
        raise RuntimeError(f"{table}: fetch_batch 回读与写入不一致: {got}")
    return {"rows": len(data), "columns": len(plan.fields), "after_total": after_total}


def _verify_rollback_restored(
    duck: Any,
    snapshots: dict[str, tuple[int, int]],
    cause: Exception,
    log: logging.Logger,
) -> None:
    """事务失败后复验写前快照确实恢复；读不到库时保留原异常（fail-open 记警告）。"""
    if not snapshots:
        return
    try:
        with duck.read_connection() as connection:
            restored = {table: _counts(connection, table)[:2] for table in snapshots}
    except Exception as read_error:  # noqa: BLE001 - 不能让复验失败吞掉原异常
        log.warning("回滚后恢复复验读取失败（保留原异常）: %s", read_error)
        return
    broken = {
        table: (restored[table], expected)
        for table, expected in snapshots.items()
        if restored[table] != expected
    }
    if broken:
        raise RuntimeError(f"事务回滚后行数未恢复（表: (实际, 写前)）: {broken}") from cause


def execute_atomic_write(
    duck: Any,
    plans: Sequence[TablePlan],
    *,
    known_tables: Collection[str],
    backup_root: Path,
    fetched_at: datetime,
    batch_id: str,
    adapter_version: str,
    log: logging.Logger | None = None,
) -> dict[str, dict[str, Any]]:
    """单事务完成备份 + 全部表 DELETE/INSERT/fetch_batch；任一失败整体回滚。

    调用方必须已持有 exclusive_update（跨进程单写者锁）；本函数只负责 DuckDB
    事务边界与对账，不自己抢锁、不做 schema 初始化。
    """
    log = log or logger
    validate_plans(plans, known_tables)
    backup_root.mkdir(parents=True, exist_ok=True)
    snapshots: dict[str, tuple[int, int]] = {}
    summary: dict[str, dict[str, Any]] = {}
    try:
        with duck.transaction() as connection:
            ensure_writable_tables(connection, [plan.table for plan in plans])
            for plan in plans:
                _validate_target_schema(connection, plan.table, plan.fields)
                before_total, before_source, _other = _counts(connection, plan.table)
                backup_path = backup_root / f"{plan.table}.parquet"
                backed_up = backup_table(connection, plan.table, backup_path)
                if backed_up != before_total:
                    raise RuntimeError(
                        f"{plan.table}: 备份不可信（回读 {backed_up} 行 != "
                        f"写前 {before_total} 行），拒绝 DELETE"
                    )
                log.info(
                    "[BACKUP] %s: %d 行（含 csmar %d 行）-> %s",
                    plan.table, before_total, before_source, backup_path,
                )
                snapshots[plan.table] = (before_total, before_source)
            for plan in plans:
                data = build_rows(plan, fetched_at, batch_id)
                if len(data) != len(plan.frame):
                    raise RuntimeError(
                        f"{plan.table}: 组装后的行数 {len(data)} != 源行数 {len(plan.frame)}"
                    )
                before_total, before_source = snapshots[plan.table]
                summary[plan.table] = _write_table(
                    connection, plan, data, fetched_at, batch_id,
                    known_tables=known_tables,
                    adapter_version=adapter_version,
                    before_total=before_total,
                    before_source=before_source,
                )
    except Exception as error:
        _verify_rollback_restored(duck, snapshots, error, log)
        raise
    return summary

