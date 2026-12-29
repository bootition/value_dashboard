"""Official FY2024 non-financial CNINFO ledger -> candidate tables in formal DuckDB.

What this does
--------------
Imports the Phase 2a extraction ledger (default
``.planning/2026-12-29-full-completion/official-fin/ledger_2024_nonfin.parquet``,
29,994 rows = 4,999 stocks x 6 fields in the current batch) into TWO NEW tables in
the isolated ``backtest`` schema of the formal DuckDB:

* ``backtest.official_financial_candidate`` -- same ledger columns (60) with the
  types proposed by ``db_schema_suggestion.sql`` (parquet VARCHAR date/timestamp
  strings are CAST to DATE/TIMESTAMP), the nullable C4 extension columns from
  that proposal (``available_at`` .. ``supersedes_version_no``; all NULL now) and
  ``imported_at``. Primary key ``(stock_code, report_date, field_name, version_no)``.
  Every row has ``value_verified = time_verified = version_verified = certified =
  FALSE``. ``value`` stays SQL NULL with its non-empty ``missing_reason`` -- never
  zero-filled. The ledger is rejected (exit 2) if any certification flag is not
  FALSE, a NOT NULL column is NULL, the key is duplicated, or a NULL value has no
  reason.
* ``backtest.official_financial_candidate_manifest`` -- key/value metadata rows:
  ledger path/bytes/sha256/rows, extractor version+sha, max extraction time,
  coverage summary (stock/report counts, successful/failed reports, non-empty and
  NULL totals, per-field distribution, missing-reason distribution, method/layout
  counts), ledger parquet schema, candidate table schema, the declarations, the
  pre-write backup record, main fingerprints BEFORE and AFTER, fingerprints of
  every pre-existing non-owned backtest object BEFORE and AFTER, the candidate
  table fingerprint, the import verification summary, the ledger history and the
  summary-manifest input hash.

CANDIDATE ONLY -- NEVER OFFICIAL
--------------------------------
This importer NEVER creates, alters or drops ``backtest.official_financial``.
It is a pre-review staging table: all rows are uncertified, C3 (2025 comparative
/ correction reconciliation) was NOT done by Phase 2a, and no independent
reviewer signed off. The C4 loader MUST NOT read this candidate table; the later
C4/P loader reads only ``backtest.official_financial`` rows with
``certified = TRUE AND quarantine_reason IS NULL AND available_at <= cutoff``.
The manifest records these facts explicitly (``candidate_only=true``,
``c4_loader_reads_candidate=false``, ``certified_rows=0``,
``c3_version_restatement_done=false``, ``independent_review_certified=false``).

Safety contract
---------------
* Write mode validates the ledger (schema, contract, optional summary JSON) and
  takes the cross-session write lease ``exclusive_update`` for the whole backup +
  fingerprint + write + post-verify window. If another write lock is active, exit
  4 without write.
* A pre-write full-DB backup is mandatory before any DB write: default path
  ``<db dir>/backup_accept/<db stem>.PRE-OFFICIAL-CANDIDATE-<UTCstamp>.duckdb``
  copied and sha256-verified against the pre-write DB via the base importer's
  ``_ensure_backup`` (free space must be >= DB size + 256 MiB). An explicit
  ``--backup-path`` that already exists is reused only when its sha256 equals the
  current DB; otherwise it is refused (never overwritten). Auto-named backups are
  unique and freshly created. Backup / disk / lock failure -> exit 4, no write.
* Only the two owned tables are created/inserted (the ``backtest`` schema is
  created if absent). ``--replace`` drops ONLY those two owned tables and refuses
  if either is not a base table; all other backtest objects (the base importer's
  11 tables + dataset_manifest, the industry panel tables, any unrelated extra
  object, and a pre-existing official_financial if present) are fingerprinted
  before/after and must stay identical. Every ``main`` object is fingerprinted
  before/after and must stay identical. ``--replace`` on the official base
  importer is a different tool that drops EVERY backtest object; do not run it
  while this candidate must survive.
* The write is one transaction (drop own tables only for --replace, create own
  tables, insert candidate rows + manifest, in-transaction read-back verification
  comparing every row with the ledger, checking all certification flags are FALSE
  and main/legacy unchanged), then CHECKPOINT, then a read-only post-verify still
  under the lease. Any write failure rolls back (exit 1; backup stays intact).
* ``--verify-only`` is strictly read-only: manifest keys/content vs ledger,
  ledger sha/bytes vs manifest, row count, full row-by-row comparison of every
  candidate row with the parquet (including NULL values, all C4 extension NULLs,
  imported_at and every certification column FALSE), candidate table fingerprint,
  strict main + pre-existing backtest object fingerprints vs import-time baseline,
  ``official_financial`` never created, and manifest consistency. It FAILS after
  legitimate later changes to main / legacy backtest objects or after
  official_financial appears (external change); re-run this importer with
  ``--replace`` (mandatory backup) to refresh the baseline.

Version / idempotency policy
----------------------------
The candidate tables hold exactly ONE current ledger snapshot. The same ledger
sha256 (and a table+manifest state that passes full verification) is an
idempotent no-op: the second normal run verifies and skips WITHOUT backup or
rewrite (status ``IDEMPOTENT_SKIP``, exit 0). A DIFFERENT ledger sha256 while the
tables exist is a state conflict (exit 3) until ``--replace`` is passed;
``--replace`` rebuilds only the two owned tables and appends the new ledger
identity to ``ledger_history_json`` (previous shas/imported_at retained; previous
rows are not). An explicit ``--replace`` with the same ledger refreshes
``imported_at`` and the main/legacy fingerprint baseline (backup mandatory).

``--manifest <json>`` is optional: it accepts the Phase 2a summary JSON
(default: sibling ``summary_<ledger stem>.json`` / ``summary_2024_nonfin.json``
when present; otherwise the manifest is computed from the ledger itself). When a
summary file is used its core counters, per-field distribution, missing reasons,
selection methods, extractor version/sha and certification state are cross-checked
against the ledger; any mismatch is exit 2 and nothing is written.

Exit codes
----------
0 = OK (PASS / imported / idempotent skip / dry-run OK)
1 = verification failure (verify-only FAIL, post-verify FAIL, import rolled back)
2 = argument / ledger / summary invalid, DB file missing, ledger changed mid-run
3 = state conflict (needs ``--replace``) or replace refused (unexpected object type)
4 = write lock held or backup/disk failure (nothing written)

Usage
-----
    uv run --locked python scripts/import_official_financial.py --dry-run
    uv run --locked python scripts/import_official_financial.py --verify-only
    uv run --locked python scripts/import_official_financial.py
    uv run --locked python scripts/import_official_financial.py --replace
    uv run --locked python scripts/import_official_financial.py --ledger <parquet> \
        --db-path <duckdb> --manifest <summary.json> --backup-dir <dir> --report <json>

Only the Lead performs the formal-DB write (after independent review PASS); this
module itself contains no production side effects on import and is never invoked
against the formal DB by the regression tests.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.path_policy import shared_data_roots  # noqa: E402
from app.core.storage.update_lock import (  # noqa: E402
    UpdateLockError,
    any_write_lock_active,
    exclusive_update,
)
from scripts.import_backtest_db import (  # noqa: E402
    DEFAULT_BACKUP_DIRNAME,
    EXPECTED_OBJECTS,
    ContractError,
    StateConflictError,
    _collect_old_tables_fingerprint,
    _compare_object_fingerprints,
    _db_table_fingerprint,
    _ensure_backup,
    _human_bytes,
    _jdump,
    _now_iso,
    _parquet_source,
    _q,
    _sha256_file,
    _write_report,
    default_db_path,
)

CANDIDATE_SCHEMA_VERSION = "official_financial_candidate_v1"
CANDIDATE_BUILDER = "scripts/import_official_financial.py"
CANDIDATE_TABLE = "official_financial_candidate"
CANDIDATE_MANIFEST_TABLE = "official_financial_candidate_manifest"
OFFICIAL_TABLE = "official_financial"
OWNED_OBJECTS: tuple[str, ...] = (CANDIDATE_TABLE, CANDIDATE_MANIFEST_TABLE)
KNOWN_BACKTEST_OBJECTS: tuple[str, ...] = (
    *EXPECTED_OBJECTS,
    "industry_panel_history",
    "industry_panel_manifest",
    OFFICIAL_TABLE,
)
DEFAULT_BACKUP_PREFIX = "PRE-OFFICIAL-CANDIDATE"
DEFAULT_LEDGER_REL = (
    ".planning",
    "2026-12-29-full-completion",
    "official-fin",
    "ledger_2024_nonfin.parquet",
)

#: Ledger columns in the order proposed by ``db_schema_suggestion.sql`` (60).
LEDGER_COLUMNS: tuple[str, ...] = (
    "stock_code",
    "name",
    "report_year",
    "report_date",
    "industry_l1",
    "industry_l2",
    "announcement_id",
    "announcement_date",
    "announcement_time_ms",
    "title",
    "org_id",
    "source",
    "source_url",
    "adjunct_url",
    "adjunct_size_kb",
    "pdf_bytes",
    "pdf_sha256",
    "txt_bytes",
    "txt_sha256",
    "page_count",
    "extractor_version",
    "extractor_sha256",
    "extracted_at",
    "field_name",
    "field_label",
    "value",
    "unit",
    "reported_value",
    "value_raw",
    "unit_multiplier",
    "unit_label",
    "page",
    "row_line",
    "quote_lines",
    "evidence_quote",
    "row_values_by_column",
    "row_values_in_reading_order",
    "selection_method",
    "column_index",
    "column_role",
    "value_scope",
    "statement_kind",
    "statement",
    "label_variant",
    "column_layout_k",
    "column_layout",
    "missing_reason",
    "quality_flags",
    "requires_manual_review",
    "auto_consistency_ok",
    "auto_consistency_issues",
    "report_status",
    "extract_errors",
    "version_no",
    "revision_kind",
    "value_verified",
    "time_verified",
    "version_verified",
    "certified",
    "review_status",
)

#: Actual parquet types of the Phase 2a ledger (dates/timestamps are VARCHAR there).
LEDGER_PARQUET_TYPES: dict[str, str] = {
    "stock_code": "VARCHAR",
    "name": "VARCHAR",
    "report_year": "INTEGER",
    "report_date": "VARCHAR",
    "industry_l1": "VARCHAR",
    "industry_l2": "VARCHAR",
    "announcement_id": "VARCHAR",
    "announcement_date": "VARCHAR",
    "announcement_time_ms": "BIGINT",
    "title": "VARCHAR",
    "org_id": "VARCHAR",
    "source": "VARCHAR",
    "source_url": "VARCHAR",
    "adjunct_url": "VARCHAR",
    "adjunct_size_kb": "BIGINT",
    "pdf_bytes": "BIGINT",
    "pdf_sha256": "VARCHAR",
    "txt_bytes": "BIGINT",
    "txt_sha256": "VARCHAR",
    "page_count": "INTEGER",
    "extractor_version": "VARCHAR",
    "extractor_sha256": "VARCHAR",
    "extracted_at": "VARCHAR",
    "field_name": "VARCHAR",
    "field_label": "VARCHAR",
    "value": "DOUBLE",
    "unit": "VARCHAR",
    "reported_value": "DOUBLE",
    "value_raw": "VARCHAR",
    "unit_multiplier": "DOUBLE",
    "unit_label": "VARCHAR",
    "page": "INTEGER",
    "row_line": "INTEGER",
    "quote_lines": "VARCHAR",
    "evidence_quote": "VARCHAR",
    "row_values_by_column": "VARCHAR",
    "row_values_in_reading_order": "VARCHAR",
    "selection_method": "VARCHAR",
    "column_index": "INTEGER",
    "column_role": "VARCHAR",
    "value_scope": "VARCHAR",
    "statement_kind": "VARCHAR",
    "statement": "VARCHAR",
    "label_variant": "VARCHAR",
    "column_layout_k": "INTEGER",
    "column_layout": "VARCHAR",
    "missing_reason": "VARCHAR",
    "quality_flags": "VARCHAR",
    "requires_manual_review": "BOOLEAN",
    "auto_consistency_ok": "BOOLEAN",
    "auto_consistency_issues": "VARCHAR",
    "report_status": "VARCHAR",
    "extract_errors": "VARCHAR",
    "version_no": "INTEGER",
    "revision_kind": "VARCHAR",
    "value_verified": "BOOLEAN",
    "time_verified": "BOOLEAN",
    "version_verified": "BOOLEAN",
    "certified": "BOOLEAN",
    "review_status": "VARCHAR",
}

#: Nullable C4 / DB extension columns from the schema proposal; all NULL now.
C4_EXTENSION_COLUMNS: tuple[str, ...] = (
    "available_at",
    "available_at_basis",
    "certified_at",
    "reviewer",
    "review_batch_id",
    "evidence_batch_id",
    "quarantine_reason",
    "supersedes_version_no",
)
C4_EXTENSION_TYPES: dict[str, str] = {
    "available_at": "TIMESTAMP",
    "available_at_basis": "VARCHAR",
    "certified_at": "TIMESTAMP",
    "reviewer": "VARCHAR",
    "review_batch_id": "VARCHAR",
    "evidence_batch_id": "VARCHAR",
    "quarantine_reason": "VARCHAR",
    "supersedes_version_no": "INTEGER",
}

#: The v4 extraction ledger adds one per-stock metadata flag, ``c3_watch_update_before``.
#: It is tolerated in the parquet schema but NOT copied into candidate table columns
#: (kept in the v4 summary/manifest provenance); any other unknown ledger column is
#: still rejected by ``_validate_parquet_schema``.
LEDGER_TOLERATED_EXTRA_COLUMNS: tuple[str, ...] = ("c3_watch_update_before",)

TABLE_COLUMNS: tuple[str, ...] = (*LEDGER_COLUMNS, *C4_EXTENSION_COLUMNS, "imported_at")

TABLE_COLUMN_TYPES: dict[str, str] = {
    **{
        name: (
            "DATE"
            if name in ("report_date", "announcement_date")
            else "TIMESTAMP"
            if name == "extracted_at"
            else LEDGER_PARQUET_TYPES[name]
        )
        for name in LEDGER_COLUMNS
    },
    **C4_EXTENSION_TYPES,
    "imported_at": "TIMESTAMP",
}

TABLE_NOT_NULL_COLUMNS: tuple[str, ...] = (
    "stock_code",
    "report_year",
    "report_date",
    "announcement_id",
    "source",
    "extractor_version",
    "extractor_sha256",
    "field_name",
    "unit",
    "version_no",
    "revision_kind",
    "value_verified",
    "time_verified",
    "version_verified",
    "certified",
    "imported_at",
)

#: Parquet NOT NULL requirement (table columns minus imported_at, plus cert flags).
LEDGER_NOT_NULL_COLUMNS: tuple[str, ...] = tuple(
    name for name in TABLE_NOT_NULL_COLUMNS if name != "imported_at"
)

CERTIFICATION_COLUMNS: tuple[str, ...] = (
    "value_verified",
    "time_verified",
    "version_verified",
    "certified",
)

KEY_COLUMNS: tuple[str, ...] = ("stock_code", "report_date", "field_name", "version_no")
TABLE_KEY_INDICES: tuple[int, ...] = tuple(TABLE_COLUMNS.index(name) for name in KEY_COLUMNS)

CANDIDATE_DDL = (
    f"CREATE TABLE backtest.{_q(CANDIDATE_TABLE)} ("
    + ", ".join(
        f"{_q(name)} {TABLE_COLUMN_TYPES[name]}"
        + (" NOT NULL" if name in TABLE_NOT_NULL_COLUMNS else "")
        for name in TABLE_COLUMNS
    )
    + ", PRIMARY KEY ("
    + ", ".join(_q(name) for name in KEY_COLUMNS)
    + "))"
)
MANIFEST_DDL = (
    f"CREATE TABLE backtest.{_q(CANDIDATE_MANIFEST_TABLE)} (key VARCHAR, value VARCHAR)"
)

MANIFEST_FIXED_KEYS: tuple[str, ...] = (
    "schema_version",
    "builder",
    "table_name",
    "candidate_only",
    "c4_loader_reads_candidate",
    "official_financial_created",
    "c3_version_restatement_done",
    "independent_review_certified",
    "certified_rows",
    "ledger_sha256",
    "ledger_bytes",
    "ledger_rows",
    "extractor_version",
    "extractor_sha256",
    "generated_at",
    "report_year",
)
MANIFEST_SECTION_KEYS: tuple[str, ...] = (
    "coverage_json",
    "ledger_parquet_schema_json",
    "declarations_json",
    "table_schema_json",
    "table_columns_json",
    "official_financial_state_json",
)
MANIFEST_PROVENANCE_KEYS: tuple[str, ...] = (
    "imported_at",
    "imported_at_db",
    "ledger_path",
    "ledger_history_json",
    "summary_input_json",
    "backup_json",
    "main_fingerprint_before_json",
    "main_fingerprint_after_json",
    "legacy_backtest_objects_before_json",
    "legacy_backtest_objects_after_json",
    "table_fingerprint_json",
    "import_verification_json",
)
MANIFEST_REQUIRED_KEYS: tuple[str, ...] = (
    *MANIFEST_FIXED_KEYS,
    *MANIFEST_SECTION_KEYS,
    *MANIFEST_PROVENANCE_KEYS,
)


# --------------------------------------------------------------------------- #
# defaults / small helpers
# --------------------------------------------------------------------------- #
def default_ledger_path() -> Path:
    """Default FY2024 ledger: this checkout, else the main checkout sharing data/."""
    rel = Path(*DEFAULT_LEDGER_REL)
    candidates = [PROJECT_ROOT / rel]
    for data_dir in sorted(shared_data_roots()):
        main_root = data_dir.parent
        candidate = main_root / rel
        if candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def default_summary_path(ledger_path: Path) -> Path | None:
    """Sibling summary JSON when present (``summary_<stem>.json`` / canonical name)."""
    folder = ledger_path.parent
    candidates: list[Path] = []
    name = ledger_path.name
    if name.startswith("ledger_") and name.endswith(".parquet"):
        stem = name[len("ledger_") : -len(".parquet")]
        candidates.append(folder / f"summary_{stem}.json")
    default_name = Path(*DEFAULT_LEDGER_REL).name
    if name == default_name:
        candidates.append(folder / "summary_2024_nonfin.json")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _resolve_db(args: argparse.Namespace) -> Path:
    return Path(args.db_path).expanduser().resolve() if args.db_path else default_db_path()


def _resolve_ledger(args: argparse.Namespace) -> Path:
    if args.ledger:
        return Path(args.ledger).expanduser().resolve()
    return default_ledger_path().resolve()


def _resolve_summary(args: argparse.Namespace, ledger_path: Path) -> tuple[Path | None, bool]:
    """Return (summary path or None, explicit?). An explicit missing path -> None."""
    if args.manifest:
        candidate = Path(args.manifest).expanduser().resolve()
        return (candidate if candidate.is_file() else None), True
    return default_summary_path(ledger_path), False


def _db_timestamp(value: str) -> datetime:
    """UTC ISO string -> naive UTC datetime for DuckDB TIMESTAMP (microseconds kept)."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _db_timestamp_text(value: str) -> str:
    return _db_timestamp(value).strftime("%Y-%m-%d %H:%M:%S.%f")


def _format_db_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")
    return str(value)


def _safe_json(raw: Any) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _json_safe_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _key_json(key: tuple[Any, ...]) -> list[Any]:
    return [_json_safe_value(value) for value in key]


def _row_key(row: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(row[index] for index in TABLE_KEY_INDICES)


def _unique_backup_path(db_path: Path, backup_dir: Path | None) -> Path:
    base = backup_dir if backup_dir is not None else db_path.parent / DEFAULT_BACKUP_DIRNAME
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    candidate = base / f"{db_path.stem}.{DEFAULT_BACKUP_PREFIX}-{stamp}.duckdb"
    index = 1
    while candidate.exists():
        candidate = base / f"{db_path.stem}.{DEFAULT_BACKUP_PREFIX}-{stamp}-{index}.duckdb"
        index += 1
    return candidate


# --------------------------------------------------------------------------- #
# ledger load / contract validation / facts
# --------------------------------------------------------------------------- #
def _read_parquet_schema(con: duckdb.DuckDBPyConnection, path: Path) -> list[tuple[str, str]]:
    rows = con.execute(f"DESCRIBE SELECT * FROM {_parquet_source(path)}").fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def _validate_parquet_schema(schema: list[tuple[str, str]]) -> None:
    actual: dict[str, str] = {}
    for name, type_name in schema:
        if name in actual:
            raise ContractError(f"ledger parquet has duplicate column: {name}")
        actual[name] = type_name
    missing = [name for name in LEDGER_COLUMNS if name not in actual]
    extra = [
        name
        for name in actual
        if name not in LEDGER_COLUMNS and name not in LEDGER_TOLERATED_EXTRA_COLUMNS
    ]
    type_mismatch = [
        [name, actual[name], LEDGER_PARQUET_TYPES[name]]
        for name in LEDGER_COLUMNS
        if name in actual and actual[name] != LEDGER_PARQUET_TYPES[name]
    ]
    if missing or extra or type_mismatch:
        raise ContractError(
            f"ledger parquet schema mismatch: missing={missing} extra={extra} "
            f"type_mismatch={type_mismatch} (ledger must have the 60 Phase 2a "
            "columns with the documented types; the optional v4 metadata column "
            f"{list(LEDGER_TOLERATED_EXTRA_COLUMNS)} is tolerated and ignored)"
        )


def _validate_ledger_contract(con: duckdb.DuckDBPyConnection, path: Path) -> None:
    """Refuse a ledger that cannot safely populate the candidate table."""
    src = _parquet_source(path)
    rows = int(con.execute(f"SELECT COUNT(*) FROM {src}").fetchone()[0])
    if rows == 0:
        raise ContractError("ledger is empty (0 rows); refusing to import an empty candidate")

    parts = [
        f"SUM(CASE WHEN {_q(name)} IS NULL THEN 1 ELSE 0 END)"
        for name in LEDGER_NOT_NULL_COLUMNS
    ]
    null_counts = con.execute(f"SELECT {', '.join(parts)} FROM {src}").fetchone()
    null_bad = {
        name: int(value or 0)
        for name, value in zip(LEDGER_NOT_NULL_COLUMNS, null_counts, strict=True)
        if value
    }
    if null_bad:
        raise ContractError(f"ledger NOT NULL columns contain NULLs: {null_bad}")

    date_bad = con.execute(
        f"""SELECT
              SUM(CASE WHEN report_date IS NOT NULL
                       AND TRY_CAST(report_date AS DATE) IS NULL THEN 1 ELSE 0 END),
              SUM(CASE WHEN announcement_date IS NOT NULL
                       AND TRY_CAST(announcement_date AS DATE) IS NULL THEN 1 ELSE 0 END),
              SUM(CASE WHEN extracted_at IS NOT NULL
                       AND TRY_CAST(extracted_at AS TIMESTAMP) IS NULL THEN 1 ELSE 0 END)
            FROM {src}"""
    ).fetchone()
    labels = ("report_date", "announcement_date", "extracted_at")
    date_bad_map = {label: int(v or 0) for label, v in zip(labels, date_bad, strict=True) if v}
    if date_bad_map:
        raise ContractError(f"ledger date/timestamp columns contain unparseable values: {date_bad_map}")

    cert_parts = [
        f"SUM(CASE WHEN {_q(name)} = FALSE THEN 0 ELSE 1 END)"
        for name in CERTIFICATION_COLUMNS
    ]
    cert_counts = con.execute(f"SELECT {', '.join(cert_parts)} FROM {src}").fetchone()
    cert_bad = {
        name: int(value or 0)
        for name, value in zip(CERTIFICATION_COLUMNS, cert_counts, strict=True)
        if value
    }
    if cert_bad:
        raise ContractError(
            "ledger certification columns (value_verified/time_verified/version_verified/"
            f"certified) must all be FALSE for a candidate import: {cert_bad}"
        )

    null_no_reason = int(
        con.execute(
            f"""SELECT COUNT(*) FROM {src}
                WHERE value IS NULL
                  AND (missing_reason IS NULL OR trim(missing_reason) = '')"""
        ).fetchone()[0]
    )
    if null_no_reason:
        raise ContractError(
            f"ledger has {null_no_reason} NULL value rows without a missing_reason "
            "(NULL must stay NULL + reason; never zero-filled or unexplained)"
        )

    duplicate_keys = int(
        con.execute(
            f"""SELECT COUNT(*) FROM (
                  SELECT stock_code, report_date, field_name, version_no, COUNT(*) AS c
                  FROM {src} GROUP BY 1, 2, 3, 4 HAVING c > 1)"""
        ).fetchone()[0]
    )
    if duplicate_keys:
        raise ContractError(
            f"ledger has {duplicate_keys} duplicate (stock_code, report_date, field_name, "
            "version_no) keys; candidate primary key would be violated"
        )


def _fetch_expected_rows(con: duckdb.DuckDBPyConnection, path: Path) -> list[tuple[Any, ...]]:
    parts: list[str] = []
    for name in LEDGER_COLUMNS:
        if name in ("report_date", "announcement_date"):
            parts.append(f"CAST({_q(name)} AS DATE) AS {_q(name)}")
        elif name == "extracted_at":
            parts.append(f"CAST({_q(name)} AS TIMESTAMP) AS {_q(name)}")
        else:
            parts.append(_q(name))
    order = ", ".join(_q(name) for name in KEY_COLUMNS)
    sql = f"SELECT {', '.join(parts)} FROM {_parquet_source(path)} ORDER BY {order}"
    return [tuple(row) for row in con.execute(sql).fetchall()]


def _compute_coverage(con: duckdb.DuckDBPyConnection, path: Path) -> dict[str, Any]:
    src = _parquet_source(path)

    def dict_rows(sql: str) -> dict[str, int]:
        return {str(row[0]): int(row[1]) for row in con.execute(sql).fetchall()}

    rows = int(con.execute(f"SELECT COUNT(*) FROM {src}").fetchone()[0])
    stocks = int(con.execute(f"SELECT COUNT(DISTINCT stock_code) FROM {src}").fetchone()[0])
    nonnull = int(con.execute(f"SELECT COUNT(value) FROM {src}").fetchone()[0])
    null_total = rows - nonnull

    report_status_reports = dict_rows(
        f"SELECT report_status, COUNT(DISTINCT stock_code) FROM {src} GROUP BY 1 ORDER BY 1"
    )
    report_status_rows = dict_rows(
        f"SELECT report_status, COUNT(*) FROM {src} GROUP BY 1 ORDER BY 1"
    )
    per_field: dict[str, dict[str, Any]] = {}
    for field_name, total, nonnull_field, label in con.execute(
        f"""SELECT field_name, COUNT(*), COUNT(value), MIN(field_label)
            FROM {src} GROUP BY 1 ORDER BY 1"""
    ).fetchall():
        per_field[str(field_name)] = {
            "label": None if label is None else str(label),
            "nonnull": int(nonnull_field),
            "null_total": int(total) - int(nonnull_field),
            "missing_reasons": {},
        }
    for field_name, reason, count in con.execute(
        f"""SELECT field_name, missing_reason, COUNT(*)
            FROM {src} WHERE value IS NULL GROUP BY 1, 2 ORDER BY 1, 2"""
    ).fetchall():
        key = str(field_name)
        if key in per_field:
            per_field[key]["missing_reasons"][str(reason)] = int(count)

    missing_reason_counts = dict_rows(
        f"""SELECT missing_reason, COUNT(*) FROM {src}
            WHERE value IS NULL GROUP BY 1 ORDER BY 2 DESC, 1"""
    )
    selection_counts = dict_rows(
        f"""SELECT selection_method, COUNT(*) FROM {src}
            WHERE value IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1"""
    )
    statement_counts = dict_rows(f"SELECT statement, COUNT(*) FROM {src} GROUP BY 1 ORDER BY 1")
    rows_per_stock = dict_rows(
        f"""SELECT c, COUNT(*) FROM (
              SELECT stock_code, COUNT(value) AS c FROM {src} GROUP BY 1) GROUP BY 1 ORDER BY 1"""
    )
    manual_rows, manual_stocks = con.execute(
        f"""SELECT COUNT(*), COUNT(DISTINCT stock_code) FROM {src}
            WHERE requires_manual_review = TRUE"""
    ).fetchone()
    report_year_counts = dict_rows(f"SELECT report_year, COUNT(*) FROM {src} GROUP BY 1 ORDER BY 1")
    report_date_counts = dict_rows(f"SELECT report_date, COUNT(*) FROM {src} GROUP BY 1 ORDER BY 1")

    return {
        "ledger_rows": rows,
        "stocks_total": stocks,
        "reports_total": stocks,
        "extracted_ok_reports": report_status_reports.get("extracted_ok", 0),
        "extraction_failed_reports": report_status_reports.get("extract_failed", 0),
        "download_failed_reports": report_status_reports.get("download_failed", 0),
        "convert_failed_reports": report_status_reports.get("convert_failed", 0),
        "report_status_reports": report_status_reports,
        "report_status_rows": report_status_rows,
        "nonnull_total": nonnull,
        "null_total": null_total,
        "field_fill_rate_all_cells": round(nonnull / rows, 4),
        "per_field": per_field,
        "field_distribution": {
            name: {"label": info["label"], "nonnull": info["nonnull"], "null_total": info["null_total"]}
            for name, info in per_field.items()
        },
        "missing_reason_counts_all_rows": missing_reason_counts,
        "selection_method_counts_nonnull": selection_counts,
        "statement_counts_rows": statement_counts,
        "rows_per_stock_nonnull_distribution": rows_per_stock,
        "requires_manual_review_rows": int(manual_rows),
        "requires_manual_review_stocks": int(manual_stocks),
        "report_year_counts": report_year_counts,
        "report_date_counts": report_date_counts,
    }


def _declarations(report_year: str) -> dict[str, Any]:
    return {
        "table_role": "Candidate ledger only; every row is uncertified (certified=false); "
        "C4/PIT/official use is prohibited.",
        "certification_flags": "value_verified/time_verified/version_verified/certified are "
        "forced FALSE for all rows by this importer.",
        "c3_version_restatement": "NOT done; version_verified=false; no 2025 comparative / "
        "correction reconciliation was performed for this ledger.",
        "c4_certification": "NOT certified; no independent reviewer sign-off; certified_rows=0; "
        "the C4 loader must NEVER read backtest.official_financial_candidate.",
        "official_table": "backtest.official_financial is NOT created or modified by this "
        "importer and is not implied to exist by these candidate rows.",
        "scope": f"FY{report_year} SSE/SZSE A-share non-financial batch only; BSE, B-shares "
        "and financials are excluded; not full-market; no all-coverage claim.",
        "auto_consistency": "author-side auto check only; NOT independent review and NOT "
        "certification.",
        "pit": "not PIT-certified; available_at is NULL / not computed; time_verified=false.",
        "missing_values": "SQL NULL + non-empty missing_reason preserved; never zero-filled, "
        "no proxy values.",
    }


def _ledger_facts(
    con: duckdb.DuckDBPyConnection, path: Path, sha: str, size_bytes: int
) -> dict[str, Any]:
    schema = _read_parquet_schema(con, path)
    _validate_parquet_schema(schema)
    _validate_ledger_contract(con, path)
    coverage = _compute_coverage(con, path)

    src = _parquet_source(path)
    extractor_rows = con.execute(
        f"SELECT DISTINCT extractor_version, extractor_sha256 FROM {src}"
    ).fetchall()
    if len(extractor_rows) != 1:
        raise ContractError(
            f"ledger has {len(extractor_rows)} distinct extractor_version/extractor_sha256 "
            "pairs; candidate manifest records exactly one extractor identity"
        )
    extractor_version, extractor_sha256 = (str(v) for v in extractor_rows[0])
    if not extractor_version or not extractor_sha256:
        raise ContractError("ledger extractor_version/extractor_sha256 is empty")

    max_extracted = con.execute(f"SELECT MAX(extracted_at) FROM {src}").fetchone()[0]
    generated_at = str(max_extracted) if max_extracted is not None else "unknown"
    report_years = sorted(int(key) for key in coverage["report_year_counts"])
    report_year = ",".join(str(year) for year in report_years)

    facts: dict[str, Any] = {
        "ledger_path": str(path),
        "ledger_sha256": sha,
        "ledger_bytes": int(size_bytes),
        "ledger_rows": int(coverage["ledger_rows"]),
        "report_year": report_year,
        "extractor_version": extractor_version,
        "extractor_sha256": extractor_sha256,
        "generated_at": generated_at,
        "ledger_parquet_schema": [[name, LEDGER_PARQUET_TYPES[name]] for name in LEDGER_COLUMNS],
        "coverage": coverage,
    }
    facts["declarations"] = _declarations(report_year)
    return facts


def _load_ledger_with_sha(path: Path) -> tuple[dict[str, Any], list[tuple[Any, ...]]]:
    """Hash + validate the ledger; reject a file that changes while being read."""
    if not path.is_file():
        raise ContractError(f"ledger 不存在: {path}")
    try:
        sha_before = _sha256_file(path)
        size_before = path.stat().st_size
    except OSError as exc:
        raise ContractError(f"ledger 不可读: {path}: {type(exc).__name__}: {exc}") from exc
    con = duckdb.connect()
    try:
        facts = _ledger_facts(con, path, sha_before, size_before)
        expected_rows = _fetch_expected_rows(con, path)
    finally:
        con.close()
    try:
        sha_after = _sha256_file(path)
        size_after = path.stat().st_size
    except OSError as exc:
        raise ContractError(f"ledger 复读失败: {path}: {type(exc).__name__}: {exc}") from exc
    if sha_before != sha_after or size_before != size_after:
        raise ContractError(
            f"ledger 在读取/校验过程中被修改: {path} ({sha_before} -> {sha_after})"
        )
    if len(expected_rows) != int(facts["ledger_rows"]):
        raise ContractError(
            f"ledger row fetch count {len(expected_rows)} != counted rows {facts['ledger_rows']}"
        )
    return facts, expected_rows


# --------------------------------------------------------------------------- #
# optional summary manifest (Phase 2a summary JSON)
# --------------------------------------------------------------------------- #
def _load_summary_with_sha(path: Path) -> tuple[dict[str, Any], str]:
    if not path.is_file():
        raise ContractError(f"summary manifest not found: {path}")
    try:
        sha_before = _sha256_file(path)
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError(
            f"summary manifest unreadable: {path}: {type(exc).__name__}: {exc}"
        ) from exc
    try:
        sha_after = _sha256_file(path)
    except OSError as exc:
        raise ContractError(
            f"summary manifest re-read failed: {path}: {type(exc).__name__}: {exc}"
        ) from exc
    if sha_before != sha_after:
        raise ContractError(f"summary manifest changed while reading: {path}")
    if not isinstance(payload, dict):
        raise ContractError("summary manifest must be a JSON object")
    return payload, sha_before


def _validate_summary(summary: dict[str, Any], facts: dict[str, Any]) -> None:
    """Cross-check a Phase 2a summary JSON against the ledger-derived coverage."""
    if not isinstance(summary, dict):
        raise ContractError("summary manifest must be a JSON object")
    coverage = facts["coverage"]
    errors: list[str] = []

    def compare(label: str, got: Any, expected: Any) -> None:
        if got != expected:
            errors.append(f"{label}: summary={got!r} ledger={expected!r}")

    integer_keys = (
        "ledger_rows",
        "stocks_total",
        "reports_total",
        "extracted_ok_reports",
        "extraction_failed_reports",
        "download_failed_reports",
        "convert_failed_reports",
        "nonnull_total",
        "null_total",
    )
    for key in integer_keys:
        if key not in summary:
            raise ContractError(f"summary manifest missing required key: {key}")
        compare(key, summary.get(key), coverage[key])

    if "field_fill_rate_all_cells" not in summary:
        raise ContractError("summary manifest missing required key: field_fill_rate_all_cells")
    rate = summary.get("field_fill_rate_all_cells")
    if not isinstance(rate, (int, float)) or abs(float(rate) - coverage["field_fill_rate_all_cells"]) > 1e-4:
        errors.append(
            f"field_fill_rate_all_cells: summary={rate!r} "
            f"ledger={coverage['field_fill_rate_all_cells']!r}"
        )

    summary_fields = summary.get("per_field")
    if not isinstance(summary_fields, dict):
        raise ContractError("summary manifest missing/invalid required key: per_field")
    for field_name, expected in coverage["per_field"].items():
        item = summary_fields.get(field_name)
        if not isinstance(item, dict):
            errors.append(f"per_field.{field_name}: missing from summary manifest")
            continue
        compare(f"per_field.{field_name}.nonnull", item.get("nonnull"), expected["nonnull"])
        compare(f"per_field.{field_name}.null_total", item.get("null_total"), expected["null_total"])
        compare(
            f"per_field.{field_name}.missing_reasons",
            item.get("missing_reasons"),
            expected["missing_reasons"],
        )
        if "label" in item:
            compare(f"per_field.{field_name}.label", item.get("label"), expected["label"])

    for key, expected in (
        ("missing_reason_counts_all_rows", coverage["missing_reason_counts_all_rows"]),
        ("selection_method_counts_nonnull", coverage["selection_method_counts_nonnull"]),
        ("statement_counts_rows", coverage["statement_counts_rows"]),
    ):
        if key not in summary:
            raise ContractError(f"summary manifest missing required key: {key}")
        compare(key, summary.get(key), expected)

    if "report_status_counts" in summary:
        compare("report_status_counts", summary.get("report_status_counts"), coverage["report_status_reports"])

    extractor = summary.get("extractor")
    if not isinstance(extractor, dict):
        raise ContractError("summary manifest missing/invalid required key: extractor")
    compare("extractor.version", extractor.get("version"), facts["extractor_version"])
    compare("extractor.sha256", extractor.get("sha256"), facts["extractor_sha256"])

    certification = summary.get("certification_status")
    if not isinstance(certification, dict):
        raise ContractError("summary manifest missing/invalid required key: certification_status")
    if certification.get("C4_certified") is not False:
        errors.append(
            f"certification_status.C4_certified must be False for a candidate ledger: "
            f"{certification.get('C4_certified')!r}"
        )
    if certification.get("certified_rows") != 0:
        errors.append(
            f"certification_status.certified_rows must be 0: {certification.get('certified_rows')!r}"
        )

    if errors:
        raise ContractError(
            "summary manifest inconsistent with ledger: " + "; ".join(errors[:8])
        )


# --------------------------------------------------------------------------- #
# manifest helpers
# --------------------------------------------------------------------------- #
def _table_schema() -> list[list[str]]:
    return [[name, TABLE_COLUMN_TYPES[name]] for name in TABLE_COLUMNS]


def _official_state(legacy_before: Any, legacy_after: Any) -> dict[str, bool]:
    return {
        "present_before": isinstance(legacy_before, dict) and OFFICIAL_TABLE in legacy_before,
        "present_after": isinstance(legacy_after, dict) and OFFICIAL_TABLE in legacy_after,
    }


def _fixed_values(facts: dict[str, Any]) -> dict[str, str]:
    return {
        "schema_version": CANDIDATE_SCHEMA_VERSION,
        "builder": CANDIDATE_BUILDER,
        "table_name": CANDIDATE_TABLE,
        "candidate_only": "true",
        "c4_loader_reads_candidate": "false",
        "official_financial_created": "false",
        "c3_version_restatement_done": "false",
        "independent_review_certified": "false",
        "certified_rows": "0",
        "ledger_sha256": facts["ledger_sha256"],
        "ledger_bytes": str(facts["ledger_bytes"]),
        "ledger_rows": str(facts["ledger_rows"]),
        "extractor_version": facts["extractor_version"],
        "extractor_sha256": facts["extractor_sha256"],
        "generated_at": facts["generated_at"],
        "report_year": facts["report_year"],
    }


def _manifest_sections(
    facts: dict[str, Any], legacy_before: Any, legacy_after: Any
) -> dict[str, str]:
    return {
        "coverage_json": _jdump(facts["coverage"]),
        "ledger_parquet_schema_json": _jdump(facts["ledger_parquet_schema"]),
        "declarations_json": _jdump(facts["declarations"]),
        "table_schema_json": _jdump(_table_schema()),
        "table_columns_json": _jdump(list(TABLE_COLUMNS)),
        "official_financial_state_json": _jdump(_official_state(legacy_before, legacy_after)),
    }


def _ledger_history(
    prior_manifest: dict[str, str] | None, new_entry: dict[str, Any]
) -> list[dict[str, Any]]:
    """Distinct ledger-sha history; replace same-sha entry, keep others."""
    history: list[dict[str, Any]] = []
    if prior_manifest:
        parsed = _safe_json(prior_manifest.get("ledger_history_json"))
        if isinstance(parsed, list):
            history = [dict(item) for item in parsed if isinstance(item, dict)]
        if not history and prior_manifest.get("ledger_sha256"):
            history.append(
                {
                    "ledger_sha256": prior_manifest.get("ledger_sha256"),
                    "ledger_bytes": prior_manifest.get("ledger_bytes"),
                    "ledger_rows": prior_manifest.get("ledger_rows"),
                    "ledger_path": prior_manifest.get("ledger_path"),
                    "imported_at": prior_manifest.get("imported_at"),
                }
            )
    history = [
        entry for entry in history if entry.get("ledger_sha256") != new_entry["ledger_sha256"]
    ]
    history.append(new_entry)
    return history


def _build_manifest(
    facts: dict[str, Any],
    expected_rows: list[tuple[Any, ...]],
    *,
    imported_at: str,
    history: list[dict[str, Any]],
    main_before: dict[str, Any],
    main_after: dict[str, Any],
    legacy_before: dict[str, Any],
    legacy_after: dict[str, Any],
    table_fp: dict[str, Any],
    backup: dict[str, Any],
    summary_input: dict[str, Any],
    verification: dict[str, Any],
) -> dict[str, str]:
    manifest: dict[str, Any] = {
        **_fixed_values(facts),
        **_manifest_sections(facts, legacy_before, legacy_after),
        "imported_at": imported_at,
        "imported_at_db": _db_timestamp_text(imported_at),
        "ledger_path": facts["ledger_path"],
        "ledger_history_json": _jdump(history),
        "summary_input_json": _jdump(summary_input),
        "backup_json": _jdump(backup),
        "main_fingerprint_before_json": _jdump(main_before),
        "main_fingerprint_after_json": _jdump(main_after),
        "legacy_backtest_objects_before_json": _jdump(legacy_before),
        "legacy_backtest_objects_after_json": _jdump(legacy_after),
        "table_fingerprint_json": _jdump(table_fp),
        "import_verification_json": _jdump(verification),
    }
    return {str(key): str(value) for key, value in manifest.items()}


# --------------------------------------------------------------------------- #
# DB state inspection (read-only helpers)
# --------------------------------------------------------------------------- #
def _backtest_objects(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    catalog = str(con.execute("SELECT current_database()").fetchone()[0])
    rows = con.execute(
        """SELECT table_name, table_type FROM information_schema.tables
           WHERE table_catalog = ? AND table_schema = 'backtest' ORDER BY table_name""",
        [catalog],
    ).fetchall()
    return {str(name): str(table_type) for name, table_type in rows}


def _schema_exists(con: duckdb.DuckDBPyConnection, schema: str = "backtest") -> bool:
    catalog = str(con.execute("SELECT current_database()").fetchone()[0])
    count = con.execute(
        """SELECT COUNT(*) FROM information_schema.schemata
           WHERE catalog_name = ? AND schema_name = ?""",
        [catalog, schema],
    ).fetchone()[0]
    return bool(count)


def _collect_legacy(con: duckdb.DuckDBPyConnection) -> dict[str, dict[str, Any]]:
    """Fingerprint every non-owned backtest object present now (before AND after)."""
    objects = _backtest_objects(con)
    out: dict[str, dict[str, Any]] = {}
    for name, type_name in objects.items():
        if name in OWNED_OBJECTS:
            continue
        try:
            fingerprint = _db_table_fingerprint(con, name)
        except Exception as exc:  # noqa: BLE001 - record unreadable object truthfully
            fingerprint = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        out[name] = {"type": type_name, "fingerprint": fingerprint}
    return out


def _compare_legacy_objects(stored: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    missing: list[str] = []
    changed: list[dict[str, Any]] = []
    for name in sorted(stored):
        entry = stored[name]
        cur = current.get(name)
        if not isinstance(entry, dict) or cur is None:
            missing.append(name)
            continue
        if cur.get("type") != entry.get("type") or cur.get("fingerprint") != entry.get(
            "fingerprint"
        ):
            changed.append(
                {
                    "name": name,
                    "fields": [
                        field
                        for field in ("type", "fingerprint")
                        if entry.get(field) != cur.get(field)
                    ],
                }
            )
    extra = sorted(set(current) - set(stored))
    return {
        "unchanged": not missing and not changed,
        "checked": sorted(stored),
        "missing": missing,
        "changed": changed,
        "extra_present_not_recorded": extra,
    }


def _inspect_state(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    objects = _backtest_objects(con)
    own = {name: objects.get(name) for name in OWNED_OBJECTS}
    present = [name for name in OWNED_OBJECTS if own[name] is not None]
    if not present:
        own_state = "absent"
    elif len(present) == len(OWNED_OBJECTS):
        own_state = "present"
    else:
        own_state = "partial"
    return {
        "schema_exists": _schema_exists(con),
        "objects": [{"name": name, "type": objects[name]} for name in sorted(objects)],
        "own_objects": own,
        "own_state": own_state,
        "own_wrong_type": {
            name: own[name]
            for name in OWNED_OBJECTS
            if own[name] is not None and own[name] != "BASE TABLE"
        },
        "other_backtest_objects": sorted(set(objects) - set(OWNED_OBJECTS)),
        "official_financial_present": objects.get(OFFICIAL_TABLE) is not None,
        "extra_backtest_objects": sorted(
            set(objects) - set(OWNED_OBJECTS) - set(KNOWN_BACKTEST_OBJECTS)
        ),
    }


def _read_manifest(
    con: duckdb.DuckDBPyConnection,
) -> tuple[dict[str, str] | None, str | None]:
    objects = _backtest_objects(con)
    if CANDIDATE_MANIFEST_TABLE not in objects:
        return None, f"backtest.{CANDIDATE_MANIFEST_TABLE} is missing"
    if objects[CANDIDATE_MANIFEST_TABLE] != "BASE TABLE":
        return None, (
            f"backtest.{CANDIDATE_MANIFEST_TABLE} type is "
            f"{objects[CANDIDATE_MANIFEST_TABLE]}, not a base table"
        )
    try:
        rows = con.execute(
            f"SELECT key, value FROM backtest.{_q(CANDIDATE_MANIFEST_TABLE)}"
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 - report unreadable manifest instead of hiding it
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"
    keys = [str(row[0]) for row in rows]
    if len(set(keys)) != len(keys):
        return None, f"duplicate keys in backtest.{CANDIDATE_MANIFEST_TABLE}"
    manifest: dict[str, str] = {}
    bad_values = []
    for key, value in rows:
        if not isinstance(value, str):
            bad_values.append(str(key))
        manifest[str(key)] = value
    if bad_values:
        return None, f"non-string manifest values for keys: {sorted(bad_values)[:10]}"
    return manifest, None


def _manifest_summary(manifest: dict[str, str] | None) -> dict[str, Any]:
    if not manifest:
        return {"present": False, "key_count": 0, "keys": []}
    history = _safe_json(manifest.get("ledger_history_json"))
    summary_input = _safe_json(manifest.get("summary_input_json"))
    return {
        "present": True,
        "key_count": len(manifest),
        "keys": sorted(manifest),
        "schema_version": manifest.get("schema_version"),
        "builder": manifest.get("builder"),
        "imported_at": manifest.get("imported_at"),
        "imported_at_db": manifest.get("imported_at_db"),
        "ledger_sha256": manifest.get("ledger_sha256"),
        "ledger_bytes": manifest.get("ledger_bytes"),
        "ledger_rows": manifest.get("ledger_rows"),
        "certified_rows": manifest.get("certified_rows"),
        "candidate_only": manifest.get("candidate_only"),
        "c4_loader_reads_candidate": manifest.get("c4_loader_reads_candidate"),
        "official_financial_created": manifest.get("official_financial_created"),
        "c3_version_restatement_done": manifest.get("c3_version_restatement_done"),
        "independent_review_certified": manifest.get("independent_review_certified"),
        "summary_input": summary_input,
        "ledger_history": history if isinstance(history, list) else [],
    }


def _existing_summary(
    existing: dict[str, Any],
    manifest: dict[str, str] | None,
    manifest_error: str | None,
) -> dict[str, Any]:
    return {
        "schema_exists": existing["schema_exists"],
        "objects": existing["objects"],
        "own_objects": existing["own_objects"],
        "own_state": existing["own_state"],
        "own_wrong_type": existing["own_wrong_type"],
        "other_backtest_objects": existing["other_backtest_objects"],
        "official_financial_present": existing["official_financial_present"],
        "extra_backtest_objects": existing["extra_backtest_objects"],
        "candidate_manifest": _manifest_summary(manifest),
        "candidate_manifest_error": manifest_error,
    }


def _certification_counts(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Count rows whose certification columns are not all FALSE (in candidate table)."""
    parts = [
        f"SUM(CASE WHEN {_q(name)} = FALSE THEN 0 ELSE 1 END)" for name in CERTIFICATION_COLUMNS
    ]
    row = con.execute(
        f"""SELECT SUM(CASE WHEN certified = TRUE THEN 1 ELSE 0 END),
                   {', '.join(parts)}
            FROM backtest.{_q(CANDIDATE_TABLE)}"""
    ).fetchone()
    certified_rows = int(row[0] or 0)
    violations = sum(int(value or 0) for value in row[1:])
    return {
        "certified_true_rows": certified_rows,
        "non_false_flag_rows": violations,
        "certified_rows": certified_rows,
        "flags_all_false": violations == 0,
    }


# --------------------------------------------------------------------------- #
# verification (read-only; used by --verify-only, idempotent check, in-txn, post)
# --------------------------------------------------------------------------- #
def _verification_summary(
    facts: dict[str, Any],
    expected_rows: list[tuple[Any, ...]],
    table_fp: dict[str, Any],
    main_before: Any,
    main_after: Any,
    legacy_before: Any,
    legacy_after: Any,
    official_before: bool,
    official_after: bool,
    cert_counts: dict[str, Any],
) -> dict[str, Any]:
    row_count_match = isinstance(table_fp, dict) and table_fp.get("rows") == len(expected_rows)
    try:
        main_unchanged = (
            isinstance(main_before, dict)
            and isinstance(main_after, dict)
            and bool(_compare_object_fingerprints(main_before, main_after)["equal"])
        )
    except Exception:  # noqa: BLE001 - malformed fingerprint payload = not unchanged
        main_unchanged = False
    try:
        legacy_unchanged = (
            isinstance(legacy_before, dict)
            and isinstance(legacy_after, dict)
            and bool(_compare_legacy_objects(legacy_before, legacy_after)["unchanged"])
        )
    except Exception:  # noqa: BLE001
        legacy_unchanged = False
    official_created = bool(official_after and not official_before)
    certified_rows = int(cert_counts.get("certified_rows", -1))
    flags_all_false = cert_counts.get("flags_all_false") is True
    all_ok = bool(
        row_count_match
        and main_unchanged
        and legacy_unchanged
        and not official_created
        and official_before == official_after
        and certified_rows == 0
        and flags_all_false
    )
    return {
        "status": "PASS" if all_ok else "FAIL",
        "ledger_sha256": facts["ledger_sha256"],
        "ledger_bytes": facts["ledger_bytes"],
        "ledger_rows": facts["ledger_rows"],
        "db_rows": table_fp.get("rows") if isinstance(table_fp, dict) else None,
        "row_count_match": bool(row_count_match),
        "candidate_table_fingerprint_sha256": (
            table_fp.get("fingerprint_sha256") if isinstance(table_fp, dict) else None
        ),
        "main_fingerprint_before": (
            main_before.get("fingerprint_sha256") if isinstance(main_before, dict) else None
        ),
        "main_fingerprint_after": (
            main_after.get("fingerprint_sha256") if isinstance(main_after, dict) else None
        ),
        "main_unchanged": main_unchanged,
        "main_objects_checked": (
            main_before.get("object_count") if isinstance(main_before, dict) else None
        ),
        "legacy_objects_checked": (
            sorted(legacy_before) if isinstance(legacy_before, dict) else []
        ),
        "legacy_backtest_objects_unchanged": legacy_unchanged,
        "official_financial_present_before": bool(official_before),
        "official_financial_present_after": bool(official_after),
        "official_financial_created": official_created,
        "certified_rows": certified_rows,
        "certification_flags_all_false": flags_all_false,
    }


def _verify_candidate(
    con: duckdb.DuckDBPyConnection,
    facts: dict[str, Any],
    expected_rows: list[tuple[Any, ...]],
    *,
    current_ledger_sha: str | None = None,
    current_ledger_bytes: int | None = None,
    summary_path: Path | None = None,
    summary_required: bool = False,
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

    objects = _backtest_objects(con)
    existing = _inspect_state(con)
    schema_ok = _schema_exists(con)
    candidate_present = objects.get(CANDIDATE_TABLE) == "BASE TABLE"
    manifest_present = objects.get(CANDIDATE_MANIFEST_TABLE) == "BASE TABLE"
    manifest, manifest_error = _read_manifest(con)
    out: dict[str, Any] = {
        "status": "FAIL",
        "verified_at": _now_iso(),
        "ledger_path": facts["ledger_path"],
        "ledger_sha256": facts["ledger_sha256"],
        "ledger_bytes": facts["ledger_bytes"],
        "ledger_rows": facts["ledger_rows"],
        "checks": checks,
        "failures": failures,
        "cells": {},
        "backtest_objects": existing["objects"],
        "other_backtest_objects": existing["other_backtest_objects"],
        "extra_backtest_objects": existing["extra_backtest_objects"],
        "manifest_summary": _manifest_summary(manifest),
        "coverage": facts["coverage"],
        "extractor": {
            "version": facts["extractor_version"],
            "sha256": facts["extractor_sha256"],
        },
        "generated_at": facts["generated_at"],
        "report_year": facts["report_year"],
        "main": {},
        "legacy": {},
        "official_financial": {},
        "table_fingerprint": {},
        "import_verification": {},
        "summary_input": {},
    }

    def finish() -> dict[str, Any]:
        out.update(
            status="PASS" if not failures else "FAIL",
            failures=failures,
            elapsed_seconds=round(time.time() - started, 2),
        )
        return out

    add(
        "backtest_schema_present",
        schema_ok,
        "backtest schema exists" if schema_ok else "backtest schema is missing",
    )
    add(
        "candidate_table_present",
        candidate_present,
        f"backtest.{CANDIDATE_TABLE} is a base table"
        if candidate_present
        else f"backtest.{CANDIDATE_TABLE} missing or not a base table: "
        f"{objects.get(CANDIDATE_TABLE)!r}",
    )
    add(
        "manifest_table_present",
        manifest_present,
        f"backtest.{CANDIDATE_MANIFEST_TABLE} is a base table"
        if manifest_present
        else f"backtest.{CANDIDATE_MANIFEST_TABLE} missing or not a base table: "
        f"{objects.get(CANDIDATE_MANIFEST_TABLE)!r}",
    )

    stored_main = stored_main_after = stored_legacy = stored_legacy_after = None
    imported_ts: datetime | None = None
    imported_ok = False

    if manifest is None:
        add("manifest_keys", False, manifest_error or "candidate manifest unreadable")
        add("manifest_integrity", False, "manifest unavailable")
        add("manifest_sections", False, "manifest unavailable")
        add("manifest_imported_at", False, "manifest unavailable")
        add("manifest_ledger_history", False, "manifest unavailable")
        add("manifest_summary_input", False, "manifest unavailable")
        add("manifest_backup_provenance", False, "manifest unavailable")
    else:
        missing_keys = [key for key in MANIFEST_REQUIRED_KEYS if key not in manifest]
        empty_keys = [
            key
            for key in MANIFEST_REQUIRED_KEYS
            if key in manifest and (manifest[key] is None or str(manifest[key]) == "")
        ]
        add(
            "manifest_keys",
            not missing_keys and not empty_keys,
            f"missing={missing_keys} empty={empty_keys}"
            if missing_keys or empty_keys
            else f"all {len(MANIFEST_REQUIRED_KEYS)} required manifest keys present and non-empty",
        )
        fixed = _fixed_values(facts)
        bad_fixed = [key for key, value in fixed.items() if manifest.get(key) != value]
        add(
            "manifest_integrity",
            not bad_fixed,
            f"mismatch={bad_fixed}"
            if bad_fixed
            else "schema/builder/candidate-only flags/ledger sha+bytes+rows/extractor/"
            "generated_at/report_year match this ledger and importer",
        )
        stored_main = _safe_json(manifest.get("main_fingerprint_before_json"))
        stored_main_after = _safe_json(manifest.get("main_fingerprint_after_json"))
        stored_legacy = _safe_json(manifest.get("legacy_backtest_objects_before_json"))
        stored_legacy_after = _safe_json(manifest.get("legacy_backtest_objects_after_json"))
        try:
            sections = _manifest_sections(facts, stored_legacy, stored_legacy_after)
            bad_sections = [key for key, value in sections.items() if manifest.get(key) != value]
        except Exception as exc:  # noqa: BLE001
            bad_sections = [f"error:{type(exc).__name__}"]
        add(
            "manifest_sections",
            not bad_sections,
            f"mismatch={bad_sections}"
            if bad_sections
            else "coverage/ledger schema/declarations/table schema+columns/official state "
            "match the ledger and this importer",
        )
        try:
            parsed_imported = _db_timestamp(str(manifest.get("imported_at")))
            parsed_imported_text = _db_timestamp_text(str(manifest.get("imported_at")))
            imported_ok = parsed_imported_text == manifest.get("imported_at_db")
            imported_ts = parsed_imported
        except (TypeError, ValueError):
            imported_ok = False
        add(
            "manifest_imported_at",
            imported_ok,
            f"imported_at={manifest.get('imported_at')} imported_at_db="
            f"{manifest.get('imported_at_db')}",
        )
        history = _safe_json(manifest.get("ledger_history_json"))
        history_ok = False
        history_detail = "ledger_history_json is not a list"
        if isinstance(history, list) and history:
            entry_errors: list[str] = []
            shas: list[str] = []
            for index, entry in enumerate(history):
                if not isinstance(entry, dict):
                    entry_errors.append(f"[{index}] not an object")
                    continue
                for key in ("ledger_sha256", "ledger_bytes", "ledger_rows", "imported_at", "ledger_path"):
                    if not entry.get(key):
                        entry_errors.append(f"[{index}].{key} missing")
                shas.append(str(entry.get("ledger_sha256")))
            if len(set(shas)) != len(shas):
                entry_errors.append("duplicate ledger_sha256 entries")
            current_entries = [
                entry
                for entry in history
                if isinstance(entry, dict)
                and entry.get("ledger_sha256") == facts["ledger_sha256"]
            ]
            if len(current_entries) != 1:
                entry_errors.append(
                    f"current ledger sha entries={len(current_entries)} (expected exactly 1)"
                )
            else:
                current_entry = current_entries[0]
                for key, expected in (
                    ("ledger_bytes", str(facts["ledger_bytes"])),
                    ("ledger_rows", str(facts["ledger_rows"])),
                    ("imported_at", manifest.get("imported_at")),
                ):
                    if str(current_entry.get(key)) != expected:
                        entry_errors.append(
                            f"current entry {key}={current_entry.get(key)!r} != {expected!r}"
                        )
            history_ok = not entry_errors
            history_detail = (
                f"entries={len(history)} current ledger sha present with matching bytes/rows/"
                "imported_at"
                if history_ok
                else f"errors={entry_errors[:6]}"
            )
        add("manifest_ledger_history", history_ok, history_detail)

        # summary input provenance (sha re-checked only when a summary file is available)
        summary_input = _safe_json(manifest.get("summary_input_json"))
        summary_ok = False
        summary_detail = "summary_input_json is not an object"
        if isinstance(summary_input, dict):
            kind = summary_input.get("kind")
            if kind == "ledger_only":
                summary_ok = summary_input.get("path") is None and summary_input.get("sha256") is None
                summary_detail = (
                    "manifest computed from the ledger (summary_input kind=ledger_only)"
                    if summary_ok
                    else "ledger_only summary_input must have path=null and sha256=null"
                )
            elif kind == "summary_file":
                stored_sha = summary_input.get("sha256")
                stored_path = summary_input.get("path")
                shape_ok = (
                    isinstance(stored_sha, str)
                    and len(stored_sha) == 64
                    and isinstance(stored_path, str)
                    and bool(stored_path)
                )
                if not shape_ok:
                    summary_detail = "summary_file summary_input has invalid path/sha256"
                elif summary_path is None:
                    summary_ok = not summary_required
                    summary_detail = (
                        "summary input file not available; sha256 not rechecked"
                        if summary_ok
                        else "summary input file required but missing"
                    )
                else:
                    try:
                        current_summary_sha = _sha256_file(summary_path)
                    except OSError as exc:
                        current_summary_sha = f"unreadable: {type(exc).__name__}: {exc}"
                    summary_ok = current_summary_sha == stored_sha
                    summary_detail = (
                        f"summary file sha256 matches stored sha256 ({stored_sha[:12]}...)"
                        if summary_ok
                        else f"summary sha256 mismatch: current={current_summary_sha} "
                        f"stored={stored_sha}"
                    )
            else:
                summary_detail = f"unknown summary_input kind: {kind!r}"
        out["summary_input"] = {
            "stored": summary_input,
            "current_summary_path": str(summary_path) if summary_path is not None else None,
            "rechecked": summary_path is not None,
        }
        add("manifest_summary_input", summary_ok, summary_detail)

        backup = _safe_json(manifest.get("backup_json"))
        backup_ok = False
        backup_detail = "backup_json is not an object"
        if isinstance(backup, dict):
            sha_before = backup.get("sha256_before_write")
            sha_backup = backup.get("sha256_backup")
            size = backup.get("backup_size_bytes")
            path_text = backup.get("backup_path")
            shape_ok = (
                isinstance(path_text, str)
                and bool(path_text)
                and isinstance(sha_before, str)
                and len(sha_before) == 64
                and sha_before == sha_backup
                and isinstance(size, int)
                and size > 0
                and backup.get("hash_match") is True
                and isinstance(backup.get("reused_existing_backup"), bool)
            )
            backup_ok = shape_ok
            backup_detail = (
                f"backup path={path_text} size={size} sha256={sha_before} "
                f"reused={backup.get('reused_existing_backup')} hash_match=true"
                if shape_ok
                else "backup_json lacks a verified sha256/size/path record"
            )
        add("manifest_backup_provenance", backup_ok, backup_detail)

    # ---- ledger file identity vs manifest ----
    add(
        "ledger_file_sha",
        manifest is not None
        and current_ledger_sha is not None
        and manifest.get("ledger_sha256") == current_ledger_sha,
        f"current_ledger_sha256={current_ledger_sha} "
        f"manifest_ledger_sha256={manifest.get('ledger_sha256') if manifest else None}",
    )
    add(
        "ledger_file_bytes",
        manifest is not None
        and current_ledger_bytes is not None
        and manifest.get("ledger_bytes") == str(current_ledger_bytes),
        f"current_ledger_bytes={current_ledger_bytes} "
        f"manifest_ledger_bytes={manifest.get('ledger_bytes') if manifest else None}",
    )

    # ---- table schema + full row read-back ----
    db_rows: list[tuple[Any, ...]] | None = None
    db_count: int | None = None
    current_fp: dict[str, Any] | None = None
    cert_counts: dict[str, Any] | None = None
    if candidate_present:
        try:
            desc = con.execute(f"DESCRIBE backtest.{_q(CANDIDATE_TABLE)}").fetchall()
            db_schema = [[str(row[0]), str(row[1])] for row in desc]
            expected_schema = _table_schema()
            add(
                "table_schema",
                db_schema == expected_schema,
                f"columns={len(db_schema)}"
                + ("" if db_schema == expected_schema else " (expected column names/types/order differ)"),
            )
            select_cols = ", ".join(_q(name) for name in TABLE_COLUMNS)
            raw_rows = con.execute(
                f"SELECT {select_cols} FROM backtest.{_q(CANDIDATE_TABLE)}"
            ).fetchall()
            db_rows = [tuple(row) for row in raw_rows]
            db_count = len(db_rows)
        except Exception as exc:  # noqa: BLE001 - record unreadable table as failure
            add("table_schema", False, f"{type(exc).__name__}: {str(exc)[:200]}")
            add("table_readable", False, f"{type(exc).__name__}: {str(exc)[:200]}")
    else:
        add("table_schema", False, f"backtest.{CANDIDATE_TABLE} missing; cannot check schema")

    expected_map = {_row_key(row): row for row in expected_rows}
    manifest_count_raw = manifest.get("ledger_rows") if manifest else None
    try:
        manifest_count = int(manifest_count_raw) if manifest_count_raw is not None else None
    except (TypeError, ValueError):
        manifest_count = None
    row_count_ok = (
        db_count is not None
        and db_count == len(expected_rows)
        and manifest_count == len(expected_rows)
        and len(expected_map) == len(expected_rows)
    )
    add(
        "row_count",
        row_count_ok,
        f"db_rows={db_count} expected_rows={len(expected_rows)} "
        f"manifest_ledger_rows={manifest_count_raw}",
    )

    cells: dict[str, Any] = {
        "expected": len(expected_rows),
        "db": db_count,
        "missing": [],
        "extra": [],
        "duplicate_keys": [],
        "mismatched": [],
    }
    if db_rows is not None and imported_ts is not None and imported_ok:
        c4_nulls = [None] * len(C4_EXTENSION_COLUMNS)
        expected_full = [(*row, *c4_nulls, imported_ts) for row in expected_rows]
        expected_full_map = {_row_key(row): row for row in expected_full}
        db_map: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        duplicate_keys: list[tuple[Any, ...]] = []
        for row in db_rows:
            key = _row_key(row)
            if key in db_map:
                duplicate_keys.append(key)
            else:
                db_map[key] = row
        missing = sorted(set(expected_full_map) - set(db_map))
        extra = sorted(set(db_map) - set(expected_full_map))
        mismatched: list[dict[str, Any]] = []
        for key in sorted(set(expected_full_map) & set(db_map)):
            expected_row = expected_full_map[key]
            actual_row = db_map[key]
            diff_cols = [
                TABLE_COLUMNS[index]
                for index in range(len(TABLE_COLUMNS))
                if expected_row[index] != actual_row[index]
            ]
            if diff_cols:
                mismatched.append(
                    {
                        "stock_code": _json_safe_value(key[0]),
                        "report_date": _json_safe_value(key[1]),
                        "field_name": _json_safe_value(key[2]),
                        "version_no": _json_safe_value(key[3]),
                        "columns": diff_cols,
                        "expected": {
                            col: _json_safe_value(expected_row[TABLE_COLUMNS.index(col)])
                            for col in diff_cols
                        },
                        "actual": {
                            col: _json_safe_value(actual_row[TABLE_COLUMNS.index(col)])
                            for col in diff_cols
                        },
                    }
                )
        cells.update(
            missing=[_key_json(key) for key in missing[:20]],
            extra=[_key_json(key) for key in extra[:20]],
            duplicate_keys=[_key_json(key) for key in duplicate_keys[:20]],
            mismatched=mismatched[:5],
            missing_count=len(missing),
            extra_count=len(extra),
            duplicate_key_count=len(duplicate_keys),
            mismatched_count=len(mismatched),
        )
        out["cells"] = cells
        add(
            "cells_exact",
            not duplicate_keys and not missing and not extra and not mismatched,
            f"missing={len(missing)} extra={len(extra)} duplicate_keys={len(duplicate_keys)} "
            f"mismatched={len(mismatched)} (all {len(TABLE_COLUMNS)} columns incl NULLs, "
            "C4 extension NULLs, imported_at and certification flags)",
            missing_count=len(missing),
            extra_count=len(extra),
            duplicate_key_count=len(duplicate_keys),
            mismatched_count=len(mismatched),
            mismatched_sample=mismatched[:5],
        )
    elif db_rows is not None:
        out["cells"] = cells
        add(
            "cells_exact",
            False,
            "manifest imported_at missing/unparseable; cannot build exact expected rows",
        )
    else:
        out["cells"] = cells
        add("cells_exact", False, "candidate table unavailable; rows cannot be compared")

    if candidate_present:
        try:
            cert_counts = _certification_counts(con)
            add(
                "certification_flags_all_false",
                cert_counts["flags_all_false"] and cert_counts["certified_rows"] == 0,
                f"certified_true_rows={cert_counts['certified_true_rows']} "
                f"non_false_flag_rows={cert_counts['non_false_flag_rows']} "
                f"(value_verified/time_verified/version_verified/certified must all be FALSE)",
                certified_true_rows=cert_counts["certified_true_rows"],
                non_false_flag_rows=cert_counts["non_false_flag_rows"],
            )
        except Exception as exc:  # noqa: BLE001
            add("certification_flags_all_false", False, f"{type(exc).__name__}: {str(exc)[:200]}")
        try:
            ts_rows = con.execute(
                f"SELECT DISTINCT imported_at FROM backtest.{_q(CANDIDATE_TABLE)}"
            ).fetchall()
            ts_texts = sorted({_format_db_timestamp(row[0]) for row in ts_rows})
            expected_ts = manifest.get("imported_at_db") if manifest else None
            imported_consistent = (
                len(ts_texts) == 1 and expected_ts is not None and ts_texts[0] == expected_ts
            )
            add(
                "imported_at_consistent",
                imported_consistent,
                f"distinct={ts_texts} manifest_imported_at_db={expected_ts}",
            )
        except Exception as exc:  # noqa: BLE001
            add("imported_at_consistent", False, f"{type(exc).__name__}: {str(exc)[:200]}")
    else:
        add("certification_flags_all_false", False, "candidate table unavailable")
        add("imported_at_consistent", False, "candidate table unavailable")

    # ---- candidate table fingerprint ----
    if candidate_present:
        try:
            current_fp = _db_table_fingerprint(con, CANDIDATE_TABLE)
        except Exception as exc:  # noqa: BLE001
            current_fp = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    stored_fp = _safe_json(manifest.get("table_fingerprint_json")) if manifest else None
    out["table_fingerprint"] = {"current": current_fp, "stored": stored_fp}
    add(
        "table_fingerprint",
        isinstance(stored_fp, dict)
        and isinstance(current_fp, dict)
        and "error" not in current_fp
        and current_fp == stored_fp,
        "current candidate table fingerprint == import-time table_fingerprint_json"
        if isinstance(stored_fp, dict) and isinstance(current_fp, dict) and current_fp == stored_fp
        else "candidate table fingerprint missing/malformed or differs from import-time value",
    )

    # ---- main fingerprint unchanged ----
    current_main: dict[str, Any] | None = None
    main_comparison: dict[str, Any] | None = None
    try:
        current_main = _collect_old_tables_fingerprint(con)
        if isinstance(stored_main, dict) and isinstance(stored_main.get("objects"), list):
            main_comparison = _compare_object_fingerprints(stored_main, current_main)
            main_ok = bool(main_comparison["equal"]) and (
                isinstance(stored_main_after, dict)
                and stored_main.get("fingerprint_sha256")
                == stored_main_after.get("fingerprint_sha256")
            )
            main_detail = (
                f"main objects {main_comparison['object_count_before']} -> "
                f"{main_comparison['object_count_after']}; missing={len(main_comparison['missing'])} "
                f"added={len(main_comparison['added'])} changed={len(main_comparison['changed'])}; "
                f"before/after stored sha match={stored_main.get('fingerprint_sha256') == (stored_main_after or {}).get('fingerprint_sha256')}"
            )
        else:
            main_ok = False
            main_detail = "stored main_fingerprint_before/after JSON missing/malformed"
    except Exception as exc:  # noqa: BLE001
        main_ok = False
        main_detail = f"{type(exc).__name__}: {str(exc)[:200]}"
    out["main"] = {
        "compared": main_comparison is not None,
        "comparison": main_comparison,
        "current_fingerprint_sha256": (
            current_main["fingerprint_sha256"] if current_main is not None else None
        ),
        "object_count": current_main["object_count"] if current_main is not None else None,
        "stored_before_sha256": (
            stored_main.get("fingerprint_sha256") if isinstance(stored_main, dict) else None
        ),
        "stored_after_sha256": (
            stored_main_after.get("fingerprint_sha256")
            if isinstance(stored_main_after, dict)
            else None
        ),
    }
    add("main_unchanged", main_ok, main_detail)

    # ---- pre-existing non-owned backtest objects unchanged ----
    current_legacy: dict[str, Any] | None = None
    legacy_comparison: dict[str, Any] | None = None
    try:
        current_legacy = _collect_legacy(con)
        if isinstance(stored_legacy, dict) and isinstance(stored_legacy_after, dict):
            legacy_comparison = _compare_legacy_objects(stored_legacy, current_legacy)
            legacy_ok = bool(legacy_comparison["unchanged"]) and stored_legacy == stored_legacy_after
            legacy_detail = (
                f"checked={len(legacy_comparison['checked'])} "
                f"missing={legacy_comparison['missing']} "
                f"changed={[item['name'] for item in legacy_comparison['changed']]} "
                f"extra_current={legacy_comparison['extra_present_not_recorded']} "
                f"stored before==after={stored_legacy == stored_legacy_after}"
            )
        else:
            legacy_ok = False
            legacy_detail = "stored legacy_backtest_objects before/after JSON missing/malformed"
    except Exception as exc:  # noqa: BLE001
        legacy_ok = False
        legacy_detail = f"{type(exc).__name__}: {str(exc)[:200]}"
    out["legacy"] = {
        "compared": legacy_comparison is not None,
        "comparison": legacy_comparison,
        "current_present": sorted(current_legacy) if isinstance(current_legacy, dict) else [],
        "stored_before_objects": sorted(stored_legacy) if isinstance(stored_legacy, dict) else [],
    }
    add("legacy_backtest_objects_unchanged", legacy_ok, legacy_detail)

    # ---- official_financial must never be created/modified by this importer ----
    official_state = (
        _safe_json(manifest.get("official_financial_state_json")) if manifest else None
    )
    official_now_present = objects.get(OFFICIAL_TABLE) is not None
    state_before = (
        bool(official_state.get("present_before")) if isinstance(official_state, dict) else None
    )
    state_after = (
        bool(official_state.get("present_after")) if isinstance(official_state, dict) else None
    )
    official_ok = bool(
        manifest is not None
        and manifest.get("official_financial_created") == "false"
        and state_before is not None
        and state_before == state_after
        and official_now_present == state_after
    )
    out["official_financial"] = {
        "present_now": official_now_present,
        "type": objects.get(OFFICIAL_TABLE),
        "state": official_state,
        "manifest_flag": (
            manifest.get("official_financial_created") if manifest is not None else None
        ),
    }
    add(
        "official_financial_not_created",
        official_ok,
        f"present_before={state_before} present_after={state_after} "
        f"present_now={official_now_present} "
        f"manifest official_financial_created="
        f"{manifest.get('official_financial_created') if manifest is not None else None}",
    )

    # ---- stored import verification summary recomputation ----
    verification_ok = False
    verification_detail = "manifest/state unavailable; cannot recompute import verification"
    recomputed: dict[str, Any] | None = None
    stored_verification = (
        _safe_json(manifest.get("import_verification_json")) if manifest is not None else None
    )
    if (
        manifest is not None
        and isinstance(stored_main, dict)
        and isinstance(stored_legacy, dict)
        and current_main is not None
        and current_legacy is not None
        and current_fp is not None
        and cert_counts is not None
        and state_before is not None
        and state_after is not None
    ):
        recomputed = _verification_summary(
            facts,
            expected_rows,
            current_fp,
            stored_main,
            current_main,
            stored_legacy,
            current_legacy,
            state_before,
            state_after,
            cert_counts,
        )
        verification_ok = (
            isinstance(stored_verification, dict)
            and stored_verification == recomputed
            and stored_verification.get("status") == "PASS"
        )
        verification_detail = (
            f"stored_status="
            f"{stored_verification.get('status') if isinstance(stored_verification, dict) else None} "
            f"recomputed_status={recomputed.get('status')} "
            f"equal={isinstance(stored_verification, dict) and stored_verification == recomputed}"
        )
    out["import_verification"] = {
        "stored": stored_verification,
        "recomputed": recomputed,
        "match": verification_ok,
    }
    add("import_verification", verification_ok, verification_detail)

    return finish()


def _assess_action(
    con: duckdb.DuckDBPyConnection,
    facts: dict[str, Any],
    expected_rows: list[tuple[Any, ...]],
    *,
    replace: bool,
    summary_path: Path | None,
) -> tuple[dict[str, Any], str, dict[str, Any] | None, dict[str, str] | None, str | None]:
    existing = _inspect_state(con)
    manifest, manifest_error = _read_manifest(con)
    prior_verify: dict[str, Any] | None = None
    if existing["own_state"] == "absent":
        action = "import"
    elif replace:
        action = "replace"
    elif manifest is None or manifest.get("ledger_sha256") != facts["ledger_sha256"]:
        action = "conflict"
    else:
        prior_verify = _verify_candidate(
            con,
            facts,
            expected_rows,
            current_ledger_sha=facts["ledger_sha256"],
            current_ledger_bytes=facts["ledger_bytes"],
            summary_path=summary_path,
            summary_required=False,
        )
        action = "skip_idempotent" if prior_verify["status"] == "PASS" else "conflict"
    return existing, action, prior_verify, manifest, manifest_error


# --------------------------------------------------------------------------- #
# write transaction
# --------------------------------------------------------------------------- #
def _write_candidate(
    db_path: Path,
    facts: dict[str, Any],
    expected_rows: list[tuple[Any, ...]],
    *,
    action: str,
    imported_at: str,
    history: list[dict[str, Any]],
    main_before: dict[str, Any],
    backup: dict[str, Any],
    summary_input: dict[str, Any],
    summary_path: Path | None,
) -> dict[str, Any]:
    started = time.time()
    con = duckdb.connect(str(db_path))
    dropped: list[dict[str, str]] = []
    imported_ts = _db_timestamp(imported_at)
    try:
        con.execute("BEGIN TRANSACTION")
        objects = _backtest_objects(con)
        if action == "replace":
            for name in OWNED_OBJECTS:
                if name not in objects:
                    continue
                if objects[name] != "BASE TABLE":
                    raise StateConflictError(
                        f"backtest.{name} type is {objects[name]}, not a base table; "
                        "refusing --replace (manual intervention required)"
                    )
                con.execute(f"DROP TABLE IF EXISTS backtest.{_q(name)}")
                dropped.append({"name": name, "type": objects[name]})
            print(
                f"[official-candidate] --replace dropped ONLY owned objects: {dropped}",
                flush=True,
            )
        con.execute("CREATE SCHEMA IF NOT EXISTS backtest")
        legacy_before = _collect_legacy(con)
        official_before = OFFICIAL_TABLE in legacy_before
        con.execute(CANDIDATE_DDL)
        con.execute(MANIFEST_DDL)
        insert_sql = (
            f"INSERT INTO backtest.{_q(CANDIDATE_TABLE)} "
            f"({', '.join(_q(name) for name in TABLE_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in TABLE_COLUMNS)})"
        )
        c4_nulls = [None] * len(C4_EXTENSION_COLUMNS)
        insert_rows = [(*row, *c4_nulls, imported_ts) for row in expected_rows]
        con.executemany(insert_sql, insert_rows)

        table_fp = _db_table_fingerprint(con, CANDIDATE_TABLE)
        cert_counts = _certification_counts(con)
        main_after = _collect_old_tables_fingerprint(con)
        main_cmp = _compare_object_fingerprints(main_before, main_after)
        legacy_after = _collect_legacy(con)
        legacy_cmp = _compare_legacy_objects(legacy_before, legacy_after)
        official_after = OFFICIAL_TABLE in legacy_after
        if not main_cmp["equal"]:
            raise ContractError(
                "in-transaction verification failed: main objects changed: "
                f"missing={main_cmp['missing']} added={main_cmp['added']} "
                f"changed={main_cmp['changed']}"
            )
        if not legacy_cmp["unchanged"]:
            raise ContractError(
                "in-transaction verification failed: pre-existing backtest objects changed: "
                f"missing={legacy_cmp['missing']} changed={legacy_cmp['changed']}"
            )
        if official_before != official_after:
            raise ContractError(
                "in-transaction verification failed: official_financial presence changed "
                f"({official_before} -> {official_after}); this importer must never create it"
            )
        if not cert_counts["flags_all_false"] or cert_counts["certified_rows"] != 0:
            raise ContractError(
                "in-transaction verification failed: certification columns of the inserted "
                f"candidate rows are not all FALSE: {cert_counts}"
            )
        verification = _verification_summary(
            facts,
            expected_rows,
            table_fp,
            main_before,
            main_after,
            legacy_before,
            legacy_after,
            official_before,
            official_after,
            cert_counts,
        )
        if verification["status"] != "PASS":
            raise ContractError(
                f"in-transaction verification summary is not PASS: {verification}"
            )
        manifest = _build_manifest(
            facts,
            expected_rows,
            imported_at=imported_at,
            history=history,
            main_before=main_before,
            main_after=main_after,
            legacy_before=legacy_before,
            legacy_after=legacy_after,
            table_fp=table_fp,
            backup=backup,
            summary_input=summary_input,
            verification=verification,
        )
        con.executemany(
            f"INSERT INTO backtest.{_q(CANDIDATE_MANIFEST_TABLE)} (key, value) VALUES (?, ?)",
            list(manifest.items()),
        )
        in_txn_verify = _verify_candidate(
            con,
            facts,
            expected_rows,
            current_ledger_sha=facts["ledger_sha256"],
            current_ledger_bytes=facts["ledger_bytes"],
            summary_path=summary_path,
            summary_required=True,
        )
        if in_txn_verify["status"] != "PASS":
            raise ContractError(
                "in-transaction verification failed before COMMIT: "
                + "; ".join(in_txn_verify["failures"])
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
        "dropped_objects": dropped,
        "legacy_before": legacy_before,
        "legacy_after": legacy_after,
        "main_comparison_before_after": main_cmp,
        "legacy_comparison_before_after": legacy_cmp,
        "table_fingerprint": table_fp,
        "certification_counts": cert_counts,
        "import_verification_summary": verification,
        "in_txn_verify": in_txn_verify,
        "official_financial_before": official_before,
        "official_financial_after": official_after,
        "checkpoint_seconds": checkpoint_seconds,
        "transaction_seconds": round(time.time() - started - checkpoint_seconds, 2),
    }


# --------------------------------------------------------------------------- #
# result printing
# --------------------------------------------------------------------------- #
def _print_verify(result: dict[str, Any]) -> None:
    cells = result.get("cells") or {}
    print(
        f"[verify] status={result.get('status')} db={result.get('db_path')} "
        f"ledger_sha256={result.get('ledger_sha256')}",
        flush=True,
    )
    print(
        f"[verify] candidate rows expected={cells.get('expected')} db={cells.get('db')} "
        f"missing={cells.get('missing_count', len(cells.get('missing') or []))} "
        f"extra={cells.get('extra_count', len(cells.get('extra') or []))} "
        f"duplicated={cells.get('duplicate_key_count', len(cells.get('duplicate_keys') or []))} "
        f"mismatched={cells.get('mismatched_count', len(cells.get('mismatched') or []))}",
        flush=True,
    )
    checks = result.get("checks") or []
    print(
        f"[verify] checks ok={sum(1 for c in checks if c.get('ok'))}/{len(checks)} "
        f"read_only={result.get('read_only', True)}; elapsed={result.get('total_seconds')}s",
        flush=True,
    )
    if result.get("failures"):
        print("[verify] FAILURES: " + "; ".join(result["failures"]), flush=True)
    else:
        print(
            "[verify] PASS: all checks OK; candidate is uncertified (certified=false, "
            "C3 not done); C4 loader must not read it",
            flush=True,
        )


def _ledger_report_fields(facts: dict[str, Any]) -> dict[str, Any]:
    return {
        "ledger_path": facts["ledger_path"],
        "ledger_sha256": facts["ledger_sha256"],
        "ledger_bytes": facts["ledger_bytes"],
        "ledger_rows": facts["ledger_rows"],
        "report_year": facts["report_year"],
        "generated_at": facts["generated_at"],
        "extractor": {
            "version": facts["extractor_version"],
            "sha256": facts["extractor_sha256"],
        },
        "coverage": facts["coverage"],
        "ledger_parquet_schema": facts["ledger_parquet_schema"],
        "declarations": facts["declarations"],
    }


# --------------------------------------------------------------------------- #
# --verify-only
# --------------------------------------------------------------------------- #
def _run_verify_only(args: argparse.Namespace) -> int:
    started = time.time()
    db_path = _resolve_db(args)
    ledger_path = _resolve_ledger(args)
    result: dict[str, Any] = {
        "mode": "verify-only",
        "status": "FAIL",
        "db_path": str(db_path),
        "ledger_path": str(ledger_path),
        "read_only": True,
        "wrote_db": False,
        "made_backup": False,
    }

    def early(code: int, error: str) -> int:
        result.update(status="FAIL", error=error, exit_code=code)
        result["total_seconds"] = round(time.time() - started, 2)
        print(f"[verify] ERROR: {error}", flush=True)
        _write_report(args.report, result)
        return code

    if not db_path.is_file():
        return early(2, f"DB file not found: {db_path}")
    try:
        facts, expected_rows = _load_ledger_with_sha(ledger_path)
        summary_path, summary_explicit = _resolve_summary(args, ledger_path)
        if summary_explicit and summary_path is None:
            raise ContractError(
                f"--manifest file not found: {Path(args.manifest).expanduser().resolve()}"
            )
        current_sha = _sha256_file(ledger_path)
        current_bytes = ledger_path.stat().st_size
    except (ContractError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return early(2, f"{type(exc).__name__}: {exc}")

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        verification = _verify_candidate(
            con,
            facts,
            expected_rows,
            current_ledger_sha=current_sha,
            current_ledger_bytes=current_bytes,
            summary_path=summary_path,
            summary_required=summary_explicit,
        )
    finally:
        con.close()
    result.update(verification)
    result.update(
        mode="verify-only",
        db_path=str(db_path),
        read_only=True,
        wrote_db=False,
        made_backup=False,
        certified_rows=0,
        candidate_only=True,
        c4_loader_reads_candidate=False,
        c3_version_restatement_done=False,
    )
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
    db_path = _resolve_db(args)
    ledger_path = _resolve_ledger(args)
    result: dict[str, Any] = {
        "mode": "dry-run",
        "dry_run": True,
        "status": "FAIL",
        "db_path": str(db_path),
        "ledger_path": str(ledger_path),
        "wrote_db": False,
        "made_backup": False,
        "read_only": True,
    }

    def finish(code: int, status: str, **extra: Any) -> int:
        result.update(status=status, exit_code=code, **extra)
        result["total_seconds"] = round(time.time() - started, 2)
        _write_report(args.report, result)
        return code

    if not db_path.is_file():
        print(f"[dry-run] ERROR DB file not found: {db_path}", flush=True)
        return finish(2, "FAIL", error=f"DB file not found: {db_path}")

    t_load = time.perf_counter()
    try:
        facts, expected_rows = _load_ledger_with_sha(ledger_path)
    except (ContractError, OSError, duckdb.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        print(f"[dry-run] LEDGER_INVALID: {error}", flush=True)
        return finish(2, "LEDGER_INVALID", error=error)
    result["ledger_load_seconds"] = round(time.perf_counter() - t_load, 2)
    result.update(_ledger_report_fields(facts))

    summary_path, summary_explicit = _resolve_summary(args, ledger_path)
    summary_input = {"kind": "ledger_only", "path": None, "sha256": None}
    if summary_explicit and summary_path is None:
        error = f"--manifest file not found: {Path(args.manifest).expanduser().resolve()}"
        print(f"[dry-run] MANIFEST_INVALID: {error}", flush=True)
        return finish(2, "MANIFEST_INVALID", error=error)
    if summary_path is not None:
        try:
            summary, summary_sha = _load_summary_with_sha(summary_path)
            _validate_summary(summary, facts)
        except (ContractError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            print(f"[dry-run] MANIFEST_INVALID: {error}", flush=True)
            return finish(2, "MANIFEST_INVALID", error=error)
        summary_input = {"kind": "summary_file", "path": str(summary_path), "sha256": summary_sha}
    result["manifest_input"] = summary_input

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        existing, action, prior_verify, manifest, manifest_error = _assess_action(
            con,
            facts,
            expected_rows,
            replace=bool(args.replace),
            summary_path=summary_path,
        )
    finally:
        con.close()
    would_write = action in ("import", "replace")
    backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else None
    backup_preview = (
        Path(args.backup_path).expanduser().resolve()
        if args.backup_path
        else _unique_backup_path(db_path, backup_dir)
    )
    result.update(
        action=action,
        would_write=would_write,
        would_backup=would_write,
        backup_path_preview=str(backup_preview),
        write_lock_active=any_write_lock_active(db_path),
        existing_state=_existing_summary(existing, manifest, manifest_error),
        prior_verify_status=prior_verify["status"] if prior_verify else None,
        prior_verify_failures=prior_verify["failures"] if prior_verify else [],
        prior_verify=prior_verify,
        free_bytes_before_write=shutil.disk_usage(db_path.parent).free,
        db_size_bytes_before_write=db_path.stat().st_size,
        required_backup_free_bytes=db_path.stat().st_size + 256 * 1024 * 1024,
        certified_rows=0,
        candidate_only=True,
        c4_loader_reads_candidate=False,
        c3_version_restatement_done=False,
        plan=(
            [f"action={action}"]
            + (
                [
                    "validate ledger + optional summary (done, read-only)",
                    "backup pre-write DB snapshot (mandatory; sha256 verified)",
                    "fingerprint main + every pre-existing non-owned backtest object",
                    "write: drop own candidate tables only if action=replace, create own "
                    "tables, insert candidate rows (+C4 NULLs, +imported_at, all cert flags "
                    "FALSE) + manifest, in-transaction verify",
                    "CHECKPOINT",
                    "post-verify read-only (still under write lease)",
                ]
                if would_write
                else (
                    ["idempotent: same ledger sha verifies -> no backup, no rewrite"]
                    if action == "skip_idempotent"
                    else [
                        "conflict: different ledger sha or drifted state -> re-run with "
                        "--replace (drops only this importer's two candidate tables)"
                    ]
                )
            )
        ),
    )
    if action == "conflict":
        failures = result["prior_verify_failures"] or [
            manifest_error or "candidate state does not verify against this ledger"
        ]
        print(
            "[dry-run] CONFLICT: existing candidate state does not verify against this "
            "ledger (or stores a different ledger sha); would need --replace. failures="
            + "; ".join(failures),
            flush=True,
        )
        return finish(3, "CONFLICT", prior_verify_failures=failures)
    print(
        f"[dry-run] action={action} would_write={would_write} would_backup={would_write} "
        f"wrote_db=False backup_preview={backup_preview} "
        f"write_lock_active={result['write_lock_active']} certified_rows=0",
        flush=True,
    )
    if would_write and result["write_lock_active"]:
        print(
            "[dry-run] NOTE: another write lock is active; a real run would exit 4 (LOCKED) "
            "without writing until the lock is released",
            flush=True,
        )
    return finish(0, "DRY_RUN_OK")


# --------------------------------------------------------------------------- #
# import (write mode)
# --------------------------------------------------------------------------- #
def _import_under_lease(
    args: argparse.Namespace,
    db_path: Path,
    facts: dict[str, Any],
    expected_rows: list[tuple[Any, ...]],
    summary_path: Path | None,
    summary_input: dict[str, Any],
    result: dict[str, Any],
) -> int:
    started = time.time()

    def done(code: int, status: str, **extra: Any) -> int:
        result.update(status=status, exit_code=code, **extra)
        return code

    t_state = time.perf_counter()
    ro = duckdb.connect(str(db_path), read_only=True)
    try:
        existing, action, prior_verify, prior_manifest, prior_manifest_error = _assess_action(
            ro,
            facts,
            expected_rows,
            replace=bool(args.replace),
            summary_path=summary_path,
        )
    finally:
        ro.close()
    result["timings"]["existing_state_seconds"] = round(time.perf_counter() - t_state, 2)
    result["existing_state"] = _existing_summary(existing, prior_manifest, prior_manifest_error)
    result["action"] = action
    print(
        f"[official-candidate] existing candidate state={existing['own_state']} "
        f"schema_exists={existing['schema_exists']} objects={len(existing['objects'])} "
        f"official_financial_present={existing['official_financial_present']} -> action={action}",
        flush=True,
    )

    if action == "skip_idempotent":
        imported_at = prior_manifest.get("imported_at") if prior_manifest else None
        print(
            "[official-candidate] IDEMPOTENT_SKIP: same ledger sha256 verifies against the "
            f"existing candidate tables (manifest imported_at={imported_at}); no backup, no rewrite",
            flush=True,
        )
        return done(
            0,
            "IDEMPOTENT_SKIP",
            wrote_db=False,
            made_backup=False,
            prior_verify=prior_verify,
            imported_at=imported_at,
            ledger_history=(
                _manifest_summary(prior_manifest).get("ledger_history") if prior_manifest else []
            ),
            certified_rows=0,
            candidate_only=True,
            c4_loader_reads_candidate=False,
            c3_version_restatement_done=False,
        )
    if action == "conflict":
        if prior_manifest is not None and prior_manifest.get("ledger_sha256") != facts["ledger_sha256"]:
            failures = [
                f"different ledger sha256: stored={prior_manifest.get('ledger_sha256')} "
                f"current={facts['ledger_sha256']}; --replace required"
            ]
        elif prior_verify is not None:
            failures = prior_verify["failures"]
        else:
            failures = [
                prior_manifest_error
                or "candidate objects exist without a usable candidate manifest"
            ]
        print(
            "[official-candidate] CONFLICT: existing candidate state does not verify against "
            "this ledger (or stores a different ledger sha256); re-run with --replace "
            "(rebuilds ONLY backtest.official_financial_candidate + "
            "backtest.official_financial_candidate_manifest; never official_financial). "
            "failures=" + "; ".join(failures),
            flush=True,
        )
        return done(
            3,
            "CONFLICT",
            wrote_db=False,
            made_backup=False,
            prior_verify=prior_verify,
            prior_verify_failures=failures,
            hint=(
                "existing candidate state is incomplete/inconsistent or stores a different "
                "ledger; re-run with --replace (drops/rebuilds only "
                "backtest.official_financial_candidate + "
                "backtest.official_financial_candidate_manifest; mandatory backup applies; "
                "official_financial is never touched)"
            ),
        )

    # Re-check ledger/summary identity inside the lease before spending time on the backup.
    try:
        current_ledger_sha = _sha256_file(facts["ledger_path"])
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"
        print(f"[official-candidate] LEDGER_CHANGED (DB NOT written): {error}", flush=True)
        return done(2, "LEDGER_CHANGED", error=error, wrote_db=False, made_backup=False)
    if current_ledger_sha != facts["ledger_sha256"]:
        error = (
            f"ledger changed while waiting for the write lease: {facts['ledger_sha256']} -> "
            f"{current_ledger_sha}; reload and retry"
        )
        print(f"[official-candidate] LEDGER_CHANGED (DB NOT written): {error}", flush=True)
        return done(2, "LEDGER_CHANGED", error=error, wrote_db=False, made_backup=False)
    if summary_input.get("kind") == "summary_file":
        try:
            current_summary_sha = _sha256_file(Path(summary_input["path"]))
        except (OSError, KeyError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            print(f"[official-candidate] MANIFEST_CHANGED (DB NOT written): {error}", flush=True)
            return done(2, "MANIFEST_CHANGED", error=error, wrote_db=False, made_backup=False)
        if current_summary_sha != summary_input.get("sha256"):
            error = (
                f"summary manifest changed while waiting for the write lease: "
                f"{summary_input.get('sha256')} -> {current_summary_sha}; reload and retry"
            )
            print(f"[official-candidate] MANIFEST_CHANGED (DB NOT written): {error}", flush=True)
            return done(2, "MANIFEST_CHANGED", error=error, wrote_db=False, made_backup=False)

    # ---- mandatory backup BEFORE any DB write ----
    backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else None
    if args.backup_path:
        backup_path = Path(args.backup_path).expanduser().resolve()
    else:
        backup_path = _unique_backup_path(db_path, backup_dir)
    db_size_before = db_path.stat().st_size
    try:
        backup = _ensure_backup(db_path, backup_dir=backup_dir, backup_path=backup_path)
    except (StateConflictError, ContractError, OSError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        result.update(
            status="BACKUP_FAILED",
            exit_code=4,
            wrote_db=False,
            made_backup=False,
            error=error,
            action=action,
            backup=None,
        )
        print(f"[official-candidate] BACKUP_FAILED (DB NOT written): {error}", flush=True)
        return 4
    result["backup"] = backup
    result["made_backup"] = True
    print(
        f"[official-candidate] backup "
        f"{'REUSED (sha256 verified)' if backup['reused_existing_backup'] else 'CREATED'} "
        f"-> {backup['backup_path']} size={_human_bytes(backup['backup_size_bytes'])} "
        f"sha256={backup['sha256_before_write']} elapsed={backup['elapsed_seconds']}s",
        flush=True,
    )

    # ---- pre-write main fingerprint ----
    t_fp = time.perf_counter()
    ro = duckdb.connect(str(db_path), read_only=True)
    try:
        main_before = _collect_old_tables_fingerprint(ro)
    finally:
        ro.close()
    result["timings"]["main_fingerprint_before_seconds"] = round(time.perf_counter() - t_fp, 2)
    print(
        f"[official-candidate] main before: {main_before['object_count']} objects "
        f"({main_before['base_table_count']} tables + {main_before['view_count']} views) "
        f"fingerprint={main_before['fingerprint_sha256']}",
        flush=True,
    )

    imported_at = _now_iso()
    new_entry = {
        "ledger_sha256": facts["ledger_sha256"],
        "ledger_bytes": facts["ledger_bytes"],
        "ledger_rows": facts["ledger_rows"],
        "ledger_path": facts["ledger_path"],
        "imported_at": imported_at,
    }
    history = _ledger_history(prior_manifest, new_entry)
    result["ledger_history"] = history

    # ---- transactional write + in-txn verify ----
    t_write = time.perf_counter()
    try:
        write_info = _write_candidate(
            db_path,
            facts,
            expected_rows,
            action=action,
            imported_at=imported_at,
            history=history,
            main_before=main_before,
            backup=backup,
            summary_input=summary_input,
            summary_path=summary_path,
        )
    except StateConflictError as exc:
        error = f"{type(exc).__name__}: {exc}"
        result.update(
            status="CONFLICT",
            exit_code=3,
            wrote_db=False,
            made_backup=True,
            error=error,
            action=action,
            backup=backup,
        )
        print(f"[official-candidate] CONFLICT (DB NOT written): {error}", flush=True)
        return 3
    except Exception as exc:  # noqa: BLE001 - report any write failure, backup stays intact
        error = f"{type(exc).__name__}: {exc}"
        result.update(
            status="IMPORT_FAILED_ROLLED_BACK",
            exit_code=1,
            wrote_db=False,
            made_backup=True,
            error=error,
            action=action,
            backup=backup,
            imported_at=imported_at,
        )
        print(
            "[official-candidate] IMPORT_FAILED (transaction rolled back; backup intact at "
            f"{backup['backup_path']}): {error}",
            flush=True,
        )
        return 1

    result["timings"]["write_transaction_seconds"] = round(time.perf_counter() - t_write, 2)
    result["timings"]["checkpoint_seconds"] = write_info["checkpoint_seconds"]
    result["timings"]["transaction_seconds_excl_checkpoint"] = write_info["transaction_seconds"]
    result["action"] = action
    result["wrote_db"] = True
    result["imported_at"] = imported_at
    result["dropped_objects"] = write_info["dropped_objects"]
    result["main_fingerprint_before"] = main_before["fingerprint_sha256"]
    result["main_fingerprint_after"] = write_info["main_comparison_before_after"]["fingerprint_after"]
    result["main_comparison_before_after"] = write_info["main_comparison_before_after"]
    result["legacy_comparison_before_after"] = write_info["legacy_comparison_before_after"]
    result["legacy_objects_checked"] = sorted(write_info["legacy_before"])
    result["official_financial_present_before"] = write_info["official_financial_before"]
    result["official_financial_present_after"] = write_info["official_financial_after"]
    result["certification_counts"] = write_info["certification_counts"]
    result["import_verification_summary"] = write_info["import_verification_summary"]
    result["in_txn_verify_status"] = write_info["in_txn_verify"]["status"]
    result["certified_rows"] = 0
    result["candidate_only"] = True
    result["c4_loader_reads_candidate"] = False
    result["c3_version_restatement_done"] = False
    print(
        f"[official-candidate] wrote {len(expected_rows)} candidate rows + manifest under "
        f"action={action}; in-txn verify={write_info['in_txn_verify']['status']}; "
        f"official_financial_present={write_info['official_financial_after']} "
        f"(created={write_info['official_financial_after'] and not write_info['official_financial_before']})",
        flush=True,
    )

    # ---- post-verify read-only, still inside the lease ----
    t_ver = time.perf_counter()
    try:
        ledger_sha_after = _sha256_file(Path(facts["ledger_path"]))
        ledger_bytes_after = Path(facts["ledger_path"]).stat().st_size
    except OSError as exc:
        ledger_sha_after = None
        ledger_bytes_after = None
        result["post_verify_ledger_error"] = f"{type(exc).__name__}: {exc}"
    ro = duckdb.connect(str(db_path), read_only=True)
    try:
        post_verify = _verify_candidate(
            ro,
            facts,
            expected_rows,
            current_ledger_sha=ledger_sha_after,
            current_ledger_bytes=ledger_bytes_after,
            summary_path=summary_path,
            summary_required=False,
        )
    finally:
        ro.close()
    result["timings"]["post_verify_seconds"] = round(time.perf_counter() - t_ver, 2)
    result["post_verify"] = post_verify
    result["db_size_bytes_before"] = db_size_before
    result["db_size_bytes_after"] = db_path.stat().st_size
    result["db_growth_bytes"] = result["db_size_bytes_after"] - db_size_before
    result["timings"]["total_until_post_verify_seconds"] = round(time.time() - started, 2)
    if post_verify["status"] != "PASS":
        result.update(status="POST_VERIFY_FAIL", exit_code=1)
        print(
            "[official-candidate] POST_VERIFY_FAIL: " + "; ".join(post_verify["failures"]),
            flush=True,
        )
        return 1
    result.update(status="IMPORTED", exit_code=0)
    print(
        f"[official-candidate] IMPORTED action={action} rows={len(expected_rows)} "
        f"backup={backup['backup_path']} db_growth={_human_bytes(result['db_growth_bytes'])} "
        f"total={result['timings']['total_until_post_verify_seconds']}s; post-verify PASS; "
        "candidate ONLY: certified_rows=0 (C3 not done; C4 loader must not read it)",
        flush=True,
    )
    return 0


def _run_import(args: argparse.Namespace) -> int:
    started = time.time()
    db_path = _resolve_db(args)
    ledger_path = _resolve_ledger(args)
    result: dict[str, Any] = {
        "mode": "import",
        "status": "FAIL",
        "db_path": str(db_path),
        "ledger_path": str(ledger_path),
        "started_at": _now_iso(),
        "replace_requested": bool(args.replace),
        "timings": {},
        "wrote_db": False,
        "made_backup": False,
        "write_lease_held": False,
        "read_only": False,
    }

    def finish(code: int, status: str, **extra: Any) -> int:
        result.update(status=status, exit_code=code, **extra)
        result["total_seconds"] = round(time.time() - started, 2)
        _write_report(args.report, result)
        return code

    if not db_path.is_file():
        error = f"DB file not found (this tool never creates a new DB): {db_path}"
        print(f"[official-candidate] FAIL: {error}", flush=True)
        return finish(2, "FAIL", error=error)

    t_load = time.perf_counter()
    try:
        facts, expected_rows = _load_ledger_with_sha(ledger_path)
    except (ContractError, OSError, duckdb.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        print(f"[official-candidate] LEDGER_INVALID (DB NOT written): {error}", flush=True)
        return finish(2, "LEDGER_INVALID", error=error)
    result["timings"]["ledger_load_seconds"] = round(time.perf_counter() - t_load, 2)
    result.update(_ledger_report_fields(facts))

    summary_path, summary_explicit = _resolve_summary(args, ledger_path)
    summary_input = {"kind": "ledger_only", "path": None, "sha256": None}
    if summary_explicit and summary_path is None:
        error = f"--manifest file not found: {Path(args.manifest).expanduser().resolve()}"
        print(f"[official-candidate] MANIFEST_INVALID (DB NOT written): {error}", flush=True)
        return finish(2, "MANIFEST_INVALID", error=error)
    if summary_path is not None:
        try:
            summary, summary_sha = _load_summary_with_sha(summary_path)
            _validate_summary(summary, facts)
        except (ContractError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            print(f"[official-candidate] MANIFEST_INVALID (DB NOT written): {error}", flush=True)
            return finish(2, "MANIFEST_INVALID", error=error)
        summary_input = {"kind": "summary_file", "path": str(summary_path), "sha256": summary_sha}
    result["manifest_input"] = summary_input

    print(
        f"[official-candidate] ledger={ledger_path} rows={facts['ledger_rows']} "
        f"stocks={facts['coverage']['stocks_total']} sha256={facts['ledger_sha256']} "
        f"extractor={facts['extractor_version']} manifest_input={summary_input['kind']}",
        flush=True,
    )

    if any_write_lock_active(db_path):
        error = "another write lock is already active on the formal DB"
        print(f"[official-candidate] LOCKED (DB NOT written): {error}", flush=True)
        return finish(4, "LOCKED", error=error)

    try:
        with exclusive_update(db_path):
            result["write_lease_held"] = True
            code = _import_under_lease(
                args, db_path, facts, expected_rows, summary_path, summary_input, result
            )
    except UpdateLockError as exc:
        error = f"could not acquire exclusive_update write lease: {exc}"
        print(f"[official-candidate] LOCKED (DB NOT written): {error}", flush=True)
        result["write_lease_held"] = False
        return finish(4, "LOCKED", error=error)
    except Exception as exc:  # noqa: BLE001 - unexpected failure: report without hiding it
        error = f"{type(exc).__name__}: {exc}"
        print(
            f"[official-candidate] FAIL (unexpected; backup state: {result.get('made_backup')}): "
            f"{error}",
            flush=True,
        )
        result["write_lease_held"] = False
        return finish(1, "FAIL", error=error)

    result["write_lease_held"] = False
    result["total_seconds"] = round(time.time() - started, 2)
    if result.get("status") == "IMPORTED":
        backup_path = (result.get("backup") or {}).get("backup_path")
        print(
            "IMPORT PASS: official_financial_candidate + official_financial_candidate_manifest "
            "in backtest schema; candidate ONLY (certified_rows=0, C3 not done; "
            "backtest.official_financial NOT created); pre-existing backtest objects + main "
            "unchanged; "
            f"backup sha256={(result.get('backup') or {}).get('sha256_before_write')} "
            f"path={backup_path}",
            flush=True,
        )
        print(
            "NOT FOR CERTIFIED USE: C4 loader must not read the candidate table; this is not "
            "C4/PIT certification and not a full-market claim.",
            flush=True,
        )
    _write_report(args.report, result)
    return code


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Import the FY2024 official-financial extraction ledger into formal DuckDB "
            "backtest.official_financial_candidate (+ official_financial_candidate_manifest); "
            "CANDIDATE ONLY (certified=false for all rows; never creates official_financial); "
            "idempotent, mandatory pre-write backup, exclusive write lease, strict read-only verify."
        )
    )
    parser.add_argument(
        "--ledger",
        default=None,
        help=(
            "ledger parquet (default: "
            ".planning/2026-12-29-full-completion/official-fin/ledger_2024_nonfin.parquet)"
        ),
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="DuckDB file (default: formal data/valuedashboard.duckdb shared across worktrees)",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help=(
            "optional Phase 2a summary JSON (default: sibling summary_<ledger stem>.json / "
            "summary_2024_nonfin.json when present; else computed from the ledger)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="read-only: inspect ledger + existing state, print the plan; no backup, no write, no lock",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help=(
            "read-only: verify candidate rows + manifest against the ledger and stored "
            "main/legacy fingerprints (strict; fails after other legitimate writes)"
        ),
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help=(
            "drop and rebuild ONLY backtest.official_financial_candidate + "
            "backtest.official_financial_candidate_manifest (never main, never other backtest "
            "objects, never official_financial; mandatory pre-write backup applies)"
        ),
    )
    parser.add_argument(
        "--backup-path",
        default=None,
        help="explicit pre-write backup path; reused only if its sha256 equals the current DB",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help=(
            "backup directory when --backup-path is omitted (default: <db dir>/backup_accept; "
            "files named <stem>.PRE-OFFICIAL-CANDIDATE-<UTCstamp>.duckdb)"
        ),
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
