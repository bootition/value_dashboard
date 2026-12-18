"""D1 (2026-12-18): import the backtest staging parquet set into formal DuckDB.

What this does
--------------
Copies the 11 staging parquet tables (``prices``, ``securities``, ``actions``,
``terminals``, ``financial``, ``industry``, ``shares``, ``benchmark``,
``benchmark_price``, ``benchmark_proxy``, ``annual_metric_supplement``) into the
isolated ``backtest`` schema of the formal DuckDB (same table names, same column
order, same column types as the parquet files), and writes
``backtest.dataset_manifest(key, value)`` rows with source sha256, row counts,
source-manifest audit info (actions official overlay + terminal settlements),
the old ``main`` schema fingerprint (before/after identical), and the import-time
verification evidence.

Safety contract
---------------
* Never touches ``main`` / SQLite / any old table: only ``CREATE SCHEMA/TABLE`` inside
  the ``backtest`` schema (``--replace`` drops only objects in ``backtest``).
* A pre-write backup is mandatory before any write: default destination
  ``<db dir>/backup_accept/<db stem>.PRE-BACKTEST-<UTCstamp>.duckdb``. An explicit
  ``--backup-path`` is reused only if its sha256 equals the current DB file.
* Holds the repo cross-session write lease (``exclusive_update``) for the whole
  backup + fingerprint + import + post-verify window.
* Idempotent: a second run against a verified ``backtest`` state is a no-op (no
  backup, no rewrite). A drifted/incomplete state fails and demands ``--replace``.
* ``--verify-only`` is strictly read-only: 11 table row counts + column types vs
  source parquet, manifest sha256 vs live parquet sha256, DB-content fingerprint
  (``SUM(hash(cols))`` + ``BIT_XOR(hash(cols))``), staging audit manifests, and
  the old ``main`` fingerprint vs the before-import snapshot.

Exit codes: 0 = PASS / imported / idempotent skip / dry-run OK; 1 = verification or
staging-contract failure; 2 = state conflict (needs ``--replace``) or precondition
failure (missing DB, lock held, insufficient disk). argparse usage errors are 2.

Usage
-----
    uv run --locked python scripts/import_backtest_db.py --dry-run
    uv run --locked python scripts/import_backtest_db.py
    uv run --locked python scripts/import_backtest_db.py --replace
    uv run --locked python scripts/import_backtest_db.py --verify-only
    uv run --locked python scripts/import_backtest_db.py --verify-only --report verify.json
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.path_policy import data_root, shared_data_roots  # noqa: E402
from app.core.storage.update_lock import (  # noqa: E402
    UpdateLockError,
    any_write_lock_active,
    exclusive_update,
)

SCHEMA = "backtest"
SCHEMA_VERSION = "backtest-schema-v1"
BUILDER = "scripts/import_backtest_db.py"
TABLES: tuple[str, ...] = (
    "prices",
    "securities",
    "actions",
    "terminals",
    "financial",
    "industry",
    "shares",
    "benchmark",
    "benchmark_price",
    "benchmark_proxy",
    "annual_metric_supplement",
)
MANIFEST_TABLE = "dataset_manifest"
EXPECTED_OBJECTS: tuple[str, ...] = (*TABLES, MANIFEST_TABLE)
REQUIRED_MANIFEST_KEYS: tuple[str, ...] = (
    "schema_version",
    "builder",
    "imported_at",
    "source_staging_dir",
    "source_staging_name",
    "source_table_sha256_json",
    "row_counts_json",
    "source_manifest_json",
    "old_tables_fingerprint_json",
    "table_schemas_json",
    "db_table_fingerprint_json",
    "import_verification_json",
)
JSON_MANIFEST_KEYS: tuple[str, ...] = (
    "source_table_sha256_json",
    "row_counts_json",
    "source_manifest_json",
    "old_tables_fingerprint_json",
    "table_schemas_json",
    "db_table_fingerprint_json",
    "import_verification_json",
)
MANIFEST_JSON_REQUIRED_KEYS: tuple[str, ...] = (
    "source_table_sha256_json",
    "row_counts_json",
    "source_manifest_json",
    "old_tables_fingerprint_json",
    "table_schemas_json",
    "db_table_fingerprint_json",
    "import_verification_json",
)
DEFAULT_STAGING_NAME = "backtest-staging-supplemented-baostock-actions-sina6-terminals"
STAGING_PARENT_REL = (".planning", "2026-12-17-backtest-completion")
STREAM_CHUNK = 16 * 1024 * 1024
HASH_CHUNK = 8 * 1024 * 1024
DEFAULT_BACKUP_DIRNAME = "backup_accept"


class ContractError(RuntimeError):
    """Staging parquet / manifest contract violation; no DB write is performed."""


class StateConflictError(RuntimeError):
    """Existing state / precondition requires --replace or operator action."""


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _q(name: str) -> str:
    """Quote a SQL identifier."""
    return '"' + str(name).replace('"', '""') + '"'


def _sql_str(value: str | Path) -> str:
    """Quote a SQL string literal (paths on Windows contain backslashes)."""
    return "'" + str(value).replace("'", "''") + "'"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_json(obj: Any) -> str:
    canonical = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parquet_source(path: Path) -> str:
    return f"read_parquet({_sql_str(path.as_posix())})"


def _human_bytes(size: int) -> str:
    return f"{size / 1024**3:.2f}GiB"


def _write_report(report_path: str | None, payload: dict[str, Any]) -> None:
    if not report_path:
        return
    target = Path(report_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[report] wrote {target}", flush=True)


# --------------------------------------------------------------------------- #
# paths (defaults)
# --------------------------------------------------------------------------- #
def default_db_path() -> Path:
    """Formal DB: shared main-checkout data dir (worktrees share it), else data_root()."""
    roots = sorted(shared_data_roots())
    for root in roots:
        candidate = root / "valuedashboard.duckdb"
        if candidate.is_file():
            return candidate
    if roots:
        return roots[0] / "valuedashboard.duckdb"
    return data_root() / "valuedashboard.duckdb"


def _looks_like_staging(path: Path) -> bool:
    return path.is_dir() and all((path / f"{name}.parquet").is_file() for name in TABLES)


def default_staging_dir() -> Path:
    """Latest complete backtest staging under the worktree / main checkout .planning."""
    roots = [PROJECT_ROOT]
    for data_dir in sorted(shared_data_roots()):
        main_root = data_dir.parent
        if main_root not in roots:
            roots.append(main_root)
    candidates: list[tuple[float, Path]] = []
    for root in roots:
        base = root.joinpath(*STAGING_PARENT_REL)
        preferred = base / DEFAULT_STAGING_NAME
        if _looks_like_staging(preferred):
            return preferred
        if base.is_dir():
            for cand in sorted(base.glob("backtest-staging*")):
                if not _looks_like_staging(cand):
                    continue
                latest_mtime = max(item.stat().st_mtime for item in cand.glob("*.parquet"))
                candidates.append((latest_mtime, cand))
    if not candidates:
        raise FileNotFoundError(
            "no complete backtest staging dir found under "
            f"{[str(root.joinpath(*STAGING_PARENT_REL)) for root in roots]}; pass --staging-dir"
        )
    return max(candidates, key=lambda item: item[0])[1]


# --------------------------------------------------------------------------- #
# staging inspection (source facts + audit manifests)
# --------------------------------------------------------------------------- #
def _parquet_facts(staging_dir: Path, con: duckdb.DuckDBPyConnection) -> dict[str, dict[str, Any]]:
    missing = [name for name in TABLES if not (staging_dir / f"{name}.parquet").is_file()]
    if missing:
        raise ContractError(f"staging dir {staging_dir} is missing parquet tables: {missing}")
    facts: dict[str, dict[str, Any]] = {}
    for name in TABLES:
        path = staging_dir / f"{name}.parquet"
        sha = _sha256_file(path)
        rows = int(con.execute(f"SELECT COUNT(*) FROM {_parquet_source(path)}").fetchone()[0])
        desc = con.execute(f"DESCRIBE SELECT * FROM {_parquet_source(path)}").fetchall()
        schema = [[str(row[0]), str(row[1])] for row in desc]
        facts[name] = {
            "path": str(path),
            "file_name": path.name,
            "sha256": sha,
            "rows": rows,
            "schema": schema,
            "size_bytes": path.stat().st_size,
        }
    return facts


def _build_source_manifest(
    staging_dir: Path, facts: dict[str, dict[str, Any]], con: duckdb.DuckDBPyConnection
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Recompute the staging audit exactly like ``from_backtest_staging`` and verify it.

    Returns ``(source_manifest, audit)``. The source manifest keeps the same field
    structure as ``app.core.backtest.staging.from_backtest_staging`` so the DB reader
    can rebuild ``StagingData.staging_sources`` from ``backtest.dataset_manifest``.
    """
    annual_file = staging_dir / "annual_metric_supplement.parquet"
    source_manifest: dict[str, Any] = {
        "staging_root": str(staging_dir),
        "layout": "backtest-staging",
        "annual_metric_supplement_file": {
            "path": annual_file.name,
            "sha256": facts["annual_metric_supplement"]["sha256"],
        },
    }
    audit: dict[str, Any] = {
        "annual_supplement_sha256": facts["annual_metric_supplement"]["sha256"],
    }

    overlay_manifest = staging_dir / "actions_official_overlay_manifest.json"
    if not overlay_manifest.is_file():
        raise ContractError(
            "staging is missing actions_official_overlay_manifest.json; "
            "source_manifest audit would be untraceable"
        )
    try:
        om = json.loads(overlay_manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError(f"cannot parse actions overlay manifest: {exc}") from exc
    if not isinstance(om, dict):
        raise ContractError("actions overlay manifest is not a JSON object")
    actual_actions_sha = facts["actions"]["sha256"]
    claimed_actions_sha = om.get("staging_actions_sha256")
    if not claimed_actions_sha or claimed_actions_sha != actual_actions_sha:
        raise ContractError(
            "actions overlay hash mismatch: manifest says "
            f"{claimed_actions_sha!r}, actual actions.parquet is {actual_actions_sha}"
        )
    missing_overlay_fields = [
        key for key in ("overrides", "same", "sources") if key not in om
    ]
    if missing_overlay_fields:
        raise ContractError(
            f"actions overlay manifest lacks audit fields: {missing_overlay_fields}"
        )
    manifest_sha = _sha256_file(overlay_manifest)
    source_manifest["actions_official_overlay"] = {
        "file": overlay_manifest.name,
        "manifest_sha256": manifest_sha,
        "actions_sha256": actual_actions_sha,
        "hash_verified": True,
        "source": om.get("source"),
        "rule": om.get("rule"),
        "overrides": om.get("overrides"),
        "same": om.get("same"),
        "override": om.get("override"),
        "official_sha256": om.get("official_sha256"),
        "fetched_codes": om.get("fetched_codes"),
        "official_rows": om.get("official_rows"),
        "holder_skips": om.get("holder_skips"),
        "sources": om.get("sources"),
        "cninfo": om.get("cninfo"),
        "sina": om.get("sina"),
        "holder_class_dividends": om.get("holder_class_dividends"),
        "placeholder_dedup": om.get("placeholder_dedup"),
    }
    audit["actions_overlay"] = {
        "file": overlay_manifest.name,
        "manifest_sha256": manifest_sha,
        "actions_sha256": actual_actions_sha,
        "staging_actions_sha256_claimed": claimed_actions_sha,
        "hash_verified": True,
        "overrides": om.get("overrides"),
        "same": om.get("same"),
        "sources_count": len(om.get("sources") or []),
    }

    terminal_manifest = staging_dir / "terminal_settlements_manifest.json"
    if not terminal_manifest.is_file():
        raise ContractError(
            "staging is missing terminal_settlements_manifest.json; "
            "source_manifest audit would be untraceable"
        )
    try:
        tm = json.loads(terminal_manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError(f"cannot parse terminal settlements manifest: {exc}") from exc
    if not isinstance(tm, dict) or not tm.get("present"):
        raise ContractError("terminal settlements manifest is not marked present=true")
    term_schema_names = [row[0] for row in facts["terminals"]["schema"]]
    if "settlement_status" not in term_schema_names:
        raise ContractError("terminals.parquet lacks settlement_status")
    status_expr = "COALESCE(CAST(settlement_status AS VARCHAR), 'None')"
    type_expr = "COALESCE(CAST(settlement_type AS VARCHAR), 'None')"
    term_sql = _parquet_source(staging_dir / "terminals.parquet")
    row = con.execute(
        f"""SELECT COUNT(*),
            COALESCE(SUM(CASE WHEN {status_expr} = 'settled' THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN {status_expr} = 'settled' AND {type_expr} = 'swap_merger'
                THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN {status_expr} = 'settled' AND {type_expr} = 'cash_offer'
                THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN {status_expr} <> 'settled' THEN 1 ELSE 0 END), 0)
            FROM {term_sql}"""
    ).fetchone()
    n_total = int(row[0])
    n_settled_actual = int(row[1])
    n_swap_actual = int(row[2])
    n_cash_actual = int(row[3])
    n_left_actual = int(row[4])
    settled_codes_actual = sorted(
        str(item[0])
        for item in con.execute(
            f"SELECT COALESCE(CAST(stock_code AS VARCHAR), 'None') FROM {term_sql} "
            f"WHERE {status_expr} = 'settled'"
        ).fetchall()
    )
    settled_codes_manifest = sorted(
        str(entry.get("stock_code")) for entry in (tm.get("settled") or [])
    )
    mismatches: list[str] = []
    if tm.get("terminals_sha256") != facts["terminals"]["sha256"]:
        mismatches.append(
            "terminals sha manifest="
            f"{tm.get('terminals_sha256')!r} actual={facts['terminals']['sha256']}"
        )
    if n_total != int(tm.get("n_total", -1)):
        mismatches.append(f"n_total manifest={tm.get('n_total')} actual={n_total}")
    if n_settled_actual != int(tm.get("n_settled_override", -1)):
        mismatches.append(
            f"n_settled manifest={tm.get('n_settled_override')} actual={n_settled_actual}"
        )
    if n_swap_actual != int(tm.get("n_swap", -1)):
        mismatches.append(f"n_swap manifest={tm.get('n_swap')} actual={n_swap_actual}")
    if n_cash_actual != int(tm.get("n_cash_offer", -1)):
        mismatches.append(f"n_cash_offer manifest={tm.get('n_cash_offer')} actual={n_cash_actual}")
    if n_left_actual != int(tm.get("n_left_missing", -1)):
        mismatches.append(
            f"n_left_missing manifest={tm.get('n_left_missing')} actual={n_left_actual}"
        )
    if settled_codes_manifest != settled_codes_actual:
        mismatches.append(
            f"settled codes manifest={settled_codes_manifest} actual={settled_codes_actual}"
        )
    if mismatches:
        raise ContractError(
            "terminal settlement manifest does not match actual terminals.parquet: "
            + "; ".join(mismatches)
        )
    term_manifest_sha = _sha256_file(terminal_manifest)
    source_manifest["terminal_settlements"] = {
        "file": terminal_manifest.name,
        "manifest_sha256": term_manifest_sha,
        "terminals_sha256": facts["terminals"]["sha256"],
        "hash_verified": True,
        "counts_verified": True,
        "policy": tm.get("policy"),
        "n_total": n_total,
        "n_settled_override": n_settled_actual,
        "n_swap": n_swap_actual,
        "n_cash_offer": n_cash_actual,
        "n_left_missing": n_left_actual,
        "settled": tm.get("settled"),
        "sources": tm.get("sources"),
    }
    audit["terminal_settlements"] = {
        "file": terminal_manifest.name,
        "manifest_sha256": term_manifest_sha,
        "terminals_sha256": facts["terminals"]["sha256"],
        "hash_verified": True,
        "counts_verified": True,
        "n_total": n_total,
        "n_settled_override": n_settled_actual,
        "n_swap": n_swap_actual,
        "n_cash_offer": n_cash_actual,
        "n_left_missing": n_left_actual,
    }
    return source_manifest, audit


def _inspect_staging(staging_dir: Path) -> dict[str, Any]:
    """Inspect all staging parquet + verify the overlay/settlement audit manifests."""
    con = duckdb.connect()
    try:
        facts = _parquet_facts(staging_dir, con)
        source_manifest, audit = _build_source_manifest(staging_dir, facts, con)
    finally:
        con.close()
    build_summary: Any = None
    build_summary_path = staging_dir / "build-summary.json"
    if build_summary_path.is_file():
        try:
            build_summary = json.loads(build_summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            build_summary = None
    return {
        "staging_dir": str(staging_dir),
        "staging_name": staging_dir.name,
        "tables": facts,
        "total_rows": sum(item["rows"] for item in facts.values()),
        "total_parquet_bytes": sum(item["size_bytes"] for item in facts.values()),
        "source_manifest": source_manifest,
        "audit": audit,
        "build_summary": build_summary,
    }


# --------------------------------------------------------------------------- #
# old main schema fingerprint
# --------------------------------------------------------------------------- #
def _collect_old_tables_fingerprint(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Fingerprint every object in ``main`` (base tables + views): rows, columns, SQL hash."""
    catalog = str(con.execute("SELECT current_database()").fetchone()[0])
    object_rows = con.execute(
        """SELECT table_name, table_type FROM information_schema.tables
           WHERE table_catalog = ? AND table_schema = 'main' ORDER BY table_name""",
        [catalog],
    ).fetchall()
    column_rows = con.execute(
        """SELECT table_name, column_name, data_type, ordinal_position,
                  is_nullable, column_default
           FROM information_schema.columns
           WHERE table_catalog = ? AND table_schema = 'main'
           ORDER BY table_name, ordinal_position""",
        [catalog],
    ).fetchall()
    columns_by_table: dict[str, list[dict[str, Any]]] = {}
    for table_name, column_name, data_type, position, nullable, default in column_rows:
        columns_by_table.setdefault(str(table_name), []).append(
            {
                "name": str(column_name),
                "data_type": str(data_type),
                "ordinal_position": int(position),
                "is_nullable": nullable,
                "column_default": default,
            }
        )
    sql_by_name: dict[str, str | None] = {}
    for name, sql in con.execute(
        """SELECT table_name, sql FROM duckdb_tables()
           WHERE database_name = ? AND schema_name = 'main' AND NOT internal""",
        [catalog],
    ).fetchall():
        sql_by_name[str(name)] = sql
    for name, sql in con.execute(
        """SELECT view_name, sql FROM duckdb_views()
           WHERE database_name = ? AND schema_name = 'main' AND NOT internal""",
        [catalog],
    ).fetchall():
        sql_by_name[str(name)] = sql
    objects: list[dict[str, Any]] = []
    for name, table_type in object_rows:
        name = str(name)
        row_count: int | None = None
        row_count_error: str | None = None
        try:
            row_count = int(
                con.execute(f"SELECT COUNT(*) FROM main.{_q(name)}").fetchone()[0]
            )
        except Exception as exc:  # noqa: BLE001 - record unreadable object instead of hiding it
            row_count_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        sql = sql_by_name.get(name)
        objects.append(
            {
                "name": name,
                "type": str(table_type),
                "row_count": row_count,
                "row_count_error": row_count_error,
                "columns": columns_by_table.get(name, []),
                "sql_sha256": hashlib.sha256(sql.encode("utf-8")).hexdigest()
                if isinstance(sql, str)
                else None,
            }
        )
    return {
        "schema": "main",
        "catalog": catalog,
        "captured_at": _now_iso(),
        "object_count": len(objects),
        "base_table_count": sum(1 for item in objects if item["type"] == "BASE TABLE"),
        "view_count": sum(1 for item in objects if item["type"] == "VIEW"),
        "objects": objects,
        "fingerprint_sha256": _sha256_json(objects),
    }


def _compare_object_fingerprints(
    stored: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    before = {item["name"]: item for item in stored.get("objects", [])}
    after = {item["name"]: item for item in current.get("objects", [])}
    missing = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    changed: list[dict[str, Any]] = []
    fields = ("type", "row_count", "row_count_error", "columns", "sql_sha256")
    for name in sorted(set(before) & set(after)):
        diff_fields = [key for key in fields if before[name].get(key) != after[name].get(key)]
        if diff_fields:
            changed.append({"name": name, "fields": diff_fields})
    equal = (
        not missing
        and not added
        and not changed
        and stored.get("fingerprint_sha256") == current.get("fingerprint_sha256")
    )
    return {
        "equal": equal,
        "object_count_before": len(before),
        "object_count_after": len(after),
        "missing": missing,
        "added": added,
        "changed": changed,
        "fingerprint_before": stored.get("fingerprint_sha256"),
        "fingerprint_after": current.get("fingerprint_sha256"),
    }


# --------------------------------------------------------------------------- #
# DB content fingerprint (row-content tamper detection)
# --------------------------------------------------------------------------- #
def _db_table_fingerprint(con: duckdb.DuckDBPyConnection, table: str) -> dict[str, Any]:
    desc = con.execute(f"DESCRIBE backtest.{_q(table)}").fetchall()
    col_names = [str(row[0]) for row in desc]
    if not col_names:
        raise ContractError(f"backtest.{table} has no columns")
    exprs = ", ".join(_q(column) for column in col_names)
    row = con.execute(
        f"""SELECT COUNT(*),
                   CAST(SUM(CAST(hash({exprs}) AS HUGEINT)) AS VARCHAR),
                   CAST(BIT_XOR(hash({exprs})) AS VARCHAR)
            FROM backtest.{_q(table)}"""
    ).fetchone()
    rows = int(row[0])
    hash_sum = str(row[1]) if row[1] is not None else "0"
    hash_xor = str(row[2]) if row[2] is not None else "0"
    payload = f"{table}|{rows}|{len(col_names)}|{hash_sum}|{hash_xor}"
    return {
        "rows": rows,
        "hash_sum": hash_sum,
        "hash_xor": hash_xor,
        "fingerprint_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    }


def _db_table_fingerprints(con: duckdb.DuckDBPyConnection) -> dict[str, dict[str, Any]]:
    return {table: _db_table_fingerprint(con, table) for table in TABLES}


# --------------------------------------------------------------------------- #
# existing state / manifest
# --------------------------------------------------------------------------- #
def _inspect_existing_state(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    catalog = str(con.execute("SELECT current_database()").fetchone()[0])
    schema_count = con.execute(
        """SELECT COUNT(*) FROM information_schema.schemata
           WHERE catalog_name = ? AND schema_name = 'backtest'""",
        [catalog],
    ).fetchone()[0]
    objects = [
        {"name": str(name), "type": str(table_type)}
        for name, table_type in con.execute(
            """SELECT table_name, table_type FROM information_schema.tables
               WHERE table_catalog = ? AND table_schema = 'backtest' ORDER BY table_name""",
            [catalog],
        ).fetchall()
    ]
    manifest: dict[str, str] | None = None
    manifest_error: str | None = None
    if any(item["name"] == MANIFEST_TABLE for item in objects):
        try:
            rows = con.execute(
                f"SELECT key, value FROM backtest.{_q(MANIFEST_TABLE)}"
            ).fetchall()
            keys = [str(row[0]) for row in rows]
            if len(set(keys)) != len(keys):
                manifest_error = "duplicate keys in backtest.dataset_manifest"
            manifest = {str(row[0]): row[1] for row in rows}
        except Exception as exc:  # noqa: BLE001
            manifest_error = f"{type(exc).__name__}: {str(exc)[:200]}"
    state = "absent" if not objects and not schema_count else "existing"
    return {
        "state": state,
        "schema_exists": bool(schema_count),
        "objects": objects,
        "manifest": manifest,
        "manifest_error": manifest_error,
    }


def _manifest_summary(manifest: dict[str, str] | None) -> dict[str, Any]:
    if not manifest:
        return {"present": False, "keys": []}
    return {
        "present": True,
        "keys": sorted(manifest),
        "schema_version": manifest.get("schema_version"),
        "builder": manifest.get("builder"),
        "imported_at": manifest.get("imported_at"),
        "source_staging_name": manifest.get("source_staging_name"),
    }


def _parse_manifest_jsons(
    manifest: dict[str, str], keys: tuple[str, ...]
) -> tuple[dict[str, Any], list[str]]:
    parsed: dict[str, Any] = {}
    errors: list[str] = []
    for key in keys:
        raw = manifest.get(key)
        if raw is None or raw == "":
            continue
        try:
            parsed[key] = json.loads(raw)
        except (TypeError, ValueError) as exc:
            errors.append(f"{key}: {exc}")
    return parsed, errors


# --------------------------------------------------------------------------- #
# verify (read-only core; used by --verify-only, idempotent check, post-import)
# --------------------------------------------------------------------------- #
def _verify_backtest(
    con: duckdb.DuckDBPyConnection,
    manifest: dict[str, str] | None,
    staging_dir: Path | None,
) -> dict[str, Any]:
    started = time.time()
    checks: list[dict[str, Any]] = []
    failures: list[str] = []

    def add(name: str, ok: bool, detail: str, **extra: Any) -> None:
        entry: dict[str, Any] = {"name": name, "ok": bool(ok), "detail": detail}
        if extra:
            entry["details"] = extra
        checks.append(entry)
        if not ok:
            failures.append(name)

    out: dict[str, Any] = {
        "status": "FAIL",
        "verified_at": _now_iso(),
        "staging_dir": str(staging_dir) if staging_dir is not None else None,
        "checks": checks,
        "failures": failures,
        "tables": {},
        "old_tables": {},
    }
    finish = lambda: out.update(  # noqa: E731
        status="PASS" if not failures else "FAIL",
        failures=failures,
        elapsed_seconds=round(time.time() - started, 2),
    )
    if not manifest:
        add("manifest_present", False, "backtest.dataset_manifest is missing or empty")
        early_catalog = str(con.execute("SELECT current_database()").fetchone()[0])
        early_present = {
            str(name)
            for (name,) in con.execute(
                """SELECT table_name FROM information_schema.tables
                   WHERE table_catalog = ? AND table_schema = 'backtest'""",
                [early_catalog],
            ).fetchall()
        }
        early_missing = sorted(set(EXPECTED_OBJECTS) - early_present)
        add(
            "backtest_tables_present",
            not early_missing,
            f"missing={early_missing}"
            if early_missing
            else f"all {len(EXPECTED_OBJECTS)} objects present",
        )
        finish()
        return out
    add("manifest_present", True, f"{len(manifest)} key/value rows")

    missing_keys = [
        key for key in REQUIRED_MANIFEST_KEYS if key not in manifest or manifest[key] in ("", None)
    ]
    add(
        "manifest_required_keys",
        not missing_keys,
        f"missing={missing_keys}" if missing_keys else f"all {len(REQUIRED_MANIFEST_KEYS)} keys present",
    )
    parsed, parse_errors = _parse_manifest_jsons(manifest, JSON_MANIFEST_KEYS)
    add(
        "manifest_json_parse",
        not parse_errors,
        f"errors={parse_errors}" if parse_errors else f"parsed {len(JSON_MANIFEST_KEYS)} JSON values",
    )
    schema_version = manifest.get("schema_version")
    add(
        "schema_version",
        schema_version == SCHEMA_VERSION,
        f"got={schema_version!r} expected={SCHEMA_VERSION!r}",
    )
    metadata_problems: list[str] = []
    imported_at = manifest.get("imported_at") or ""
    try:
        datetime.fromisoformat(imported_at.replace("Z", "+00:00"))
    except ValueError:
        metadata_problems.append(f"imported_at not ISO8601: {imported_at!r}")
    for key in ("builder", "source_staging_dir", "source_staging_name"):
        if not manifest.get(key):
            metadata_problems.append(f"{key} empty")
    add(
        "manifest_metadata",
        not metadata_problems,
        f"problems={metadata_problems}" if metadata_problems else "builder/imported_at/source staging set",
    )

    catalog = str(con.execute("SELECT current_database()").fetchone()[0])
    present = {
        str(name): str(table_type)
        for name, table_type in con.execute(
            """SELECT table_name, table_type FROM information_schema.tables
               WHERE table_catalog = ? AND table_schema = 'backtest' ORDER BY table_name""",
            [catalog],
        ).fetchall()
    }
    missing_objects = sorted(set(EXPECTED_OBJECTS) - set(present))
    extra_objects = sorted(set(present) - set(EXPECTED_OBJECTS))
    add(
        "backtest_tables_present",
        not missing_objects,
        f"missing={missing_objects}"
        if missing_objects
        else f"all {len(EXPECTED_OBJECTS)} objects present"
        + (f"; extra={extra_objects} (tolerated, not managed by this importer)" if extra_objects else ""),
        extra_objects=extra_objects,
    )

    # ---- live source parquet facts + fresh staging audit ----
    facts: dict[str, dict[str, Any]] | None = None
    fresh_source_manifest: dict[str, Any] | None = None
    if staging_dir is None or not Path(staging_dir).is_dir():
        add("source_staging_available", False, f"staging dir unavailable: {staging_dir}")
    else:
        try:
            facts = _parquet_facts(Path(staging_dir), con)
            add("source_staging_available", True, f"{staging_dir} (11 parquet readable)")
        except ContractError as exc:
            add("source_staging_available", False, str(exc))
    if facts is not None:
        try:
            fresh_source_manifest, _fresh_audit = _build_source_manifest(
                Path(staging_dir), facts, con
            )
            add(
                "staging_manifests_validate",
                True,
                "actions overlay sha and terminal settlement counts verified against parquet",
            )
        except ContractError as exc:
            add("staging_manifests_validate", False, str(exc))

    stored_shas = parsed.get("source_table_sha256_json")
    stored_counts = parsed.get("row_counts_json")
    stored_schemas = parsed.get("table_schemas_json")
    stored_fps = parsed.get("db_table_fingerprint_json")
    stored_shas = stored_shas if isinstance(stored_shas, dict) else {}
    stored_counts = stored_counts if isinstance(stored_counts, dict) else {}
    stored_schemas = stored_schemas if isinstance(stored_schemas, dict) else {}
    stored_fps = stored_fps if isinstance(stored_fps, dict) else {}

    rows_bad: list[str] = []
    sha_bad: list[str] = []
    schema_bad: list[str] = []
    fp_bad: list[str] = []
    tables_out: dict[str, Any] = {}
    for table in TABLES:
        entry: dict[str, Any] = {}
        manifest_rows = stored_counts.get(table)
        manifest_sha = stored_shas.get(table)
        stored_schema = stored_schemas.get(table)
        source = facts.get(table) if facts is not None else None
        source_rows = source["rows"] if source else None
        source_sha = source["sha256"] if source else None
        source_schema = source["schema"] if source else None
        db_rows: int | None = None
        db_schema: list[list[str]] | None = None
        if table in present:
            try:
                db_rows = int(
                    con.execute(f"SELECT COUNT(*) FROM backtest.{_q(table)}").fetchone()[0]
                )
                desc = con.execute(f"DESCRIBE backtest.{_q(table)}").fetchall()
                db_schema = [[str(row[0]), str(row[1])] for row in desc]
            except Exception as exc:  # noqa: BLE001
                entry["db_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        row_ok = (
            db_rows is not None
            and manifest_rows == db_rows
            and (source is None or source_rows == manifest_rows)
        )
        sha_ok = source_sha is not None and manifest_sha == source_sha
        schema_ok = (
            db_schema is not None
            and db_schema == stored_schema
            and (source_schema is None or db_schema == source_schema)
        )
        stored_fp = stored_fps.get(table) if isinstance(stored_fps, dict) else None
        actual_fp: dict[str, Any] | None = None
        fp_ok = False
        if table in present and isinstance(stored_fp, dict):
            try:
                actual_fp = _db_table_fingerprint(con, table)
                fp_ok = all(
                    actual_fp.get(key) == stored_fp.get(key)
                    for key in ("rows", "hash_sum", "hash_xor", "fingerprint_sha256")
                )
            except Exception as exc:  # noqa: BLE001
                entry["fingerprint_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        if not row_ok:
            rows_bad.append(table)
        if not sha_ok:
            sha_bad.append(table)
        if not schema_ok:
            schema_bad.append(table)
        if not fp_ok:
            fp_bad.append(table)
        entry.update(
            {
                "db_rows": db_rows,
                "manifest_rows": manifest_rows,
                "source_rows": source_rows,
                "row_count_ok": bool(row_ok),
                "manifest_sha256": manifest_sha,
                "source_sha256": source_sha,
                "sha256_ok": bool(sha_ok),
                "db_schema": db_schema,
                "schema_ok": bool(schema_ok),
                "db_fingerprint_actual": actual_fp,
                "db_fingerprint_ok": bool(fp_ok),
            }
        )
        tables_out[table] = entry

    add(
        "table_schemas_match",
        not schema_bad,
        f"mismatch={schema_bad}" if schema_bad else "11 DB tables match stored + live parquet column names/types/order",
        bad_tables=schema_bad,
    )
    add(
        "source_parquet_sha256",
        not sha_bad,
        f"mismatch={sha_bad}" if sha_bad else "manifest sha256 == live staging parquet sha256 for 11 tables",
        bad_tables=sha_bad,
    )
    add(
        "row_counts_match",
        not rows_bad,
        f"mismatch={rows_bad}"
        if rows_bad
        else "DB COUNT(*) == manifest row_counts == source parquet rows for 11 tables",
        bad_tables=rows_bad,
    )
    add(
        "db_content_fingerprint",
        not fp_bad,
        f"mismatch={fp_bad}"
        if fp_bad
        else "SUM(hash(cols))+BIT_XOR(hash(cols)) for 11 tables equal import-time fingerprint",
        bad_tables=fp_bad,
    )

    stored_source_manifest = parsed.get("source_manifest_json")
    if not isinstance(stored_source_manifest, dict) or fresh_source_manifest is None:
        add(
            "source_audit_consistent",
            False,
            "stored source_manifest_json missing/unparseable or fresh staging manifests unavailable",
        )
    else:
        audit_diffs = [
            key
            for key in (
                "annual_metric_supplement_file",
                "actions_official_overlay",
                "terminal_settlements",
            )
            if stored_source_manifest.get(key) != fresh_source_manifest.get(key)
        ]
        add(
            "source_audit_consistent",
            not audit_diffs,
            f"mismatch={audit_diffs}"
            if audit_diffs
            else "annual_metric_supplement_file + actions_official_overlay + terminal_settlements equal freshly verified staging manifests",
        )

    verification = parsed.get("import_verification_json")
    required_flags = (
        "hash_verified",
        "source_sha256_match",
        "row_count_match",
        "schema_match",
        "old_tables_unchanged",
        "actions_overlay_hash_verified",
        "terminal_settlements_counts_verified",
    )
    if not isinstance(verification, dict):
        add("import_verification_flags", False, "import_verification_json missing/malformed")
    else:
        bad_flags = [flag for flag in required_flags if verification.get(flag) is not True]
        add(
            "import_verification_flags",
            not bad_flags,
            f"not_true={bad_flags}"
            if bad_flags
            else "import-time verification recorded all required checks true",
        )
        per_table = verification.get("per_table")
        if isinstance(per_table, dict):
            unverified = sorted(
                table for table in TABLES if not (per_table.get(table) or {}).get("match")
            )
            add(
                "import_verification_per_table",
                not unverified,
                f"unverified={unverified}" if unverified else "import-time per-table rows+schema match recorded",
            )

    stored_old = parsed.get("old_tables_fingerprint_json")
    current_old = _collect_old_tables_fingerprint(con)
    if isinstance(stored_old, dict) and isinstance(stored_old.get("objects"), list):
        comparison = _compare_object_fingerprints(stored_old, current_old)
        add(
            "old_tables_unchanged",
            comparison["equal"],
            f"main objects {comparison['object_count_before']} -> {comparison['object_count_after']}; "
            f"missing={len(comparison['missing'])} added={len(comparison['added'])} "
            f"changed={len(comparison['changed'])}",
            comparison=comparison,
        )
        out["old_tables"] = {
            "compared": True,
            "comparison": comparison,
            "current_fingerprint_sha256": current_old["fingerprint_sha256"],
            "object_count": current_old["object_count"],
        }
    else:
        add("old_tables_unchanged", False, "stored old_tables_fingerprint_json missing/malformed")
        out["old_tables"] = {
            "compared": False,
            "current_fingerprint_sha256": current_old["fingerprint_sha256"],
            "object_count": current_old["object_count"],
        }

    out["tables"] = tables_out
    out["source_staging"] = {
        "staging_dir": str(staging_dir) if staging_dir is not None else None,
        "total_rows": facts and sum(item["rows"] for item in facts.values()),
        "total_parquet_bytes": facts and sum(item["size_bytes"] for item in facts.values()),
    }
    finish()
    return out


def _print_verify(result: dict[str, Any]) -> None:
    print(
        f"[verify] status={result['status']} db={result.get('db_path')} "
        f"staging={result.get('staging_dir')}",
        flush=True,
    )
    for check in result.get("checks", []):
        marker = "OK  " if check["ok"] else "FAIL"
        print(f"  [{marker}] {check['name']}: {check['detail']}", flush=True)
    if result["status"] == "PASS":
        tables = result.get("tables", {})
        total_rows = sum(entry.get("db_rows") or 0 for entry in tables.values())
        old = result.get("old_tables", {})
        print(
            f"VERIFY PASS: {len(tables)} backtest tables, {total_rows:,} rows; "
            f"old main objects={old.get('object_count')} unchanged; "
            f"{result.get('elapsed_seconds')}s",
            flush=True,
        )
    else:
        print("VERIFY FAIL: " + "; ".join(result.get("failures", [])), flush=True)


# --------------------------------------------------------------------------- #
# backup
# --------------------------------------------------------------------------- #
def _unique_default_backup_path(db_path: Path, backup_dir: Path | None) -> Path:
    base = backup_dir if backup_dir is not None else db_path.parent / DEFAULT_BACKUP_DIRNAME
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    candidate = base / f"{db_path.stem}.PRE-BACKTEST-{stamp}.duckdb"
    index = 1
    while candidate.exists():
        candidate = base / f"{db_path.stem}.PRE-BACKTEST-{stamp}-{index}.duckdb"
        index += 1
    return candidate


def _ensure_backup(
    db_path: Path,
    *,
    backup_dir: Path | None,
    backup_path: Path | None,
) -> dict[str, Any]:
    """Guarantee a verified pre-write backup exists before any DB write.

    Explicit ``backup_path``: if the file already exists it is REUSED only when its
    sha256 equals the current DB file (else refused, never overwritten). A missing
    explicit path is created. No explicit path: unique timestamped file under
    ``backup_dir`` (default ``<db dir>/backup_accept``).
    """
    started = time.time()
    db_size = db_path.stat().st_size
    explicit = backup_path is not None
    target = backup_path if explicit else _unique_default_backup_path(db_path, backup_dir)
    target = target.resolve()
    if explicit and target.exists():
        if target.stat().st_size != db_size:
            raise StateConflictError(
                f"existing backup {target} size {target.stat().st_size} != current DB size {db_size}; "
                "it is not a snapshot of this DB - refusing to overwrite it - pass a new --backup-path"
            )
        t_hash = time.perf_counter()
        sha_db = _sha256_file(db_path)
        sha_bak = _sha256_file(target)
        hash_seconds = time.perf_counter() - t_hash
        if sha_db != sha_bak:
            raise StateConflictError(
                f"existing backup {target} sha256 {sha_bak} != current DB sha256 {sha_db}; "
                "it is not a snapshot of this DB - pass a new --backup-path"
            )
        return {
            "backup_path": str(target),
            "backup_size_bytes": db_size,
            "reused_existing_backup": True,
            "sha256_before_write": sha_db,
            "sha256_backup": sha_bak,
            "hash_match": True,
            "hash_verified_against_current_db": True,
            "copy_seconds": 0.0,
            "hash_seconds": round(hash_seconds, 2),
            "elapsed_seconds": round(time.time() - started, 2),
        }
    target.parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(target.parent).free
    if free < db_size + 256 * 1024 * 1024:
        raise StateConflictError(
            f"insufficient free disk for backup: free={_human_bytes(free)} need>={_human_bytes(db_size)}"
        )
    tmp = target.with_name(target.name + ".part")
    h_orig = hashlib.sha256()
    copied = 0
    t_copy = time.perf_counter()
    try:
        with open(db_path, "rb") as fin, open(tmp, "wb") as fout:
            while True:
                chunk = fin.read(STREAM_CHUNK)
                if not chunk:
                    break
                h_orig.update(chunk)
                fout.write(chunk)
                copied += len(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        copy_seconds = time.perf_counter() - t_copy
        sha_orig = h_orig.hexdigest()
        t_hash = time.perf_counter()
        sha_bak = _sha256_file(tmp)
        hash_seconds = time.perf_counter() - t_hash
        tmp_size = tmp.stat().st_size
        if sha_bak != sha_orig or tmp_size != db_size or copied != db_size:
            tmp.unlink(missing_ok=True)
            raise ContractError(
                f"backup verification failed: orig sha={sha_orig} size={db_size} copied={copied}, "
                f"backup sha={sha_bak} size={tmp_size}"
            )
        os.replace(tmp, target)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise StateConflictError(f"backup copy failed: {type(exc).__name__}: {exc}") from exc
    return {
        "backup_path": str(target),
        "backup_size_bytes": db_size,
        "reused_existing_backup": False,
        "sha256_before_write": sha_orig,
        "sha256_backup": sha_bak,
        "hash_match": True,
        "copy_seconds": round(copy_seconds, 2),
        "hash_seconds": round(hash_seconds, 2),
        "elapsed_seconds": round(time.time() - started, 2),
    }


# --------------------------------------------------------------------------- #
# manifest build
# --------------------------------------------------------------------------- #
def _build_manifest(
    source: dict[str, Any],
    old_pre: dict[str, Any],
    db_fps: dict[str, dict[str, Any]],
    verification: dict[str, Any],
    *,
    imported_at: str,
) -> dict[str, str]:
    facts = source["tables"]
    return {
        "schema_version": SCHEMA_VERSION,
        "builder": BUILDER,
        "imported_at": imported_at,
        "source_staging_dir": source["staging_dir"],
        "source_staging_name": source["staging_name"],
        "source_table_sha256_json": _jdump({t: facts[t]["sha256"] for t in TABLES}),
        "row_counts_json": _jdump({t: facts[t]["rows"] for t in TABLES}),
        "source_manifest_json": _jdump(source["source_manifest"]),
        "source_build_summary_json": _jdump(source["build_summary"])
        if source.get("build_summary") is not None
        else "null",
        "old_tables_fingerprint_json": _jdump(old_pre),
        "table_schemas_json": _jdump({t: facts[t]["schema"] for t in TABLES}),
        "db_table_fingerprint_json": _jdump(db_fps),
        "import_verification_json": _jdump(verification),
    }


# --------------------------------------------------------------------------- #
# import write transaction
# --------------------------------------------------------------------------- #
def _write_backtest(
    db_path: Path,
    staging_dir: Path,
    source: dict[str, Any],
    action: str,
    old_pre: dict[str, Any],
) -> dict[str, Any]:
    """Single-writer transactional import. Returns timing + in-txn verification info."""
    started = time.time()
    con = duckdb.connect(str(db_path))
    ctas_seconds: dict[str, float] = {}
    dropped: list[dict[str, str]] = []
    old_post: dict[str, Any] | None = None
    db_fps: dict[str, dict[str, Any]] = {}
    per_table: dict[str, dict[str, Any]] = {}
    try:
        con.execute("SET preserve_insertion_order=false")
        con.execute("BEGIN TRANSACTION")
        if action == "replace":
            catalog = str(con.execute("SELECT current_database()").fetchone()[0])
            objects = con.execute(
                """SELECT table_name, table_type FROM information_schema.tables
                   WHERE table_catalog = ? AND table_schema = 'backtest' ORDER BY table_name""",
                [catalog],
            ).fetchall()
            for name, table_type in sorted(
                [(str(n), str(t)) for n, t in objects], key=lambda item: (item[1] != "VIEW", item[0])
            ):
                if table_type == "VIEW":
                    con.execute(f"DROP VIEW IF EXISTS backtest.{_q(name)}")
                else:
                    con.execute(f"DROP TABLE IF EXISTS backtest.{_q(name)}")
                dropped.append({"name": name, "type": table_type})
            print(f"[import] --replace dropped {len(dropped)} existing backtest objects: {dropped}", flush=True)
        con.execute("CREATE SCHEMA IF NOT EXISTS backtest")
        for table in TABLES:
            table_started = time.perf_counter()
            source_path = Path(source["tables"][table]["path"])
            con.execute(
                f"CREATE TABLE backtest.{_q(table)} AS SELECT * FROM {_parquet_source(source_path)}"
            )
            ctas_seconds[table] = round(time.perf_counter() - table_started, 3)
            print(
                f"[import] CREATE TABLE backtest.{table} AS SELECT * FROM parquet "
                f"(expected {source['tables'][table]['rows']:,} rows) in {ctas_seconds[table]}s",
                flush=True,
            )
        db_fps = _db_table_fingerprints(con)
        schema_match_all = True
        row_match_all = True
        for table in TABLES:
            desc = con.execute(f"DESCRIBE backtest.{_q(table)}").fetchall()
            db_schema = [[str(row[0]), str(row[1])] for row in desc]
            staged = source["tables"][table]
            schema_ok = db_schema == staged["schema"]
            row_ok = db_fps[table]["rows"] == staged["rows"]
            schema_match_all = schema_match_all and schema_ok
            row_match_all = row_match_all and row_ok
            per_table[table] = {
                "parquet_rows": staged["rows"],
                "db_rows": db_fps[table]["rows"],
                "match": bool(schema_ok and row_ok),
                "schema_match": bool(schema_ok),
                "row_count_match": bool(row_ok),
                "parquet_sha256": staged["sha256"],
            }
        old_post = _collect_old_tables_fingerprint(con)
        old_comparison = _compare_object_fingerprints(old_pre, old_post)
        if not (schema_match_all and row_match_all and old_comparison["equal"]):
            raise ContractError(
                "in-transaction verification failed before manifest insert: "
                f"schema_all={schema_match_all} rows_all={row_match_all} "
                f"old_tables_equal={old_comparison['equal']} changed={old_comparison['changed']}"
            )
        imported_at = _now_iso()
        verification = {
            "verified_at": _now_iso(),
            "hash_verified": True,
            "source_sha256_match": True,
            "row_count_match": True,
            "schema_match": True,
            "old_tables_unchanged": True,
            "actions_overlay_hash_verified": True,
            "terminal_settlements_counts_verified": True,
            "per_table": per_table,
            "old_tables_comparison": old_comparison,
            "db_content_fingerprint_sha256": _sha256_json(db_fps),
            "staging_audit": {
                "annual_supplement_sha256": source["audit"]["annual_supplement_sha256"],
                "actions_overlay_manifest_sha256": source["audit"]["actions_overlay"][
                    "manifest_sha256"
                ],
                "actions_sha256": source["audit"]["actions_overlay"]["actions_sha256"],
                "terminal_manifest_sha256": source["audit"]["terminal_settlements"][
                    "manifest_sha256"
                ],
                "terminals_sha256": source["audit"]["terminal_settlements"]["terminals_sha256"],
                "terminal_counts": {
                    key: source["audit"]["terminal_settlements"][key]
                    for key in (
                        "n_total",
                        "n_settled_override",
                        "n_swap",
                        "n_cash_offer",
                        "n_left_missing",
                    )
                },
            },
        }
        manifest = _build_manifest(source, old_pre, db_fps, verification, imported_at=imported_at)
        con.execute(
            f"CREATE TABLE backtest.{_q(MANIFEST_TABLE)} (key VARCHAR, value VARCHAR)"
        )
        con.executemany(
            f"INSERT INTO backtest.{_q(MANIFEST_TABLE)} (key, value) VALUES (?, ?)",
            list(manifest.items()),
        )
        con.execute("COMMIT")
    except Exception:
        with contextlib.suppress(Exception):
            con.execute("ROLLBACK")
        con.close()
        raise
    checkpoint_started = time.perf_counter()
    con.execute("CHECKPOINT")
    checkpoint_seconds = round(time.perf_counter() - checkpoint_started, 3)
    con.close()
    return {
        "imported_at": imported_at,
        "manifest": manifest,
        "db_table_fingerprints": db_fps,
        "dropped_objects": dropped,
        "old_tables_before_fingerprint_sha256": old_pre["fingerprint_sha256"],
        "old_tables_after_fingerprint_sha256": old_post["fingerprint_sha256"],
        "ctas_seconds": ctas_seconds,
        "checkpoint_seconds": checkpoint_seconds,
        "transaction_seconds": round(time.time() - started - checkpoint_seconds, 2),
    }


# --------------------------------------------------------------------------- #
# result builders
# --------------------------------------------------------------------------- #
def _source_summary(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "staging_dir": source["staging_dir"],
        "staging_name": source["staging_name"],
        "total_rows": source["total_rows"],
        "total_parquet_bytes": source["total_parquet_bytes"],
        "tables": {
            table: {
                "sha256": source["tables"][table]["sha256"],
                "rows": source["tables"][table]["rows"],
                "size_bytes": source["tables"][table]["size_bytes"],
                "columns": source["tables"][table]["schema"],
            }
            for table in TABLES
        },
        "audit": source["audit"],
        "source_manifest": source["source_manifest"],
        "build_summary": source["build_summary"],
    }


def _resolve_common(args: argparse.Namespace) -> tuple[Path, Path | None]:
    db_path = Path(args.db_path).expanduser().resolve() if args.db_path else default_db_path()
    staging_dir: Path | None = None
    if args.staging_dir:
        staging_dir = Path(args.staging_dir).expanduser().resolve()
    return db_path, staging_dir


def _staging_for_verify(
    args: argparse.Namespace, manifest: dict[str, str] | None
) -> Path | None:
    if args.staging_dir:
        return Path(args.staging_dir).expanduser().resolve()
    if manifest:
        declared = manifest.get("source_staging_dir")
        if declared and Path(declared).is_dir():
            return Path(declared)
    try:
        return default_staging_dir()
    except FileNotFoundError:
        return None


# --------------------------------------------------------------------------- #
# --verify-only
# --------------------------------------------------------------------------- #
def _run_verify_only(args: argparse.Namespace) -> int:
    started = time.time()
    db_path, _ = _resolve_common(args)
    result: dict[str, Any] = {
        "mode": "verify-only",
        "status": "FAIL",
        "db_path": str(db_path),
        "read_only": True,
    }
    if not db_path.is_file():
        result.update(status="FAIL", error=f"DB file not found: {db_path}", exit_code=2)
        print(f"[verify] ERROR DB file not found: {db_path}", flush=True)
        _write_report(args.report, result)
        return 2
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        existing = _inspect_existing_state(con)
        manifest = existing["manifest"]
        staging = _staging_for_verify(args, manifest)
        verification = _verify_backtest(con, manifest, staging)
    finally:
        con.close()
    verification.update(mode="verify-only", db_path=str(db_path), read_only=True)
    result.update(verification)
    result["manifest_summary"] = _manifest_summary(manifest)
    result["existing_state"] = {
        "schema_exists": existing["schema_exists"],
        "objects": existing["objects"],
        "manifest_error": existing["manifest_error"],
    }
    code = 0 if result["status"] == "PASS" else 1
    result["exit_code"] = code
    result["total_seconds"] = round(time.time() - started, 2)
    _print_verify(result)
    _write_report(args.report, result)
    return code


# --------------------------------------------------------------------------- #
# --dry-run
# --------------------------------------------------------------------------- #
def _run_dry_run(args: argparse.Namespace) -> int:
    started = time.time()
    db_path, staging_override = _resolve_common(args)
    result: dict[str, Any] = {
        "mode": "dry-run",
        "dry_run": True,
        "db_path": str(db_path),
        "wrote_db": False,
        "made_backup": False,
    }
    if not db_path.is_file():
        result.update(status="FAIL", error=f"DB file not found: {db_path}", exit_code=2)
        print(f"[dry-run] ERROR DB file not found: {db_path}", flush=True)
        _write_report(args.report, result)
        return 2
    try:
        staging = staging_override if staging_override is not None else default_staging_dir()
    except FileNotFoundError as exc:
        result.update(status="FAIL", error=str(exc), exit_code=2)
        print(f"[dry-run] ERROR {exc}", flush=True)
        _write_report(args.report, result)
        return 2
    source_started = time.perf_counter()
    try:
        source = _inspect_staging(staging)
    except ContractError as exc:
        result.update(status="FAIL", error=str(exc), staging_dir=str(staging), exit_code=1)
        print(f"[dry-run] STAGING CONTRACT FAIL: {exc}", flush=True)
        _write_report(args.report, result)
        return 1
    source_seconds = round(time.perf_counter() - source_started, 2)
    print(
        f"[dry-run] staging={staging} tables=11 rows={source['total_rows']:,} "
        f"parquet={_human_bytes(source['total_parquet_bytes'])}; audit manifests verified "
        f"({source_seconds}s)",
        flush=True,
    )
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        existing = _inspect_existing_state(con)
        verification: dict[str, Any] | None = None
        if existing["state"] == "existing" and existing["manifest"] and not args.replace:
            verification = _verify_backtest(con, existing["manifest"], staging)
    finally:
        con.close()
    if existing["state"] == "absent":
        action = "import"
    elif args.replace:
        action = "replace"
    elif existing["manifest"] and verification and verification["status"] == "PASS":
        action = "skip_idempotent"
    else:
        action = "conflict"
    would_write = action in ("import", "replace")
    result.update(
        staging_dir=str(staging),
        action=action,
        would_write=would_write,
        would_backup=would_write,
        existing_state={
            "state": existing["state"],
            "schema_exists": existing["schema_exists"],
            "objects": existing["objects"],
            "manifest": _manifest_summary(existing["manifest"]),
            "manifest_error": existing["manifest_error"],
        },
        source_summary=_source_summary(source),
        prior_verify_status=verification["status"] if verification else None,
        prior_verify_failures=verification["failures"] if verification else [],
        free_bytes_before_write=shutil.disk_usage(db_path.parent).free,
        db_size_bytes_before_write=db_path.stat().st_size,
        plan=(
            [f"action={action}"]
            + (
                ["backup pre-write DB snapshot (mandatory)", "fingerprint main", "CTAS 11 tables into backtest", "write manifest", "CHECKPOINT", "post verify (read-only)"]
                if would_write
                else (["idempotent: no backup, no rewrite"] if action == "skip_idempotent" else ["conflict: re-run with --replace"])
            )
        ),
    )
    if action == "conflict":
        result.update(status="CONFLICT", exit_code=2)
        print(
            "[dry-run] CONFLICT: existing backtest state does not verify against this staging; "
            "would need --replace. failures=" + "; ".join(result["prior_verify_failures"]),
            flush=True,
        )
    else:
        result.update(status="DRY_RUN_OK", exit_code=0)
        print(f"[dry-run] plan: action={action} would_backup={would_write} wrote_db=False", flush=True)
    result["source_inspection_seconds"] = source_seconds
    result["total_seconds"] = round(time.time() - started, 2)
    _write_report(args.report, result)
    return result["exit_code"]


# --------------------------------------------------------------------------- #
# import
# --------------------------------------------------------------------------- #
def _run_import(args: argparse.Namespace) -> int:
    started = time.time()
    started_at = _now_iso()
    db_path, staging_override = _resolve_common(args)
    result: dict[str, Any] = {
        "mode": "import",
        "status": "FAIL",
        "db_path": str(db_path),
        "started_at": started_at,
        "replace_requested": bool(args.replace),
        "timings": {},
        "wrote_db": False,
        "made_backup": False,
    }

    def _early(code: int, status: str, error: str, **extra: Any) -> int:
        result.update(status=status, error=error, exit_code=code, **extra)
        result["total_seconds"] = round(time.time() - started, 2)
        print(f"[import] {status}: {error}", flush=True)
        _write_report(args.report, result)
        return code

    if not db_path.is_file():
        return _early(2, "FAIL", f"DB file not found (this tool never creates a new DB): {db_path}")
    try:
        staging = staging_override if staging_override is not None else default_staging_dir()
    except FileNotFoundError as exc:
        return _early(2, "FAIL", str(exc))
    if not staging.is_dir():
        return _early(2, "FAIL", f"staging dir not found: {staging}")
    result["staging_dir"] = str(staging)

    # Validate staging fully BEFORE spending time on backup / DB writes.
    t_src = time.perf_counter()
    try:
        source = _inspect_staging(staging)
    except ContractError as exc:
        return _early(1, "STAGING_CONTRACT_FAIL", str(exc))
    result["source_inspection_seconds"] = round(time.perf_counter() - t_src, 2)
    result["source_summary"] = _source_summary(source)
    print(
        f"[import] staging={staging} tables=11 rows={source['total_rows']:,} "
        f"parquet={_human_bytes(source['total_parquet_bytes'])}; source manifests verified "
        f"({result['source_inspection_seconds']}s)",
        flush=True,
    )

    if any_write_lock_active(db_path):
        return _early(2, "LOCKED", "another write lock is already active on the formal DB")

    try:
        with exclusive_update(db_path):
            result["write_lease_held"] = True
            # Decide inside the lease so no concurrent writer can change the state.
            t_state = time.perf_counter()
            ro = duckdb.connect(str(db_path), read_only=True)
            try:
                existing = _inspect_existing_state(ro)
                prior_verify: dict[str, Any] | None = None
                if existing["state"] == "existing" and existing["manifest"] and not args.replace:
                    prior_verify = _verify_backtest(ro, existing["manifest"], staging)
            finally:
                ro.close()
            result["timings"]["existing_state_seconds"] = round(time.perf_counter() - t_state, 2)
            result["existing_state"] = {
                "state": existing["state"],
                "schema_exists": existing["schema_exists"],
                "objects": existing["objects"],
                "manifest": _manifest_summary(existing["manifest"]),
                "manifest_error": existing["manifest_error"],
            }
            if existing["state"] == "absent":
                action = "import"
            elif args.replace:
                action = "replace"
            elif existing["manifest"] and prior_verify and prior_verify["status"] == "PASS":
                action = "skip_idempotent"
            else:
                action = "conflict"
            result["action"] = action
            print(
                f"[import] existing backtest state={existing['state']} objects="
                f"{len(existing['objects'])} -> action={action}",
                flush=True,
            )

            if action == "skip_idempotent":
                result.update(
                    status="IDEMPOTENT_SKIP",
                    exit_code=0,
                    wrote_db=False,
                    made_backup=False,
                    prior_verify=prior_verify,
                )
                result["total_seconds"] = round(time.time() - started, 2)
                print(
                    "[import] IDEMPOTENT_SKIP: existing backtest state verifies against this staging "
                    f"(manifest imported_at={existing['manifest'].get('imported_at')}); "
                    "no backup, no rewrite",
                    flush=True,
                )
                _write_report(args.report, result)
                return 0
            if action == "conflict":
                failures = (
                    prior_verify["failures"]
                    if prior_verify
                    else [
                        "backtest objects exist without a usable dataset_manifest"
                        if existing["manifest"] is None
                        else (existing["manifest_error"] or "manifest incomplete/unparseable")
                    ]
                )
                result.update(
                    status="CONFLICT",
                    exit_code=2,
                    wrote_db=False,
                    made_backup=False,
                    prior_verify=prior_verify,
                    prior_verify_failures=failures,
                    hint="existing backtest state is incomplete/inconsistent; re-run with --replace to rebuild ONLY the backtest schema",
                )
                result["total_seconds"] = round(time.time() - started, 2)
                print(
                    "[import] CONFLICT: existing backtest state does not verify; "
                    "re-run with --replace. failures=" + "; ".join(failures),
                    flush=True,
                )
                _write_report(args.report, result)
                return 2

            # ---- mandatory backup BEFORE any DB write ----
            db_size_before = db_path.stat().st_size
            try:
                backup = _ensure_backup(
                    db_path,
                    backup_dir=Path(args.backup_dir).expanduser().resolve() if args.backup_dir else None,
                    backup_path=Path(args.backup_path).expanduser().resolve() if args.backup_path else None,
                )
            except (StateConflictError, ContractError, OSError) as exc:
                result.update(
                    status="BACKUP_FAILED",
                    exit_code=2,
                    wrote_db=False,
                    made_backup=False,
                    error=f"{type(exc).__name__}: {exc}",
                    action=action,
                )
                result["total_seconds"] = round(time.time() - started, 2)
                print(f"[import] BACKUP_FAILED (DB NOT written): {error_text(exc)}", flush=True)
                _write_report(args.report, result)
                return 2
            result["backup"] = backup
            result["made_backup"] = True
            print(
                f"[import] backup {'REUSED (sha256 verified)' if backup['reused_existing_backup'] else 'CREATED'} "
                f"-> {backup['backup_path']} size={_human_bytes(backup['backup_size_bytes'])} "
                f"sha256={backup['sha256_before_write']} elapsed={backup['elapsed_seconds']}s",
                flush=True,
            )

            # ---- pre-write old main fingerprint ----
            t_fp = time.perf_counter()
            ro = duckdb.connect(str(db_path), read_only=True)
            try:
                old_pre = _collect_old_tables_fingerprint(ro)
            finally:
                ro.close()
            result["timings"]["old_tables_fingerprint_before_seconds"] = round(
                time.perf_counter() - t_fp, 2
            )
            print(
                f"[import] main before: {old_pre['object_count']} objects "
                f"({old_pre['base_table_count']} tables + {old_pre['view_count']} views) "
                f"fingerprint={old_pre['fingerprint_sha256']}",
                flush=True,
            )

            # ---- transactional CTAS + manifest ----
            t_write = time.perf_counter()
            try:
                write_info = _write_backtest(db_path, staging, source, action, old_pre)
            except Exception as exc:  # noqa: BLE001 - report any write failure, backup stays intact
                result.update(
                    status="IMPORT_FAILED_ROLLED_BACK",
                    exit_code=1,
                    wrote_db=False,
                    action=action,
                    error=f"{type(exc).__name__}: {exc}",
                    backup=backup,
                )
                result["total_seconds"] = round(time.time() - started, 2)
                print(
                    f"[import] IMPORT_FAILED (transaction rolled back; backup intact at "
                    f"{backup['backup_path']}): {type(exc).__name__}: {exc}",
                    flush=True,
                )
                _write_report(args.report, result)
                return 1
            result["timings"]["write_transaction_seconds"] = round(
                time.perf_counter() - t_write, 2
            )
            result["timings"]["ctas_seconds"] = write_info["ctas_seconds"]
            result["timings"]["checkpoint_seconds"] = write_info["checkpoint_seconds"]
            result["action"] = action
            result["wrote_db"] = True
            result["imported_at"] = write_info["imported_at"]
            result["dropped_objects"] = write_info["dropped_objects"]
            result["old_tables_before_fingerprint_sha256"] = write_info[
                "old_tables_before_fingerprint_sha256"
            ]
            result["old_tables_after_fingerprint_sha256"] = write_info[
                "old_tables_after_fingerprint_sha256"
            ]
            result["db_table_fingerprints"] = write_info["db_table_fingerprints"]
            result["db_size_bytes_before"] = db_size_before
            result["db_size_bytes_after"] = db_path.stat().st_size
            result["db_growth_bytes"] = result["db_size_bytes_after"] - db_size_before

        # lease released here (DB closed, checkpoint done)
        result["write_lease_held"] = False

        # ---- post-import read-only verification ----
        t_ver = time.perf_counter()
        ro = duckdb.connect(str(db_path), read_only=True)
        try:
            after_state = _inspect_existing_state(ro)
            post_verify = _verify_backtest(ro, after_state["manifest"], staging)
        finally:
            ro.close()
        result["timings"]["post_verify_seconds"] = round(time.perf_counter() - t_ver, 2)
        result["timings"]["total_seconds"] = round(time.time() - started, 2)
        result["post_verify"] = post_verify
        result["manifest_after"] = _manifest_summary(after_state["manifest"])
        result["total_seconds"] = round(time.time() - started, 2)
        if post_verify["status"] != "PASS":
            result.update(status="POST_VERIFY_FAIL", exit_code=1)
            print(
                "[import] POST_VERIFY_FAIL: " + "; ".join(post_verify["failures"]),
                flush=True,
            )
            _write_report(args.report, result)
            return 1
        result.update(status="IMPORTED", exit_code=0)
        print(
            f"[import] IMPORTED action={action} rows={sum(source['tables'][t]['rows'] for t in TABLES):,} "
            f"backup={backup['backup_path']} db_growth={_human_bytes(result['db_growth_bytes'])} "
            f"total={result['total_seconds']}s; post-verify PASS",
            flush=True,
        )
        print(
            "IMPORT PASS: 11 tables + dataset_manifest in backtest schema; old main objects unchanged; "
            f"backup sha256={backup['sha256_before_write']}",
            flush=True,
        )
        _write_report(args.report, result)
        return 0
    except UpdateLockError as exc:
        return _early(2, "LOCKED", f"could not acquire exclusive_update write lease: {exc}")


def error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Import backtest staging parquet -> formal DuckDB isolated `backtest` schema "
            "(11 tables + dataset_manifest); idempotent, mandatory pre-write backup."
        )
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="DuckDB file (default: formal data/valuedashboard.duckdb shared across worktrees)",
    )
    parser.add_argument(
        "--staging-dir",
        default=None,
        help="backtest staging dir with 11 parquet + overlay/settlement manifests "
        f"(default: latest complete staging, preferring {DEFAULT_STAGING_NAME})",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="drop and rebuild ONLY objects inside the `backtest` schema (never main/SQLite); "
        "mandatory pre-write backup still applies",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="read-only verification of an existing import (tables/rows/schema/sha/DB fingerprint/"
        "staging audit/old main fingerprint)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="inspect staging + existing state and print the plan; no backup, no DB write",
    )
    parser.add_argument(
        "--backup-path",
        default=None,
        help="explicit pre-write backup path; reused only if its sha256 equals the current DB",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="backup directory when --backup-path is omitted (default: <db dir>/backup_accept)",
    )
    parser.add_argument("--report", default=None, help="write full JSON result to this path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verify_only and args.replace:
        parser.error("--verify-only cannot be combined with --replace")
    if args.verify_only and args.dry_run:
        parser.error("--verify-only and --dry-run are mutually exclusive")
    if args.verify_only:
        return _run_verify_only(args)
    if args.dry_run:
        return _run_dry_run(args)
    return _run_import(args)


if __name__ == "__main__":
    raise SystemExit(main())
