"""Repair SSE circulating shares via Tencent Finance qt.gtimg.cn API.

Tencent returns quote data with 总市值 and 流通市值 as the last two fields.
Combined with latest close price from the quote response:
  total_shares  ≈ total_market_cap / close_price
  circ_shares   ≈ circulating_market_cap / close_price

Tencent uses 亿 for market cap, price is in 元. So circ_shares =
  (circulating_mkt_cap_亿 * 100_000_000) / close_price_元

Write discipline (2026-12-15):
  - Default (no --yes) is a read-only dry-run preview: a real read-only query
    identifies candidates, mocked/real source quotes are parsed into a plan, and
    no schema init, backup, write transaction, writer lock, or database mutation
    occurs.
  - --yes is the only CLI write switch (literal store_true, default False).
    Writes also require the canonical _maintenance_safety.confirm_destructive
    gate, then run schema init, canonical stock_meta backup_tables, and one
    parameterized UPDATE transaction inside exclusive_update(paths.duckdb_path).
  - written is NOT len(planned): the lock-time pre-update rows for the same
    intended rowset are compared with the in-transaction post-update rows, so an
    externally changed/deleted candidate is never blindly reported as written.
    The report separates planned rows, actual changed rows/fields, missing rows
    at lock, source no-value candidates, and failed batches.
  - Any batch/source failure aborts the write (fail-closed); the report keeps
    mode/planned/written/reason truthful instead of claiming completion.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import requests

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

URL = "http://qt.gtimg.cn/q="
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"}
DELAY = 0.5  # seconds between batches
BATCH = 50

CANDIDATE_SQL = """SELECT stock_code FROM stock_meta
   WHERE is_listed IS TRUE AND exchange = 'SSE'
     AND (circ_shares IS NULL OR circ_shares = 0)
   ORDER BY stock_code"""
REMAINING_SQL = """SELECT COUNT(*) AS cnt FROM stock_meta
   WHERE is_listed IS TRUE AND exchange='SSE' AND (circ_shares IS NULL OR circ_shares=0)"""
#: Original parameterized UPDATE: (circ_shares, fallback total_shares, stock_code).
UPDATE_SQL = (
    "UPDATE stock_meta SET circ_shares = ?, "
    "total_shares = COALESCE(NULLIF(total_shares,0), ?) WHERE stock_code = ?"
)

#: Snapshot scope: only stock_meta is overwritten by the original UPDATE.
#: No lineage table is written by this flow; the canonical backup covers every
#: pre-existing row the UPDATE can change and runs after schema init.
BACKUP_TABLES = ["stock_meta"]
BACKUP_TAG = "repair-sse-circ"
#: Lock-time row representation for the intended planned rowset (before the
#: transaction) and after the original UPDATE (inside the same transaction).
SNAPSHOT_SQL = "SELECT stock_code, total_shares, circ_shares FROM stock_meta"


def parse_tencent_response(text: str):
    """Parse Tencent quote line into {code: circ_shares}.

    Index 3  = close price (元)
    Index 44 = total market cap (亿元)
    Index 45 = circulating market cap (亿元)
    """
    results = {}
    for line in text.split(";"):
        line = line.strip()
        if not line or "=" not in line:
            continue
        prefix = line.split("=")[0]
        code = prefix.replace("v_sh", "").replace('"', "")
        if not code.isdigit() or not code.startswith("6"):
            continue
        values = line.split("=")[1].strip().strip('"').split("~")
        if len(values) < 46:
            continue
        try:
            close_price = float(values[3])
            total_mkt = float(values[44])
            circ_mkt = float(values[45])
            if close_price > 0 and circ_mkt > 0:
                total_shares = int(total_mkt * 100_000_000 / close_price)
                circ_shares = int(circ_mkt * 100_000_000 / close_price)
                results[code] = (total_shares, circ_shares)
        except (ValueError, IndexError):
            pass
    return results


def _collect_plan(duck: DuckDBStore) -> dict[str, Any]:
    """Read candidates and build the parameterized update plan without writing."""
    targets = duck.read_query(CANDIDATE_SQL)
    codes = [r["stock_code"] for r in targets]
    print(f"候选: {len(codes)} stocks")
    updates: list[tuple[int, int, str]] = []
    batch_failures: list[dict[str, Any]] = []
    empty_batches = 0
    for i in range(0, len(codes), BATCH):
        batch = codes[i : i + BATCH]
        symbols = ",".join(f"sh{code}" for code in batch)
        try:
            r = requests.get(f"{URL}{symbols}", headers=HEADERS, timeout=15)
            if r.status_code != 200:
                batch_failures.append({"batch": i, "reason": f"HTTP {r.status_code}"})
                time.sleep(3)
                continue
            data = parse_tencent_response(r.text)
        except Exception as error:  # noqa: BLE001 - report the real failure; fail closed
            batch_failures.append({"batch": i, "reason": f"{type(error).__name__}: {error}"})
            time.sleep(3)
            continue
        if not data:
            empty_batches += 1
            time.sleep(DELAY)
            continue
        updates.extend([(circ, total, code) for code, (total, circ) in data.items()])
        if (i // BATCH + 1) % 10 == 0:
            print(f"进度: {min(i+BATCH, len(codes))}/{len(codes)}, 计划更新 {len(updates)}")
        time.sleep(DELAY)
    return {
        "candidates": len(codes),
        "updates": updates,
        "batch_failures": batch_failures,
        "empty_batches": empty_batches,
    }


def _emit(report: dict[str, Any]) -> None:
    print(json.dumps(report, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="修复上交所流通股本（默认 dry-run；--yes 才写正式库）",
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
    remaining_before = int(duck.read_query(REMAINING_SQL)[0]["cnt"])
    plan = _collect_plan(duck)
    report: dict[str, Any] = {
        "mode": "write" if args.yes else "dry-run",
        "yes": bool(args.yes),
        "candidates": plan["candidates"],
        "planned": len(plan["updates"]),
        "written": 0,
        "remaining_null_circ_before": remaining_before,
        "failed_batches": len(plan["batch_failures"]),
        "batch_failures": plan["batch_failures"],
        "empty_batches": plan["empty_batches"],
        "backup": {"executed": False},
        "actual": {},
        "committed": False,
        "schema_init_ran": False,
        "source": {
            "candidates": int(plan["candidates"]),
            "planned": len(plan["updates"]),
            "missing_or_unparsed": max(0, int(plan["candidates"]) - len(plan["updates"])),
            "failed_batches": len(plan["batch_failures"]),
            "empty_batches": int(plan["empty_batches"]),
        },
        "status": "planned",
        "reason": "",
    }

    if plan["candidates"] == 0:
        report["status"] = "no_candidates"
        report["reason"] = "no listed SSE stocks with missing circ_shares; nothing written"
        _emit(report)
        return 0

    if plan["batch_failures"]:
        report["status"] = "incomplete_fetch"
        report["reason"] = (
            f"{len(plan['batch_failures'])} batch(es) failed; write aborted; nothing written"
        )
        _emit(report)
        return 1

    if not args.yes:
        report["status"] = "dry_run_ready" if plan["updates"] else "dry_run_no_updates"
        report["reason"] = (
            "preview only; no schema init, writer lock, or database write; pass --yes to apply"
            if plan["updates"]
            else "no parsable quote rows for candidate batches; nothing to write"
        )
        _emit(report)
        return 0 if plan["updates"] else 1

    if not plan["updates"]:
        report["status"] = "no_updates"
        report["reason"] = "no parsable quote rows for candidate batches; nothing written"
        _emit(report)
        return 1

    if not confirm_destructive(args.yes):
        report["status"] = "aborted_unconfirmed"
        report["reason"] = "destructive write not confirmed by operator; nothing written"
        _emit(report)
        return 2

    planned = len(plan["updates"])
    planned_codes = [update[2] for update in plan["updates"]]
    backup_dir: Path | None = None
    schema_init_ran = False
    committed = False
    remaining_after = remaining_before
    actual_counts: dict[str, Any] = {
        "planned": planned,
        "intended_targets": len(planned_codes),
        "locked_candidates": 0,
        "locked_targets": 0,
        "missing_at_lock": len(planned_codes),
        "deleted_during_tx": 0,
        "unchanged_at_lock": 0,
        "changed_rows": 0,
        "changed_fields": 0,
        "changed_total_fields": 0,
        "changed_circ_fields": 0,
        "source_missing_or_unparsed": max(0, int(plan["candidates"]) - planned),
    }

    try:
        with exclusive_update(paths.duckdb_path):
            init_duckdb_schema(duck)
            schema_init_ran = True
            backup_dir = backup_tables(duck, ["stock_meta"], tag="repair-sse-circ")
            report["backup"] = {
                "executed": True,
                "tag": BACKUP_TAG,
                "directory": str(backup_dir),
                "tables": list(BACKUP_TABLES),
                "snapshot_scope": (
                    "stock_meta whole-table COPY taken inside exclusive_update after schema "
                    "init and before any target DML; every row the original UPDATE can "
                    "change is covered"
                ),
                "lineage_protection": {
                    "tables": [],
                    "mode": "none",
                    "existing_rows_modified": False,
                    "details": "this flow writes only stock_meta; no lineage table is inserted or updated",
                },
                "restore_hint": (
                    f"lock-time stock_meta rows are in {backup_dir}/stock_meta.parquet; "
                    "restore that snapshot to roll back this UPDATE"
                ),
            }
            report["schema_init"] = {
                "ran": True,
                "rolled_back": False,
                "note": (
                    "init_duckdb_schema can run its own migrations/flag normalization before "
                    "the backup; those effects are not rolled back by the target transaction "
                    "(KB D64)"
                ),
            }
            # Lock-time snapshot of the same intended rowset under the writer
            # lock; the post rows are read under the same lock after the
            # original transaction commits, so the before/after deltas are
            # measured from actual DB rows (never from the planned length).
            before_rows = duck.read_query(SNAPSHOT_SQL)
            before_map = {
                str(row["stock_code"]): (row["total_shares"], row["circ_shares"])
                for row in before_rows
            }
            locked_candidate_codes = {
                str(row["stock_code"]) for row in duck.read_query(CANDIDATE_SQL)
            }
            locked_candidates = sum(
                1 for code in planned_codes if code in locked_candidate_codes
            )
            with duck.transaction() as conn:
                conn.executemany(UPDATE_SQL, plan["updates"])
            committed = True
            after_rows = duck.read_query(SNAPSHOT_SQL)
            after_map = {
                str(row["stock_code"]): (row["total_shares"], row["circ_shares"])
                for row in after_rows
            }
            present_before_codes = [
                code for code in planned_codes if code in before_map
            ]
            present_after_codes = [
                code for code in present_before_codes if code in after_map
            ]
            changed_rows = 0
            changed_total = 0
            changed_circ = 0
            for code in present_after_codes:
                before_total, before_circ = before_map[code]
                after_total, after_circ = after_map[code]
                total_changed = before_total != after_total
                circ_changed = before_circ != after_circ
                if total_changed:
                    changed_total += 1
                if circ_changed:
                    changed_circ += 1
                if total_changed or circ_changed:
                    changed_rows += 1
            actual_counts.update({
                "locked_candidates": locked_candidates,
                "intended_targets": len(planned_codes),
                "locked_targets": len(present_before_codes),
                "missing_at_lock": max(0, len(planned_codes) - len(present_before_codes)),
                "deleted_during_tx": len(present_before_codes) - len(present_after_codes),
                "unchanged_at_lock": len(present_after_codes) - changed_rows,
                "changed_rows": changed_rows,
                "changed_fields": changed_total + changed_circ,
                "changed_total_fields": changed_total,
                "changed_circ_fields": changed_circ,
            })
            remaining_after = int(duck.read_query(REMAINING_SQL)[0]["cnt"])
    except (UpdateLockError, DuckDBWriteLockError) as error:
        report["status"] = "aborted_locked"
        report["written"] = 0
        report["committed"] = False
        report["schema_init_ran"] = schema_init_ran
        report["reason"] = (
            "another writer holds the database lock; nothing written"
            + (
                "; schema init effects that ran before the failure are not rolled back"
                if schema_init_ran
                else ""
            )
            + f": {error}"
        )
        _emit(report)
        return 3
    except Exception as error:  # noqa: BLE001 - never report a failed/rolled-back write as completed
        report["written"] = 0
        report["committed"] = committed
        report["rolled_back"] = not committed
        report["schema_init_ran"] = schema_init_ran
        report["status"] = "post_verification_error" if committed else "failed"
        report["reason"] = (
            (
                "target transaction committed, but post-write row measurement failed; "
                "actual written count unavailable, not reported as completed"
                if committed
                else "target transaction rolled back; no stock_meta UPDATE was committed"
            )
            + f"; schema_init_ran={schema_init_ran}; error={type(error).__name__}: {error}"
        )
        _emit(report)
        return 5

    changed_rows = int(actual_counts["changed_rows"])
    changed_fields = int(actual_counts["changed_fields"])
    missing_at_lock = int(actual_counts["missing_at_lock"])
    deleted_during_tx = int(actual_counts["deleted_during_tx"])
    unchanged_at_lock = int(actual_counts["unchanged_at_lock"])
    present_before = int(actual_counts["locked_targets"])
    source_gaps = int(actual_counts["source_missing_or_unparsed"])
    report["written"] = changed_rows
    report["changed_rows"] = changed_rows
    report["changed_fields"] = changed_fields
    report["locked_targets"] = present_before
    report["missing_at_lock"] = missing_at_lock
    report["deleted_during_tx"] = deleted_during_tx
    report["unchanged_at_lock"] = unchanged_at_lock
    report["actual"] = actual_counts
    report["committed"] = committed
    report["schema_init_ran"] = schema_init_ran
    report["remaining_null_circ"] = remaining_after
    report["source"] = {
        "candidates": int(plan["candidates"]),
        "planned": planned,
        "missing_or_unparsed": source_gaps,
        "failed_batches": len(plan["batch_failures"]),
        "empty_batches": int(plan["empty_batches"]),
    }

    if changed_rows == planned and source_gaps == 0:
        report["status"] = "completed"
        report["reason"] = (
            "original parameterized UPDATE committed in one transaction under "
            "exclusive_update after schema init and stock_meta backup; written = "
            f"lock-time before/after changed stock_meta rows ({changed_rows}/{planned} "
            f"planned, changed_fields={changed_fields})"
        )
        rc = 0
    elif missing_at_lock > 0 or deleted_during_tx > 0:
        if changed_rows == 0 and present_before == 0:
            report["status"] = "no_candidates_at_lock"
            report["reason"] = (
                f"preview planned {planned} row(s), but none of the intended stock_meta rows "
                "exist at lock time; the transaction changed 0 data rows (planned/actual "
                f"separated; missing_at_lock={missing_at_lock})"
            )
        elif changed_rows == 0:
            report["status"] = "stale_plan_no_change"
            report["reason"] = (
                f"preview planned {planned} row(s), but before/after comparison inside the lock "
                f"found 0 changed rows (missing_at_lock={missing_at_lock}, "
                f"deleted_during_tx={deleted_during_tx}, unchanged={unchanged_at_lock}); "
                "planned/actual separated, not reported as completion"
            )
        else:
            report["status"] = "partial_write"
            report["reason"] = (
                f"writer committed {changed_rows}/{planned} planned stock_meta row changes; "
                f"missing_at_lock={missing_at_lock}, deleted_during_tx={deleted_during_tx}, "
                f"source_missing_or_unparsed={source_gaps}; planned/actual separated, not "
                "reported as full completion"
            )
        rc = 1
    elif changed_rows == planned and source_gaps > 0:
        report["status"] = "partial_publication"
        report["reason"] = (
            f"writer committed all {changed_rows}/{planned} planned rows in one transaction "
            "under exclusive_update after schema init and backup, but "
            f"{source_gaps} candidate(s) had no parsable source value (source no-value, not a "
            "batch failure); planned/actual and source health separated"
        )
        rc = 1
    elif changed_rows == 0:
        if source_gaps > 0:
            report["status"] = "partial_publication"
            report["reason"] = (
                "writer committed 0 changed stock_meta rows; "
                f"{source_gaps} candidate(s) had no parsable source value and the plan matched "
                "existing values/rows; not reported as full completion"
            )
        else:
            report["status"] = "no_target_mutation"
            report["reason"] = (
                f"all {planned} planned stock_meta rows already equal the source-derived values "
                "at lock time; the transaction changed 0 data rows (idempotent no-op)"
            )
        rc = 1 if source_gaps > 0 else 0
    else:
        report["status"] = "partial_write"
        report["reason"] = (
            f"writer committed {changed_rows}/{planned} planned stock_meta row changes; "
            f"unchanged_at_lock={unchanged_at_lock}, source_missing_or_unparsed={source_gaps}; "
            "planned/actual separated, not reported as full completion"
        )
        rc = 1
    _emit(report)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
