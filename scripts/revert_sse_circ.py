"""Revert approximated SSE circ_shares back to NULL. Keep paid_in_capital total_shares.

2026-08-14 红队 P2：破坏性脚本显式确认（--yes）+ 写前自动备份 stock_meta。

Write discipline (2026-12-15, task-180):
  - Default (no --yes) is a read-only plan: only read queries run against the
    validated formal database. The report states target=stock_meta.circ_shares,
    source=the validated DuckDB path, the exact SSE UPDATE predicate, the
    matching candidate rows and the original per-exchange summary; no schema
    init, backup, writer lock, transaction or database write runs.
  - --yes is the only CLI write switch (literal store_true, default False).
    Writes also require the canonical scripts._maintenance_safety.
    confirm_destructive gate, then run init_duckdb_schema, backup_tables
    (stock_meta, before UPDATE) and the original literal UPDATE inside one
    exclusive_update(paths.duckdb_path) and one transaction.
  - Exceptions are not swallowed: lock conflicts map to exit 3 /
    aborted_locked; unexpected errors propagate after lock/transaction cleanup.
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

# The plan reads exactly the rows UPDATE_SQL targets; counts come from the DB.
CANDIDATE_SQL = """SELECT stock_code FROM stock_meta
               WHERE exchange = 'SSE'
                 AND is_listed IS TRUE
                 AND circ_shares IS NOT NULL
                 AND circ_shares > 0
               ORDER BY stock_code"""

# Original per-exchange summary output (exchange/listed/t/c fields).
SUMMARY_SQL = """SELECT exchange, COUNT(*) listed,
   COUNT(*) FILTER (WHERE total_shares > 0) t,
   COUNT(*) FILTER (WHERE circ_shares > 0) c
   FROM stock_meta WHERE is_listed IS TRUE GROUP BY exchange"""


def _summary_rows(duck: DuckDBStore) -> list[dict[str, object]]:
    rows = duck.read_query(SUMMARY_SQL)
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
        "written": 0,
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
        report["status"] = "no_candidates"
        report["reason"] = "no SSE listed rows with positive circ_shares; nothing written"
        _print_summary("before", plan["summary"])
        _emit(report)
        return 0

    if not confirm_destructive(args.yes):
        report["status"] = "aborted_unconfirmed"
        report["reason"] = "destructive write not confirmed by operator; nothing written"
        _print_summary("before", plan["summary"])
        _emit(report)
        return 2

    try:
        with exclusive_update(paths.duckdb_path):
            init_duckdb_schema(duck)
            backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")
            with duck.transaction() as conn:
                conn.execute(UPDATE_SQL)
    except (UpdateLockError, DuckDBWriteLockError) as error:
        report["status"] = "aborted_locked"
        report["reason"] = f"another writer holds the database lock; nothing written: {error}"
        _print_summary("before", plan["summary"])
        _emit(report)
        return 3

    summary_after = _summary_rows(duck)
    report["written"] = len(plan["candidates"])
    report["had_write"] = True
    report["exchange_summary_after"] = summary_after
    report["status"] = "completed"
    report["reason"] = (
        "literal UPDATE committed in one transaction under exclusive_update after "
        "schema init and stock_meta backup"
    )
    _print_summary("after", summary_after)
    _emit(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
