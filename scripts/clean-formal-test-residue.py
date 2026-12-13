"""清理正式库测试期残留（一次性维护脚本）。

来源：2026-07-17~21 功能/S1 测试期直接写入正式库的 DSL 表达式草稿/发布与筛选结果
（路径隔离契约于 2026-08-02 生效，此后测试不再触碰正式库）。见
`docs/reports/54_TEST_RESIDUE_AND_PROGRESS_REPORT_2026-08-07.md`。

安全契约（默认 dry-run；只有显式双授权才写）：

1. **两段授权分离**：正式库路径授权只走
   `require_formal_maintenance_paths()`（VD_ENV=formal + VD_FORMAL_ACK=confirmed
   + 路径规格），它不含任何删除许可；本次删除许可只由
   `--execute --confirm DELETE_FORMAL_TEST_RESIDUE` 给出。
2. **default dry-run**：无参数时只做只读 SELECT，不取写锁、不建备份目录、
   不执行任何 DDL/DML。
3. **固定范围**：表集合固定为 dsl_expressions / screening_results，时窗固定为
   2026-07-22 00:00（北京时间）之前。任何一行 created_at 为 NULL、无法解析、
   或 >= 截止时刻，整个任务拒绝（一行都不删），而不是只跳过 MAX。
4. **单写者 + 单事务**：真实 `exclusive_update`（DuckDB 写锁）内开同一个
   SQLite `BEGIN IMMEDIATE` 事务，两表共享该事务。事务内重新 SELECT 全部候选、
   检查引用、备份并回读之后才做 DML；删除按精确 rowid 逐条执行。
5. **时区归一**：两表 created_at 的真实 schema 都是
   `TIMESTAMP DEFAULT CURRENT_TIMESTAMP`（`app/core/storage/schema.py:1397`
   与 `:1435`），SQLite 的 `CURRENT_TIMESTAMP` 写的是 **UTC 的 naive 文本**；
   因此 naive 值按 UTC 解释（复用 `watchlist_ops._parse_created_at` 这一份既有
   UTC 语义，不在这里另写一份）再 `astimezone(CN_TZ)`，带 offset / Z 的值按
   真实时刻归一，最后与原 cutoff 比较。
6. **引用守卫（不级联）**：dsl_dependencies 的外键、watchlist.source_result_id
   的外键、screening_rules.locked_indicators 里对 (name, version) 的逻辑锁引用，
   以及 rule_json（conditions / sort / columns）对已发布 DSL 表达式的引用，
   都在 DML 前显式解析/查询；发现引用就拒绝，**绝不 cascade 清子表**。
   rule_json 的引用集走 `resolve_rule_indicator_locks()`（与规则保存/运行的
   同一实现）——空锁/部分锁不豁免引用，坏 rule_json 或解析不了引用集一律 fail
   closed。删除后按同一 cohort 复核（两表为空 + 无新死链），不满足即回滚。
7. **备份先行**：逐表保存 rowid + 整行 JSON，flush+fsync 并回读逐字比对；
   备份写入/落盘/回读任何一步失败都在 DML 之前拒绝。
8. **失败即回滚**：第二张表触发器失败、sqlite_sequence 处理失败、提交失败都会
   让两表恢复原值（已写出的备份文件保留在 maintenance_backups/，是审计证据）。
9. **幂等**：两表都为空视为无操作（不写、不建备份）。

用法：
  set VD_ENV=formal & set VD_FORMAL_ACK=confirmed
  set VD_DUCKDB_PATH=data\\valuedashboard.duckdb
  set VD_SQLITE_PATH=data\\valuedashboard.sqlite
  python scripts/clean-formal-test-residue.py                       # dry-run
  python scripts/clean-formal-test-residue.py --execute --confirm DELETE_FORMAL_TEST_RESIDUE
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIRM_DELETE_FORMAL_TEST_RESIDUE = "DELETE_FORMAL_TEST_RESIDUE"
TABLES = ("dsl_expressions", "screening_results")
_ALLOWED_TABLES = frozenset(TABLES)
#: 北京时间 cutoff（与原脚本同一时窗，2026-07-22 00:00）。用 offset 字面量而非
#: timezone(timedelta(hours=8))，避免在别处复制 RG1 的时区定义。
TEST_WINDOW_END = datetime.fromisoformat("2026-07-22T00:00:00+08:00")

Query = Callable[[str, list[Any]], list[dict[str, Any]]]


class ResidueGuardError(RuntimeError):
    """清理无法被证明安全：此时一行都不许删，调用方必须人工核实。"""


def _validated_tables() -> tuple[str, ...]:
    """表名只能来自模块常量白名单；越界时在任何 SQL 之前拒绝。"""
    tables = tuple(TABLES)
    if len(set(tables)) != len(tables) or not set(tables) <= _ALLOWED_TABLES:
        allowed = sorted(_ALLOWED_TABLES)
        raise ResidueGuardError(
            f"refusing unknown table set {tables!r}; allowed tables are {allowed!r}"
        )
    return tables


def _store_query(store: Any) -> Query:
    """dry-run 用的只读查询口（SQLiteStore.query 走 query_only 只读连接）。"""

    def run(sql: str, params: list[Any]) -> list[dict[str, Any]]:
        return [dict(row) for row in store.query(sql, params)]

    return run


def _connection_query(connection: Any) -> Query:
    """事务内查询口：和 DML 共用同一个 BEGIN IMMEDIATE 连接。"""

    def run(sql: str, params: list[Any]) -> list[dict[str, Any]]:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]

    return run


def _run_required(run: Query, sql: str, params: list[Any], purpose: str) -> list[dict[str, Any]]:
    """引用检查查询失败（表缺失/连接异常）时 fail closed，不当作没有引用。"""
    try:
        return run(sql, params)
    except sqlite3.Error as error:
        raise ResidueGuardError(f"cannot verify {purpose}: {error}") from error


def _select_all(run: Query, tables: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
    """选出待删 cohort 的全部行（含精确 rowid 与全部列）。

    必须逐行 SELECT：原实现的 MAX(created_at) 会被 NULL 与字符串混排骗过，
    也发现不了中间有一行越窗。
    """
    return {
        # table 只可能来自 _validated_tables() 的固定白名单，不接受调用方输入。
        table: run(f"SELECT rowid AS __rowid, * FROM {table} ORDER BY rowid", [])
        for table in tables
    }


def _normalise_created_at(raw: Any) -> datetime:
    """把 created_at 归一到北京时间，再与 cutoff 比较。

    两表 created_at 的真实 schema 是 `DEFAULT CURRENT_TIMESTAMP`
    （`app/core/storage/schema.py:1397` / `:1435`），SQLite 的
    `CURRENT_TIMESTAMP` 写的是 **UTC 的 naive 文本**（同一事实在 RG1 白名单
    `scripts/check_rework_guards.py` 与 `watchlist_ops._parse_created_at`
    里都已登记）。所以：

    - naive 值 = UTC，先按 UTC 解析再 `astimezone(CN_TZ)`。把 naive 当北京时间
      会把截止时刻前 8 小时内的越窗行当成合法残留（2026-07-21 20:00:00 实际是
      2026-07-22 04:00+08，必须拒绝）；
    - 带 offset / Z 的值按真实时刻 `astimezone(CN_TZ)`，与同一 instant 的 naive
      文本得到同一结论；
    - NULL / 空串 / 无法解析 -> ValueError，调用方整体拒绝（绝不猜测）。

    naive 语义复用 `watchlist_ops._parse_created_at`（`CURRENT_TIMESTAMP` 的
    既有 UTC 实现）；这里只负责比较，不定义第三份 UTC 规则。
    """
    from app.core.financial_period import CN_TZ
    from app.core.watchlist_ops import _parse_created_at

    if raw is None:
        raise ValueError("created_at IS NULL")
    text = str(raw).strip()
    if not text:
        raise ValueError("created_at is blank")
    documented_utc = _parse_created_at(text)  # CURRENT_TIMESTAMP 的 naive -> aware UTC
    if documented_utc is not None:
        return documented_utc.astimezone(CN_TZ)
    # 非 CURRENT_TIMESTAMP 形状的值只接受**显式时区**（+08:00 / Z / +00:00 ...）；
    # 仍是 naive 的文本说明它不在已登记的 UTC 语义里，拒绝而不是猜。
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"unsupported naive timestamp: {text!r}")
    return parsed.astimezone(CN_TZ)


def _require_window(rows_by_table: dict[str, list[dict[str, Any]]]) -> None:
    """逐行校验时窗；任一行不合法则整个任务拒绝（不做跳过坏行）。"""
    for table, rows in rows_by_table.items():
        for row in rows:
            raw = row.get("created_at")
            rowid = row.get("__rowid")
            try:
                created = _normalise_created_at(raw)
            except (TypeError, ValueError) as error:
                raise ResidueGuardError(
                    f"{table} rowid={rowid!r} created_at={raw!r} cannot be normalised "
                    f"({error}); refusing the whole cleanup"
                ) from error
            if created >= TEST_WINDOW_END:
                raise ResidueGuardError(
                    f"{table} rowid={rowid!r} created_at={raw!r} -> {created.isoformat()} "
                    f"is not before {TEST_WINDOW_END.isoformat()}; refusing the whole cleanup"
                )


def _row_id(row: dict[str, Any]) -> int:
    try:
        return int(row["id"])
    except (KeyError, TypeError, ValueError) as error:
        rowid = row.get("__rowid")
        raise ResidueGuardError(f"cannot read id for rowid={rowid!r}: {error}") from error


def _require_dependency_refs(run: Query, candidate_ids: set[int]) -> None:
    if not candidate_ids:
        return
    rows = _run_required(
        run,
        "SELECT expression_id, depends_on_id FROM dsl_dependencies",
        [],
        "dsl_dependencies foreign keys",
    )
    offenders = [
        (row["expression_id"], row["depends_on_id"])
        for row in rows
        if row["expression_id"] in candidate_ids or row["depends_on_id"] in candidate_ids
    ]
    if offenders:
        raise ResidueGuardError(
            f"{len(offenders)} dsl_dependencies row(s) still reference residue expressions "
            f"(e.g. {offenders[:3]}); resolve them manually, this tool never cascades"
        )


def _require_watchlist_refs(run: Query, candidate_ids: set[int]) -> None:
    if not candidate_ids:
        return
    rows = _run_required(
        run,
        "SELECT stock_code, source_result_id FROM watchlist WHERE source_result_id IS NOT NULL",
        [],
        "watchlist references",
    )
    offenders = [
        (row["stock_code"], row["source_result_id"])
        for row in rows
        if int(row["source_result_id"]) in candidate_ids
    ]
    if offenders:
        raise ResidueGuardError(
            f"{len(offenders)} watchlist row(s) still point at residue screening results "
            f"(e.g. {offenders[:3]}); resolve them manually, this tool never cascades"
        )


class _RuleReferenceLookup:
    """把脚本的 Query 口适配成 resolve_rule_indicator_locks() 需要的 sqlite.query。"""

    def __init__(self, run: Query) -> None:
        self._run = run

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        return self._run(sql, list(params or []))


def _parse_rule_json(rule_id: Any, raw: Any) -> dict[str, Any]:
    """screening_rules.rule_json 必须是 JSON 对象；坏形状一律 fail closed。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ResidueGuardError(
            f"screening_rules id={rule_id!r} has blank rule_json; cannot prove the "
            "residue expressions are unreferenced"
        )
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as error:
        raise ResidueGuardError(
            f"screening_rules id={rule_id!r} rule_json is not valid JSON; cannot prove "
            "the residue expressions are unreferenced"
        ) from error
    if not isinstance(parsed, dict):
        raise ResidueGuardError(
            f"screening_rules id={rule_id!r} rule_json is not a JSON object; cannot prove "
            "the residue expressions are unreferenced"
        )
    return parsed


def _referenced_published_names(
    run: Query,
    rule_id: Any,
    rule_json: dict[str, Any],
    *,
    lock_names: Any = frozenset(),
) -> set[str]:
    """rule_json 逻辑引用的**已发布** DSL 指标名（复用规则保存/运行的同一实现）。

    为什么必须看 rule_json 而不只是 locked_indicators：锁只冻结版本。
    resolve_rule_indicator_locks() 会在「带列覆盖运行」与再次保存/更新时按
    rule_json 重新解析 published 指标并注入运行时，所以空锁/部分锁的规则仍然
    依赖这些表达式 —— 删掉它，规则从此跑不起来、也存不回去。

    条件字段 extractor（`_collect_rule_fields`）、对象列归一
    （`normalize_columns`）与排序字段全部由它统一实现，这里不再写一份简化
    walker；它抛错（坏结构/解析失败）即视为「无法确定引用集」并拒绝。

    `lock_names` 是**已解析的 stored 锁名**，原样作为身份 hints 传给共享
    resolver：旧 `foo` 派生锁存在时，raw `foo_market_rank` 必须仍解析到
    `foo`；否则后来发布的同名 native 会让引用集“看起来”指向 native，从而
    放过正在被清理的 `foo` 版本。hints 只影响身份，不改 version/hash。
    """
    from app.web.api.screening import resolve_rule_indicator_locks

    try:
        locks = resolve_rule_indicator_locks(
            _RuleReferenceLookup(run), rule_json, {},
            lock_name_hints=lock_names,
        )
    except Exception as error:  # noqa: BLE001 - 解析失败必须 fail closed
        raise ResidueGuardError(
            f"screening_rules id={rule_id!r} rule_json cannot be resolved to indicator "
            f"references ({error}); cannot prove the residue expressions are unreferenced"
        ) from error
    return set(locks)


def _require_rule_lock_refs(run: Query, expression_rows: list[dict[str, Any]]) -> None:
    """screening_rules 对残留表达式的两类逻辑引用都必须在 DML 前拦下。

    1. **rule_json 指标名引用**：空锁/部分锁不豁免引用 —— 见
       _referenced_published_names()。引用集按 name 命中即拒绝，不依赖被删的
       是哪个版本。
    2. **(name, version) 精确锁**：locked_indicators 锁住被删版本时，引擎重跑会
       直接报 published DSL indicator is unavailable，同样视同死链。
    """
    candidate = {(str(row["name"]), int(row["version"])) for row in expression_rows}
    if not candidate:
        return
    candidate_names = {name for name, _version in candidate}
    rows = _run_required(
        run,
        "SELECT id, rule_json, locked_indicators FROM screening_rules",
        [],
        "screening rule references",
    )
    for row in rows:
        rule_id = row["id"]
        rule_json = _parse_rule_json(rule_id, row["rule_json"])
        # 先把 stored 锁解析成身份 hints；格式错误仍是“无法证明”并拒绝
        # （错误边界不变，只是提前到按名引用检查之前）。
        raw = row["locked_indicators"]
        locks: dict[str, Any] = {}
        if raw is not None and not (isinstance(raw, str) and not raw.strip()):
            try:
                parsed_locks = json.loads(raw)
            except (TypeError, ValueError) as error:
                raise ResidueGuardError(
                    f"screening_rules id={rule_id!r} has unparseable locked_indicators; "
                    "cannot prove the residue expressions are unreferenced"
                ) from error
            if not isinstance(parsed_locks, dict):
                raise ResidueGuardError(
                    f"screening_rules id={rule_id!r} locked_indicators is not an object"
                )
            locks = parsed_locks
        published = sorted(
            _referenced_published_names(
                run, rule_id, rule_json, lock_names=set(locks),
            ) & candidate_names
        )
        if published:
            raise ResidueGuardError(
                f"screening_rules id={rule_id!r} rule_json references published residue "
                f"indicator(s) {published}; locked_indicators={row['locked_indicators']!r} "
                "does not exempt that reference; deleting them would break the saved rule"
            )
        for name, lock in locks.items():
            if not any(locked_name == name for locked_name, _ in candidate):
                continue
            version = lock.get("version") if isinstance(lock, dict) else None
            if not isinstance(version, int):
                raise ResidueGuardError(
                    f"screening_rules id={rule_id!r} locks {name!r} "
                    f"with malformed payload {lock!r}"
                )
            if (name, version) in candidate:
                raise ResidueGuardError(
                    f"screening_rules id={rule_id!r} locks residue indicator "
                    f"{name} v{version}; deleting it would break the saved rule"
                )


def _require_no_references(run: Query, rows_by_table: dict[str, list[dict[str, Any]]]) -> None:
    """删除前/后都跑：把已知外键与逻辑引用都显式查一遍（不依赖级联或 rowcount）。"""
    expression_ids = {_row_id(row) for row in rows_by_table["dsl_expressions"]}
    result_ids = {_row_id(row) for row in rows_by_table["screening_results"]}
    if not expression_ids and not result_ids:
        return
    _require_dependency_refs(run, expression_ids)
    _require_watchlist_refs(run, result_ids)
    _require_rule_lock_refs(run, rows_by_table["dsl_expressions"])


def _collect_blockers(run: Query, rows_by_table: dict[str, list[dict[str, Any]]]) -> list[str]:
    """dry-run 把执行期会拒绝的原因全部列出来，而不是直接抛错。"""
    blockers: list[str] = []
    checks: list[Callable[[], None]] = [
        lambda: _require_window(rows_by_table),
        lambda: _require_no_references(run, rows_by_table),
    ]
    for check in checks:
        try:
            check()
        except ResidueGuardError as error:
            blockers.append(str(error))
    return blockers


def _write_backup(
    rows_by_table: dict[str, list[dict[str, Any]]],
    *,
    database_path: Path,
    backup_dir: Path | None = None,
) -> Path:
    """把每一行的 rowid + 全部列写成 JSON 并回读逐字比对；失败即拒绝。"""
    timestamp = datetime.now(UTC)
    target_dir = backup_dir or database_path.parent / "maintenance_backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"formal_test_residue_{timestamp:%Y%m%dT%H%M%S_%fZ}.json"
    tables_payload = {
        table: {"rows": rows, "rowids": [row["__rowid"] for row in rows]}
        for table, rows in rows_by_table.items()
    }
    payload = {
        "schema_version": 1,
        "source_database": str(database_path.resolve()),
        "created_at": timestamp.isoformat(),
        "cutoff": TEST_WINDOW_END.isoformat(),
        "predicate": "all rows have created_at before 2026-07-22T00:00:00+08:00",
        "tables": tables_payload,
    }
    with target.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
        handle.flush()
        os.fsync(handle.fileno())
    restored = json.loads(target.read_text(encoding="utf-8"))
    expected = json.loads(json.dumps(tables_payload, ensure_ascii=False, default=str))
    if restored.get("tables") != expected:
        raise ResidueGuardError(f"backup verification failed: {target}")
    return target


def _require_sequences_reset(run: Query, rowids: dict[str, list[int]]) -> None:
    for table, deleted_rowids in rowids.items():
        if not deleted_rowids:
            continue
        rows = _run_required(
            run,
            "SELECT seq FROM sqlite_sequence WHERE name = ?",
            [table],
            f"sqlite_sequence[{table}]",
        )
        if rows:
            seq = rows[0].get("seq")
            raise ResidueGuardError(
                f"sqlite_sequence[{table}] still holds {seq!r}; cleanup is incomplete"
            )


def clean_formal_test_residue(
    store: Any,
    *,
    execute: bool = False,
    confirmation: str | None = None,
    backup_dir: Path | None = None,
    lock_factory: Callable[[Path], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Preview by default; only explicit execute + confirmation may delete anything."""
    tables = _validated_tables()
    if not execute:
        run = _store_query(store)
        rows_by_table = _select_all(run, tables)
        blockers = _collect_blockers(run, rows_by_table)
        total = sum(len(rows) for rows in rows_by_table.values())
        return {
            "mode": "dry-run",
            "cutoff": TEST_WINDOW_END.isoformat(),
            "before": total,
            "after": total,
            "deleted": 0,
            "backup": None,
            "ready_to_execute": not blockers,
            "blockers": blockers,
            "tables": {
                table: {"count": len(rows), "rowids": [row["__rowid"] for row in rows]}
                for table, rows in rows_by_table.items()
            },
        }
    if confirmation != CONFIRM_DELETE_FORMAL_TEST_RESIDUE:
        raise ValueError(
            "explicit --execute and --confirm DELETE_FORMAL_TEST_RESIDUE are required"
        )
    if lock_factory is None:
        from app.core.storage.update_lock import exclusive_update

        lock_factory = exclusive_update

    with lock_factory(store.paths.duckdb_path), store.transaction() as connection:
        # 协作锁不够：普通 SQLite 写者不走它。BEGIN IMMEDIATE 把
        # 重新选择 -> 检查引用 -> 备份 -> 删除 -> 复核冻在同一个写窗口里。
        connection.execute("BEGIN IMMEDIATE")
        run = _connection_query(connection)
        rows_by_table = _select_all(run, tables)
        _require_window(rows_by_table)
        _require_no_references(run, rows_by_table)
        total = sum(len(rows) for rows in rows_by_table.values())
        rowids = {
            table: [row["__rowid"] for row in rows] for table, rows in rows_by_table.items()
        }
        backup = (
            _write_backup(rows_by_table, database_path=store.db_path, backup_dir=backup_dir)
            if total
            else None
        )
        # 按精确 rowid 逐条删除（不是 DELETE FROM table）：即便有并发窗口漏进来一行，
        # 也不会被整表清空误伤。rowcount 只用于逐条确认恰好删一条，不拿来计数。
        for row in rows_by_table["dsl_expressions"]:
            removed = connection.execute(
                "DELETE FROM dsl_expressions WHERE rowid = ?", [row["__rowid"]]
            ).rowcount
            if removed != 1:
                rowid = row["__rowid"]
                raise ResidueGuardError(
                    f"dsl_expressions rowid={rowid!r} deleted {removed!r} rows, expected exactly one"
                )
        for row in rows_by_table["screening_results"]:
            removed = connection.execute(
                "DELETE FROM screening_results WHERE rowid = ?", [row["__rowid"]]
            ).rowcount
            if removed != 1:
                rowid = row["__rowid"]
                raise ResidueGuardError(
                    f"screening_results rowid={rowid!r} deleted {removed!r} rows, expected exactly one"
                )
        for table in tables:
            if rowids[table]:
                connection.execute("DELETE FROM sqlite_sequence WHERE name = ?", [table])
        # 删除后按同一 cohort 复核：两表必须为空，且不能形成新的死链。
        after_rows = _select_all(run, tables)
        after = sum(len(rows) for rows in after_rows.values())
        if after:
            leftovers = {table: len(rows) for table, rows in after_rows.items() if rows}
            raise ResidueGuardError(f"cleanup verification failed, rows remain: {leftovers}")
        _require_no_references(run, rows_by_table)
        _require_sequences_reset(run, rowids)
    return {
        "mode": "execute",
        "cutoff": TEST_WINDOW_END.isoformat(),
        "before": total,
        "after": after,
        "deleted": total - after,
        "backup": str(backup) if backup else None,
        "tables": {
            table: {"deleted": len(rowids[table]), "rowids": rowids[table]} for table in tables
        },
    }


def _guard_formal() -> Any:
    """只做正式库路径授权；本次删除授权在 clean_formal_test_residue 的参数里。"""
    from app.core.storage.path_policy import require_formal_maintenance_paths

    return require_formal_maintenance_paths()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="allow deletion; default is dry-run")
    parser.add_argument(
        "--confirm", help=f"required execution phrase: {CONFIRM_DELETE_FORMAL_TEST_RESIDUE}"
    )
    parser.add_argument("--backup-dir", type=Path, help="override the affected-row backup location")
    args = parser.parse_args(argv)
    if args.execute and args.confirm != CONFIRM_DELETE_FORMAL_TEST_RESIDUE:
        parser.error("--execute requires --confirm DELETE_FORMAL_TEST_RESIDUE")
    if args.confirm is not None and not args.execute:
        parser.error("--confirm requires --execute")

    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from app.core.storage.path_policy import PathIsolationError
    from app.core.storage.sqlite_store import SQLiteStore

    try:
        paths = _guard_formal()
    except PathIsolationError as error:
        parser.error(str(error))
    result = clean_formal_test_residue(
        SQLiteStore(paths=paths),
        execute=args.execute,
        confirmation=args.confirm,
        backup_dir=args.backup_dir,
    )
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
