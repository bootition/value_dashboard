"""Revert approximated SSE circ_shares back to NULL. Keep paid_in_capital total_shares.

2026-08-14 红队 P2：破坏性脚本显式确认（--yes）+ 写前自动备份 stock_meta。

Write discipline (2026-12-15, task-180; task-184 lock-held counts):
  - Default (no --yes) is a read-only plan: only read queries run against the
    validated formal database. The report states target=stock_meta.circ_shares,
    source=the validated DuckDB path, the exact SSE UPDATE predicate, the
    matching preview candidates and the original per-exchange summary; no schema
    init, backup, writer lock, transaction or database write runs.
  - --yes is the only CLI write switch (literal store_true, default False).
    Writes also require the canonical scripts._maintenance_safety.
    confirm_destructive gate, then one exclusive_update(paths.duckdb_path).
  - Under the writer lock the canonical init_duckdb_schema runs first; the
    same-predicate COUNT(*) on the locked database then gates backup/UPDATE so a
    lock-time zero-candidate race does not run backup or UPDATE. Otherwise
    backup_tables(stock_meta) runs before one duck.transaction(), where the
    current write connection reads before_count/after_count with COUNT_SQL, runs
    the literal UPDATE_SQL only when before_count is non-zero, and reads the
    same-predicate after count. `written` is the committed before_count minus
    after_count (never the preview plan length or a driver-returned update count).
  - CANDIDATE_SQL and COUNT_SQL are generated from UPDATE_PREDICATE; the
    original literal UPDATE_SQL is validated against that same predicate at
    import so plan/update/count cannot drift into different WHERE clauses.
  - Exceptions are not swallowed: lock conflicts map to exit 3 /
    aborted_locked with phase flags; unexpected errors propagate after
    lock/transaction cleanup and never emit a fabricated completed report.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.duckdb_store import DuckDBStore, DuckDBWriteLockError  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    PathIsolationError,
    require_formal_maintenance_paths,
)
from app.core.storage.schema import init_duckdb_schema  # noqa: E402
from app.core.storage.update_lock import UpdateLockError, exclusive_update  # noqa: E402
from scripts._maintenance_safety import backup_tables, confirm_destructive  # noqa: E402

TARGET = "stock_meta.circ_shares"
UPDATE_PREDICATE = (
    "exchange = 'SSE' AND is_listed IS TRUE AND circ_shares IS NOT NULL "
    "AND circ_shares > 0"
)

# Original literal UPDATE (2026-08-14): only SSE listed positive approximate
# circ_shares are reset; paid_in_capital total_shares and all non-SSE rows stay.
UPDATE_SQL = """UPDATE stock_meta SET circ_shares = NULL
               WHERE exchange = 'SSE'
                 AND is_listed IS TRUE
                 AND circ_shares IS NOT NULL
                 AND circ_shares > 0"""

# One predicate source for preview candidates, lock-time gating and the
# write-transaction before/after COUNT(*); UPDATE_SQL stays the original literal
# and is validated against UPDATE_PREDICATE at import.
CANDIDATE_SQL = (
    "SELECT stock_code FROM stock_meta WHERE " + UPDATE_PREDICATE
    + " ORDER BY stock_code"
)
COUNT_SQL = "SELECT COUNT(*) AS n FROM stock_meta WHERE " + UPDATE_PREDICATE

# Original per-exchange summary output (exchange/listed/t/c fields).
SUMMARY_SQL = """SELECT exchange, COUNT(*) listed,
   COUNT(*) FILTER (WHERE total_shares > 0) t,
   COUNT(*) FILTER (WHERE circ_shares > 0) c
   FROM stock_meta WHERE is_listed IS TRUE GROUP BY exchange"""


def _norm_sql(sql: str) -> str:
    return " ".join(sql.split())


def _validate_shared_predicate() -> None:
    """Fail closed when the literal UPDATE drifts from the shared predicate."""
    expected_update = f"UPDATE stock_meta SET circ_shares = NULL WHERE {UPDATE_PREDICATE}"
    if _norm_sql(UPDATE_SQL) != _norm_sql(expected_update):
        raise ValueError("UPDATE_SQL predicate drifted from UPDATE_PREDICATE")
    expected_count = f"SELECT COUNT(*) AS n FROM stock_meta WHERE {UPDATE_PREDICATE}"
    if _norm_sql(COUNT_SQL) != _norm_sql(expected_count):
        raise ValueError("COUNT_SQL predicate drifted from UPDATE_PREDICATE")


_validate_shared_predicate()


def _summary_from_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return sorted(
        (
            {
                "exchange": row["exchange"],
                "listed": row["listed"],
                "t": row["t"],
                "c": row["c"],
            }
            for row in rows
        ),
        key=lambda row: str(row["exchange"]),
    )


def _summary_rows(duck: DuckDBStore) -> list[dict[str, object]]:
    return _summary_from_rows(duck.read_query(SUMMARY_SQL))


def _summary_rows_on_connection(conn) -> list[dict[str, object]]:
    """Read the per-exchange summary with the write transaction connection."""
    cursor = conn.execute(SUMMARY_SQL)
    columns = [column[0] for column in cursor.description]
    rows = [dict(zip(columns, values, strict=True)) for values in cursor.fetchall()]
    return _summary_from_rows(rows)


def _read_plan(duck: DuckDBStore) -> dict[str, object]:
    candidates = [row["stock_code"] for row in duck.read_query(CANDIDATE_SQL)]
    return {"candidates": candidates, "summary": _summary_rows(duck)}


def _print_summary(label: str, rows: list[dict[str, object]]) -> None:
    """Keep the original per-exchange summary readable on stdout."""
    for row in rows:
        print(
            f"[SUMMARY {label}] exchange={row['exchange']} "
            f"listed={row['listed']} t={row['t']} c={row['c']}"
        )


def _emit(report: dict[str, object]) -> None:
    print(json.dumps(report, ensure_ascii=False))


def _base_report(paths, plan: dict[str, object]) -> dict[str, object]:
    candidates = list(plan["candidates"])
    return {
        "had_write": False,
        "target": TARGET,
        "source": str(paths.duckdb_path),
        "predicate": UPDATE_PREDICATE,
        "candidates": len(candidates),
        "candidate_codes": candidates,
        "planned": len(candidates),
        "preview_planned": len(candidates),
        "locked_candidates": None,
        "lock_gate_candidates": None,
        "before_count": None,
        "after_count": None,
        "written": 0,
        "actual_written": 0,
        "count_basis": "same_predicate COUNT(*) before minus after inside one write transaction",
        "schema_init_started": False,
        "schema_init_ran": False,
        "backup_started": False,
        "backup_completed": False,
        "exposure_phase": "preview",
        "backup_tables": ["stock_meta"],
        "backup_tag": "revert-sse-circ",
        "exchange_summary_before": plan["summary"],
        "status": "planned",
        "reason": "",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="回滚上证近似 circ_shares 为 NULL（默认 dry-run；--yes 才写正式库）",
    )
    parser.add_argument(
        "--yes", action="store_true", default=False,
        help="确认写库（缺省 = dry-run，只读预览不写库）",
    )
    args = parser.parse_args(argv)

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        print(f"[ERROR] path validation failed: {error}", file=sys.stderr)
        return 2

    duck = DuckDBStore(paths=paths)
    plan = _read_plan(duck)
    report = _base_report(paths, plan)

    if not args.yes:
        report["mode"] = "dry-run"
        report["yes"] = False
        report["exposure_phase"] = "preview"
        report["status"] = "dry_run_ready" if plan["candidates"] else "dry_run_no_candidates"
        report["reason"] = (
            "preview only; no schema init, backup, writer lock, or database write; pass --yes to apply"
            if plan["candidates"]
            else "no SSE listed rows with positive circ_shares; nothing to write"
        )
        _print_summary("before", plan["summary"])
        _emit(report)
        return 0

    report["mode"] = "write"
    report["yes"] = True
    if not plan["candidates"]:
        report["exposure_phase"] = "preflight"
        report["status"] = "no_candidates"
        report["reason"] = "no SSE listed rows with positive circ_shares; nothing written"
        _print_summary("before", plan["summary"])
        _emit(report)
        return 0

    if not confirm_destructive(args.yes):
        report["exposure_phase"] = "confirm"
        report["status"] = "aborted_unconfirmed"
        report["reason"] = "destructive write not confirmed by operator; nothing written"
        _print_summary("before", plan["summary"])
        _emit(report)
        return 2

    noop_at_lock = False
    try:
        with exclusive_update(paths.duckdb_path):
            report["exposure_phase"] = "locked"
            report["schema_init_started"] = True
            init_duckdb_schema(duck)
            report["schema_init_ran"] = True
            lock_gate_candidates = int(duck.read_query(COUNT_SQL)[0]["n"])
            report["lock_gate_candidates"] = lock_gate_candidates
            lock_summary = _summary_rows(duck)
            report["exchange_summary_at_lock"] = lock_summary
            if lock_gate_candidates == 0:
                noop_at_lock = True
            else:
                report["backup_started"] = True
                backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")
                report["backup_completed"] = True
                with duck.transaction() as conn:
                    before_count = int(conn.execute(COUNT_SQL).fetchone()[0])
                    if before_count:
                        conn.execute(UPDATE_SQL)
                    after_count = int(conn.execute(COUNT_SQL).fetchone()[0])
                    summary_after = _summary_rows_on_connection(conn)
    except (UpdateLockError, DuckDBWriteLockError) as error:
        report["status"] = "aborted_locked"
        report["exposure_phase"] = "lock_conflict"
        report["had_write"] = False
        report["written"] = 0
        report["actual_written"] = 0
        if report.get("schema_init_started") or report.get("backup_started"):
            progress = []
            if report.get("schema_init_started"):
                progress.append(
                    "canonical schema init "
                    + (
                        "already ran (schema_init_ran=true; DDL may have changed schema)"
                        if report.get("schema_init_ran")
                        else "was attempted (schema_init_ran=false; DDL may have changed schema)"
                    )
                )
            if report.get("backup_started"):
                progress.append(
                    "stock_meta backup "
                    + ("completed" if report.get("backup_completed") else "did not complete")
                )
            report["reason"] = (
                "another writer holds the database lock; target stock_meta.circ_shares "
                "UPDATE did not run and no target data rows were written; "
                + "; ".join(progress)
                + f": {error}"
            )
        else:
            report["reason"] = (
                f"another writer holds the database lock; nothing written: {error}"
            )
        _print_summary("before", plan["summary"])
        _emit(report)
        return 3

    if noop_at_lock:
        report["locked_candidates"] = 0
        report["exchange_summary_after"] = lock_summary
        report["had_write"] = False
        report["written"] = 0
        report["actual_written"] = 0
        report["status"] = "no_candidates_at_lock"
        report["exposure_phase"] = "lock_gate"
        report["reason"] = (
            f"preview planned {len(plan['candidates'])} candidate(s), but after the writer "
            "lock the shared SSE predicate matched 0 current rows; canonical schema init "
            "already ran (schema_init_ran=true; DDL may have changed schema), no backup and "
            "no target UPDATE ran, and this invocation wrote no stock_meta data rows "
            "(exchange_summary_at_lock shows the concurrent state)"
        )
        _print_summary("after", lock_summary)
        _emit(report)
        return 0

    actual_written = before_count - after_count
    report["locked_candidates"] = before_count
    report["before_count"] = before_count
    report["after_count"] = after_count
    report["written"] = actual_written
    report["actual_written"] = actual_written
    report["had_write"] = actual_written > 0
    report["exchange_summary_after"] = summary_after
    if actual_written > 0:
        report["status"] = "completed"
        report["exposure_phase"] = "committed"
        report["reason"] = (
            "literal UPDATE committed in one transaction under exclusive_update after "
            "schema init and stock_meta backup; written = before COUNT(*) - after COUNT(*) "
            "with the shared SSE predicate (not the preview plan length)"
        )
    elif before_count == 0:
        report["status"] = "no_candidates_at_write"
        report["exposure_phase"] = "write_transaction"
        report["reason"] = (
            f"preview planned {len(plan['candidates'])} candidate(s) and the lock candidate "
            f"gate saw {lock_gate_candidates}, but the write transaction before COUNT(*) "
            "matched 0; canonical schema init ran and stock_meta backup completed, the target "
            "UPDATE was skipped and this invocation wrote no stock_meta data rows "
            "(before/after COUNT(*) both 0; external changes show in exchange_summary_after)"
        )
    else:
        report["status"] = "no_target_mutation"
        report["exposure_phase"] = "write_transaction"
        report["reason"] = (
            "literal UPDATE ran in one transaction under exclusive_update after schema init "
            "and stock_meta backup, but same-predicate before minus after COUNT(*) was 0; "
            "no stock_meta data rows changed"
        )
    _print_summary("after", summary_after)
    _emit(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
