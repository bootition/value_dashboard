"""Revert approximated SSE circ_shares back to NULL. Keep paid_in_capital total_shares.

2026-08-14 红队 P2：破坏性脚本显式确认（--yes）+ 写前自动备份 stock_meta。

Write discipline (2026-12-15, task-180; task-184 lock-held counts; task-190 scope truth):
  - Default (no --yes) is a read-only plan: only read queries run against the
    validated formal database. The report states target=stock_meta.circ_shares,
    source=the validated DuckDB path, the exact SSE UPDATE predicate, the
    matching preview candidates and the original per-exchange summary; no schema
    init, backup, writer lock, transaction or database write runs. No claim is
    made that the reader is side-effect-free; schema init runs only inside the
    explicit writer lock.
  - --yes is the only CLI write switch (literal store_true, default False).
    Writes also require the canonical scripts._maintenance_safety.
    confirm_destructive gate, then one exclusive_update(paths.duckdb_path).
  - Under the writer lock the canonical init_duckdb_schema runs first; the
    same-predicate COUNT(*) on the locked database then gates backup/UPDATE so a
    lock-time zero-candidate race does not run backup or UPDATE. Canonical init is
    NOT DDL-only: it executes canonical DDL/migration statements and DML -- it
    writes schema_migrations, normalizes stock_meta.is_listed from NULL to TRUE,
    and archive migrations may INSERT/UPDATE raw_response_archive_valid_hash and
    raw_response_archive_partitions. The report therefore records observed
    listing-flag counts before/after init (listed_flags_null_before_init,
    listed_flags_null_after_init, schema_init_listing_flags_normalized) plus
    exchange_summary_before_init / exchange_summary_at_lock. Target repair scope
    is only stock_meta.circ_shares; a zero target circ count is never presented
    as an absolute no-data-change or no-DDL statement. Otherwise
    backup_tables(stock_meta) runs before one duck.transaction(), where the
    current write connection reads before_count/after_count with COUNT_SQL, runs
    the literal UPDATE_SQL only when before_count is non-zero, and reads the
    same-predicate after count. After COUNT(*) MUST be 0: when after_count > 0
    (delta 0 or negative) TargetPostconditionError is raised inside the
    transaction so DuckDBStore.transaction rolls the whole transaction back
    instead of committing. The failure report shows target_update_ran /
    target_update_attempted, before/after counts, net_delta, committed=false and
    rolled_back=true, and exits nonzero. The old zero-net-mutation success
    branch is deleted. `written`/`actual_written` are committed target rows
    cleared: 0 on rollback/failure, and before_count - after_count only on the
    completed after==0 + successful-commit path (never the preview plan length or
    a driver-returned update count). completed is reported only when UPDATE
    executed, after_count == 0 and transaction_committed is true.
  - CANDIDATE_SQL and COUNT_SQL are generated from UPDATE_PREDICATE; the
    original literal UPDATE_SQL and the expected CANDIDATE_SQL literal are both
    validated against that same predicate at import so plan/update/count cannot
    drift into different WHERE clauses. Predicate drift fails at import before
    any store or database access.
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

NULL_LISTED_SQL = "SELECT COUNT(*) AS n FROM stock_meta WHERE is_listed IS NULL"

# Canonical init_duckdb_schema is not DDL-only; keep the data/registry DML
# scope in one place so every report branch discloses the same truth.
SCHEMA_INIT_EFFECTS = (
    "canonical init_duckdb_schema executes DDL/migration statements and DML: it "
    "writes schema_migrations, normalizes stock_meta.is_listed NULL->TRUE, and may "
    "INSERT/UPDATE raw_response_archive_valid_hash and "
    "raw_response_archive_partitions during archive migrations; target "
    "stock_meta.circ_shares is separate"
)


class TargetPostconditionError(RuntimeError):
    """Raised inside the transaction when same-predicate after COUNT(*) is not 0.

    The canonical transaction context rolls back on exception, so target rows
    are restored and nothing is committed. The failure report separates the
    attempted statement and observed before/after net delta from committed
    writes (written/actual_written stay 0 after rollback).
    """

    def __init__(self, before_count: int, after_count: int, *, attempted: bool) -> None:
        self.before_count = before_count
        self.after_count = after_count
        self.attempted = attempted
        super().__init__(
            "target postcondition failed: same-predicate after COUNT(*)="
            f"{after_count} is not 0 (before_count={before_count}, "
            f"net_delta={before_count - after_count}, target_update_ran="
            f"{str(attempted).lower()}); transaction will roll back"
        )


def _norm_sql(sql: str) -> str:
    return " ".join(sql.split())


def _validate_shared_predicate() -> None:
    """Fail closed when shared SQL literals drift from the shared predicate."""
    expected_update = f"UPDATE stock_meta SET circ_shares = NULL WHERE {UPDATE_PREDICATE}"
    if _norm_sql(UPDATE_SQL) != _norm_sql(expected_update):
        raise ValueError("UPDATE_SQL predicate drifted from UPDATE_PREDICATE")
    expected_candidate = (
        f"SELECT stock_code FROM stock_meta WHERE {UPDATE_PREDICATE} ORDER BY stock_code"
    )
    if _norm_sql(CANDIDATE_SQL) != _norm_sql(expected_candidate):
        raise ValueError("CANDIDATE_SQL predicate drifted from UPDATE_PREDICATE")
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


def _null_listed_count(duck: DuckDBStore) -> int:
    """Observed stock_meta.is_listed NULL rows using a real SQL COUNT(*)."""
    return int(duck.read_query(NULL_LISTED_SQL)[0]["n"])


def _schema_init_effect_note(report: dict[str, object]) -> str:
    """Describe schema-init scope from observed counts, never as DDL-only/data-free."""
    if not report.get("schema_init_ran"):
        return (
            "canonical schema init was attempted but did not report completion "
            "(schema_init_ran=false; DDL/migration statements and data/registry DML "
            "may have partially run: stock_meta.is_listed normalization, "
            "schema_migrations, raw_response_archive_valid_hash and "
            "raw_response_archive_partitions)"
        )
    return (
        "canonical schema init already ran (schema_init_ran=true; "
        + SCHEMA_INIT_EFFECTS
        + "; observed schema_init_listing_flags_normalized="
        f"{report.get('schema_init_listing_flags_normalized')} "
        "from real pre/post COUNT(*))"
    )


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
        "target_column": "circ_shares",
        "target_scope": (
            "stock_meta.circ_shares target repair only; canonical schema init is "
            "separate and may run DDL/migrations plus DML on schema_migrations, "
            "stock_meta.is_listed, raw_response_archive_valid_hash and "
            "raw_response_archive_partitions"
        ),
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
        "target_update_attempted": False,
        "target_update_ran": False,
        "net_delta": None,
        "committed": False,
        "transaction_committed": False,
        "rolled_back": False,
        "count_basis": "same_predicate COUNT(*) before minus after inside one write transaction",
        "schema_init_started": False,
        "schema_init_ran": False,
        "schema_init_effects": SCHEMA_INIT_EFFECTS,
        "exchange_summary_before_init": None,
        "listed_flags_null_before_init": None,
        "listed_flags_null_after_init": None,
        "schema_init_listing_flags_normalized": None,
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
        report["reason"] = (
            "no SSE listed rows with positive circ_shares; nothing written "
            "(no writer lock, schema init, backup or target UPDATE ran)"
        )
        _print_summary("before", plan["summary"])
        _emit(report)
        return 0

    if not confirm_destructive(args.yes):
        report["exposure_phase"] = "confirm"
        report["status"] = "aborted_unconfirmed"
        report["reason"] = (
            "destructive write not confirmed by operator; nothing written "
            "(no writer lock, schema init, backup or target UPDATE ran)"
        )
        _print_summary("before", plan["summary"])
        _emit(report)
        return 2

    noop_at_lock = False
    update_executed = False
    transaction_committed = False
    try:
        with exclusive_update(paths.duckdb_path):
            report["exchange_summary_before_init"] = _summary_rows(duck)
            report["listed_flags_null_before_init"] = _null_listed_count(duck)
            report["exposure_phase"] = "locked"
            report["schema_init_started"] = True
            init_duckdb_schema(duck)
            report["schema_init_ran"] = True
            lock_summary = _summary_rows(duck)
            report["exchange_summary_at_lock"] = lock_summary
            report["listed_flags_null_after_init"] = _null_listed_count(duck)
            report["schema_init_listing_flags_normalized"] = (
                int(report["listed_flags_null_before_init"])
                - int(report["listed_flags_null_after_init"])
            )
            lock_gate_candidates = int(duck.read_query(COUNT_SQL)[0]["n"])
            report["lock_gate_candidates"] = lock_gate_candidates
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
                        update_executed = True
                    after_count = int(conn.execute(COUNT_SQL).fetchone()[0])
                    if after_count > 0:
                        raise TargetPostconditionError(
                            before_count,
                            after_count,
                            attempted=update_executed,
                        )
                    summary_after = _summary_rows_on_connection(conn)
                transaction_committed = True
    except (UpdateLockError, DuckDBWriteLockError) as error:
        report["status"] = "aborted_locked"
        report["exposure_phase"] = "lock_conflict"
        report["had_write"] = False
        report["written"] = 0
        report["actual_written"] = 0
        if report.get("schema_init_started") or report.get("backup_started"):
            progress = []
            if report.get("schema_init_started"):
                progress.append(_schema_init_effect_note(report))
            if report.get("backup_started"):
                progress.append(
                    "stock_meta backup "
                    + ("completed" if report.get("backup_completed") else "did not complete")
                )
            report["reason"] = (
                "another writer holds the database lock; target stock_meta.circ_shares "
                "UPDATE did not run and wrote 0 target circ_shares rows; "
                + "; ".join(progress)
                + f": {error}"
            )
        else:
            report["reason"] = (
                "another writer holds the database lock; no schema init, backup or target "
                f"UPDATE ran; nothing written: {error}"
            )
        _print_summary("before", plan["summary"])
        _emit(report)
        return 3
    except TargetPostconditionError as error:
        report["status"] = "postcondition_failed"
        report["exposure_phase"] = "rolled_back"
        report["target_update_attempted"] = error.attempted
        report["target_update_ran"] = error.attempted
        report["before_count"] = error.before_count
        report["after_count"] = error.after_count
        report["net_delta"] = error.before_count - error.after_count
        report["committed"] = False
        report["rolled_back"] = True
        report["had_write"] = False
        report["written"] = 0
        report["actual_written"] = 0
        executed_text = (
            "literal UPDATE statement was executed"
            if error.attempted
            else "literal UPDATE statement was not executed (before_count was 0)"
        )
        report["reason"] = (
            "target postcondition failed: "
            + executed_text
            + " under exclusive_update after schema init and stock_meta backup, "
            f"but same-predicate after COUNT(*)={error.after_count} is not 0 "
            f"(before_count={error.before_count}, after_count={error.after_count}, "
            f"net_delta={error.before_count - error.after_count}, "
            f"target_update_ran={str(error.attempted).lower()}, "
            f"target_update_attempted={str(error.attempted).lower()}); the write "
            "transaction was rolled back and no target stock_meta.circ_shares change "
            "was committed (committed target rows changed=0); "
            + _schema_init_effect_note(report)
        )
        _print_summary("before", plan["summary"])
        _emit(report)
        return 4

    report["target_update_ran"] = update_executed
    report["target_update_attempted"] = update_executed
    report["transaction_committed"] = transaction_committed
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
            "lock the shared SSE predicate matched 0 current rows; "
            + _schema_init_effect_note(report)
            + ", no backup ran and no target UPDATE ran "
            "(target stock_meta.circ_shares rows written=0; exchange_summary_before_init vs "
            "exchange_summary_at_lock show listing/summary effects; exchange_summary_at_lock "
            "shows the concurrent state)"
        )
        _print_summary("after", lock_summary)
        _emit(report)
        return 0

    actual_written = before_count - after_count
    report["locked_candidates"] = before_count
    report["before_count"] = before_count
    report["after_count"] = after_count
    report["net_delta"] = actual_written
    report["written"] = actual_written
    report["actual_written"] = actual_written
    report["had_write"] = actual_written > 0
    report["exchange_summary_after"] = summary_after
    if update_executed and after_count == 0 and transaction_committed:
        report["committed"] = True
        report["status"] = "completed"
        report["exposure_phase"] = "committed"
        report["reason"] = (
            "literal UPDATE committed in one transaction under exclusive_update after "
            "schema init and stock_meta backup; written = before COUNT(*) - after COUNT(*) "
            "with the shared SSE predicate (not the preview plan length); target "
            f"stock_meta.circ_shares rows written={actual_written}; committed=true; "
            "target_update_ran=true; "
            + _schema_init_effect_note(report)
        )
    elif not update_executed and before_count == 0 and after_count == 0 and transaction_committed:
        report["status"] = "no_candidates_at_write"
        report["exposure_phase"] = "write_transaction"
        report["reason"] = (
            f"preview planned {len(plan['candidates'])} candidate(s) and the lock candidate "
            f"gate saw {lock_gate_candidates}, but the write transaction before COUNT(*) "
            "matched 0; canonical schema init ran and stock_meta backup completed; "
            + _schema_init_effect_note(report)
            + "; the target UPDATE was skipped and wrote 0 target stock_meta.circ_shares "
            "rows (before/after COUNT(*) both 0; schema-init effects are separate from "
            "target circ_shares and external changes show in exchange_summary_after)"
        )
    else:
        raise RuntimeError(
            "write transaction accepted neither completed nor no_candidates_at_write: "
            f"before_count={before_count}, after_count={after_count}, "
            f"update_executed={update_executed}, "
            f"transaction_committed={transaction_committed}"
        )
    _print_summary("after", summary_after)
    _emit(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
