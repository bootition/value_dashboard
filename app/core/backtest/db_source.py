"""Read-only DuckDB adapter: formal ``backtest`` schema → ``StagingData`` (D2).

``from_backtest_db`` reads the isolated ``backtest`` schema of the formal
``data/valuedashboard.duckdb`` (11 data tables + ``backtest.dataset_manifest``)
through ``duckdb.connect(db_path, read_only=True)``.  It applies the *same*
code/date filters as ``from_backtest_staging`` (``staging.py``) with SQL pushdown,
fetches only the columns the staging loader consumes, closes the connection,
and hands the DataFrames to ``StagingData`` so validation, ordering, snapshot
hash and every engine/guard rule stay in one place.  It never writes the DB and
never exports the schema to parquet.

Source provenance (``source_manifest``)
---------------------------------------
The manifest is read from ``backtest.dataset_manifest`` and validated:

- ``schema_version`` must be ``backtest-schema-v1``; ``builder`` / ``imported_at``
  / ``source_staging_dir`` / ``source_staging_name`` are recorded.
- ``source_table_sha256_json`` and ``row_counts_json`` must cover all 11 tables.
- ``source_manifest_json`` is the staging-level audit manifest (same shape as
  ``from_backtest_staging``'s ``source_manifest``): ``actions_official_overlay``,
  ``terminal_settlements`` and ``annual_metric_supplement_file`` are preserved
  verbatim so ``event_study.py`` can emit the overlay / terminal audit blocks.
- ``import_verification_json`` is the import-time verification evidence actually
  recorded by ``scripts/import_backtest_db.py``.  ``hash_verified`` in the
  returned manifest is copied from that evidence (stage=``import``); the reader
  does NOT claim to re-hash DB tables.  On read it only re-checks what it can
  cheaply and truthfully: schema/table presence, actual ``COUNT(*)`` per table
  against ``row_counts_json``, and presence of the columns consumed.
- ``old_tables_fingerprint_json`` is summarized (digest/counts; the import-time
  verification flag ``old_tables_unchanged`` is preserved, not re-derived).

Data semantics mirror ``from_backtest_staging`` / ``StagingData``:
- prices / actions / shares / benchmark are filtered by the same date window
  (actions by ``event_date``; shares only by ``date_to``; benchmark from
  ``date_from - 10 days``), securities / terminals / industry / financial /
  annual supplement by ``stock_codes`` only;
- only ``backtest.benchmark`` is consumed (``benchmark_price`` and
  ``benchmark_proxy`` are validated for presence/counts, like the non-consumed
  parquet tables in staging);
- ``annual_metric_supplement`` is auto-included and run through the exact
  ``StagingData`` row-cleaning/filter path via ``annual_supplement_df``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from app.core.backtest.contracts import BacktestError, DataContractError, as_date
from app.core.backtest.staging import StagingData

SCHEMA = "backtest"
MANIFEST_TABLE = "dataset_manifest"
EXPECTED_SCHEMA_VERSION = "backtest-schema-v1"

EXPECTED_TABLES: tuple[str, ...] = (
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
    "import_verification_json",
)

IMPORT_VERIFICATION_FLAGS: tuple[str, ...] = (
    "hash_verified",
    "source_sha256_match",
    "row_count_match",
    "schema_match",
    "old_tables_unchanged",
    "actions_overlay_hash_verified",
    "terminal_settlements_counts_verified",
)

#: Columns consumed by ``StagingData`` per table (selected when present in the
#: DB table; unused columns such as ``cninfo_*`` flags are skipped to keep
#: memory down).  ``annual_metric_supplement`` is selected in full because its
#: records are hashed verbatim into the snapshot.
_DESIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "prices": (
        "stock_code", "date", "open", "high", "low", "close", "preclose", "pre_close",
        "volume", "amount", "turnover", "adjustflag", "tradestatus", "is_st",
        "status_known", "status_source", "up_limit", "down_limit",
    ),
    "securities": (
        "stock_code", "name", "bs_name", "exchange", "board", "listing_date", "ipo_date",
        "db_listing_date", "out_date", "delisting_date",
    ),
    "actions": (
        "stock_code", "event_date", "cash_per_share", "bonus_per_share",
        "transfer_per_share", "rights_ratio", "rights_price", "share_event_class", "status",
        "flags", "xdxr_fenhong", "xdxr_songzhuangu", "announcement_date",
    ),
    "terminals": (
        "stock_code", "settlement_status", "settlement_type", "offer_price", "swap_ratio",
        "successor_price", "cash_per_old_share", "successor_code",
    ),
    "industry": (
        "stock_code", "taxonomy", "taxonomy_version", "level1_code", "level1_name",
        "level2_code", "level2_name", "report_date", "available_at", "certified", "source",
        "disclosure_source", "availability_basis", "statutory_deadline",
        "statutory_deadline_date", "actual_announcement_at", "actual_announcement",
        "announcement_at", "actual_frd_at", "announcement_evidence_ref",
        "actual_announcement_ref", "evidence_ref", "effective_from", "effective_to",
        "membership_kind", "available_at_precision",
    ),
    "shares": (
        "stock_code", "effective_date", "total_shares", "available_at", "source",
    ),
    "financial": (
        "stock_code", "statement", "report_date", "field_name", "value", "available_at",
        "version_key", "announcement_id", "revision_kind", "certified", "unit",
        "version_order", "period_end", "observation_kind", "usable_pit_candidate",
        "period_report_flag", "first_disclosure_status", "review_status",
        "ambiguous_same_day", "quarantine_reason", "quarantine",
        # Guard (T1) consumes the CNINFO report-period mismatch flag; pass it
        # through the same DataFrame path as the parquet staging loader.
        "cninfo_report_period_mismatch",
    ),
    "benchmark": (
        "index_code", "trade_date", "open", "close", "is_total_return", "source", "name",
    ),
}

#: Columns that must exist in the DB schema (mirrors the staging required sets).
_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "prices": ("stock_code", "date", "open", "high", "low", "close"),
    "securities": ("stock_code",),
    "actions": ("stock_code", "event_date"),
    "terminals": ("stock_code", "settlement_status"),
    "industry": ("stock_code", "taxonomy", "report_date", "available_at", "level1_code"),
    "financial": (
        "stock_code", "statement", "report_date", "field_name", "value", "available_at",
        "observation_kind", "usable_pit_candidate", "period_report_flag", "review_status",
        "ambiguous_same_day", "quarantine_reason", "first_disclosure_status",
    ),
    "shares": ("stock_code", "effective_date", "total_shares", "available_at"),
    "benchmark": ("index_code", "trade_date", "close"),
    "annual_metric_supplement": ("stock_code", "target_year", "available_at"),
}


# ── small validation helpers ─────────────────────────────────────────────


def _hex64(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value.lower())
    )


def _sha256_json(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _manifest_text(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if value is None:
        raise DataContractError(
            f"backtest.dataset_manifest is missing key {key!r}; run scripts/import_backtest_db.py"
        )
    text = str(value).strip()
    # Accept both a plain string and a JSON-encoded string.
    if text.startswith('"') and text.endswith('"'):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, str):
                text = parsed
        except json.JSONDecodeError:
            pass
    if not text:
        raise DataContractError(f"backtest.dataset_manifest[{key!r}] is empty")
    return text


def _manifest_json(raw: dict[str, Any], key: str) -> Any:
    value = raw.get(key)
    if value is None:
        raise DataContractError(
            f"backtest.dataset_manifest is missing key {key!r}; run scripts/import_backtest_db.py"
        )
    try:
        return json.loads(str(value))
    except json.JSONDecodeError as exc:
        raise DataContractError(
            f"backtest.dataset_manifest[{key!r}] is not valid JSON: {exc}"
        ) from exc


def _manifest_object(raw: dict[str, Any], key: str) -> dict[str, Any]:
    value = _manifest_json(raw, key)
    if not isinstance(value, dict):
        raise DataContractError(
            f"backtest.dataset_manifest[{key!r}] must be a JSON object; got {type(value).__name__}"
        )
    return value


def _schema_tables(con: duckdb.DuckDBPyConnection) -> set[str]:
    rows = con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = ?", [SCHEMA]
    ).fetchall()
    return {str(r[0]) for r in rows}


def _schema_exists(con: duckdb.DuckDBPyConnection) -> bool:
    row = con.execute(
        "SELECT 1 FROM information_schema.schemata WHERE schema_name = ? LIMIT 1", [SCHEMA]
    ).fetchone()
    return row is not None


def _column_info(
    con: duckdb.DuckDBPyConnection, table: str
) -> tuple[list[str], dict[str, str]]:
    rows = con.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
        [SCHEMA, table],
    ).fetchall()
    names = [str(r[0]) for r in rows]
    types = {str(r[0]): str(r[1]) for r in rows}
    return names, types


# ── manifest load & validation ───────────────────────────────────────────


def _validate_manifest(raw: dict[str, Any], db_file: Path) -> dict[str, Any]:
    missing = [k for k in REQUIRED_MANIFEST_KEYS if k not in raw]
    if missing:
        raise DataContractError(
            f"backtest.dataset_manifest in {db_file} is missing required keys {missing}; "
            "import incomplete or wrong manifest layout (run scripts/import_backtest_db.py)"
        )

    schema_version = _manifest_text(raw, "schema_version")
    if schema_version != EXPECTED_SCHEMA_VERSION:
        raise DataContractError(
            f"unsupported backtest schema_version {schema_version!r} in {db_file}; "
            f"expected {EXPECTED_SCHEMA_VERSION!r}"
        )

    row_counts = _manifest_object(raw, "row_counts_json")
    missing_counts = [t for t in EXPECTED_TABLES if t not in row_counts]
    if missing_counts:
        raise DataContractError(f"row_counts_json is missing tables {missing_counts}")
    clean_counts: dict[str, int] = {}
    for table in EXPECTED_TABLES:
        value = row_counts[table]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DataContractError(
                f"row_counts_json[{table!r}] must be a non-negative integer; got {value!r}"
            )
        clean_counts[table] = int(value)

    table_shas = _manifest_object(raw, "source_table_sha256_json")
    missing_shas = [t for t in EXPECTED_TABLES if t not in table_shas]
    if missing_shas:
        raise DataContractError(f"source_table_sha256_json is missing tables {missing_shas}")
    clean_shas: dict[str, str] = {}
    for table in EXPECTED_TABLES:
        value = table_shas[table]
        if not _hex64(value):
            raise DataContractError(
                f"source_table_sha256_json[{table!r}] is not a sha256 hex digest: {value!r}"
            )
        clean_shas[table] = str(value)

    staging_manifest = _manifest_object(raw, "source_manifest_json")
    for audit_key in ("actions_official_overlay", "terminal_settlements"):
        audit = staging_manifest.get(audit_key)
        if not isinstance(audit, dict) or not audit:
            raise DataContractError(
                f"source_manifest_json is missing staging audit block {audit_key!r}; "
                "overlay/terminal provenance must be preserved for event_study audit"
            )
    overlay = staging_manifest["actions_official_overlay"]
    if overlay.get("hash_verified") is not True:
        raise DataContractError(
            "source_manifest_json.actions_official_overlay.hash_verified is not true; "
            "staging overlay was not verified"
        )
    terminal = staging_manifest["terminal_settlements"]
    if terminal.get("hash_verified") is not True or terminal.get("counts_verified") is not True:
        raise DataContractError(
            "source_manifest_json.terminal_settlements is not verified "
            "(hash_verified/counts_verified must both be true)"
        )
    annual_file = staging_manifest.get("annual_metric_supplement_file")
    if not isinstance(annual_file, dict) or not annual_file.get("sha256"):
        raise DataContractError(
            "source_manifest_json is missing annual_metric_supplement_file with sha256; "
            "annual supplement provenance cannot be traced"
        )
    if str(annual_file.get("sha256")) != clean_shas["annual_metric_supplement"]:
        raise DataContractError(
            "source_manifest_json.annual_metric_supplement_file.sha256 != "
            f"source_table_sha256_json['annual_metric_supplement'] "
            f"({annual_file.get('sha256')!r} vs {clean_shas['annual_metric_supplement']!r})"
        )

    verification = _manifest_object(raw, "import_verification_json")
    not_confirmed = [flag for flag in IMPORT_VERIFICATION_FLAGS if verification.get(flag) is not True]
    if not_confirmed:
        raise DataContractError(
            "import_verification_json does not confirm "
            f"{not_confirmed}; refusing to consume unverified backtest tables "
            "(re-run scripts/import_backtest_db.py --verify-only)"
        )
    verified_at = verification.get("verified_at")
    if not isinstance(verified_at, str) or not verified_at.strip():
        raise DataContractError("import_verification_json.verified_at is missing/empty")
    per_table = verification.get("per_table")
    if not isinstance(per_table, dict):
        raise DataContractError("import_verification_json.per_table must be an object")
    for table in EXPECTED_TABLES:
        entry = per_table.get(table)
        if not isinstance(entry, dict) or entry.get("match") is not True:
            raise DataContractError(
                f"import_verification_json.per_table[{table!r}] missing or match != true; "
                "table was not verified at import"
            )
        for field in ("parquet_rows", "db_rows"):
            if field in entry and entry[field] != clean_counts[table]:
                raise DataContractError(
                    f"import_verification_json.per_table[{table!r}].{field}="
                    f"{entry[field]!r} != row_counts_json {clean_counts[table]}"
                )

    old_fingerprint = _manifest_object(raw, "old_tables_fingerprint_json")

    table_schemas: dict[str, Any] | None = None
    if "table_schemas_json" in raw:
        table_schemas = _manifest_object(raw, "table_schemas_json")
    db_table_fingerprint: dict[str, Any] | None = None
    if "db_table_fingerprint_json" in raw:
        db_table_fingerprint = _manifest_object(raw, "db_table_fingerprint_json")
    source_build_summary: dict[str, Any] | None = None
    if "source_build_summary_json" in raw:
        source_build_summary = _manifest_object(raw, "source_build_summary_json")

    return {
        "schema_version": schema_version,
        "builder": _manifest_text(raw, "builder"),
        "imported_at": _manifest_text(raw, "imported_at"),
        "source_staging_dir": _manifest_text(raw, "source_staging_dir"),
        "source_staging_name": _manifest_text(raw, "source_staging_name"),
        "row_counts": clean_counts,
        "source_table_sha256": clean_shas,
        "source_manifest": staging_manifest,
        "old_tables_fingerprint": old_fingerprint,
        "import_verification": verification,
        "table_schemas": table_schemas,
        "db_table_fingerprint": db_table_fingerprint,
        "source_build_summary": source_build_summary,
    }


def _read_manifest(con: duckdb.DuckDBPyConnection, db_file: Path) -> dict[str, Any]:
    if not _schema_exists(con):
        raise DataContractError(
            f"backtest schema not found in {db_file}; run scripts/import_backtest_db.py first"
        )
    tables = _schema_tables(con)
    if MANIFEST_TABLE not in tables:
        raise DataContractError(
            f"backtest.{MANIFEST_TABLE} not found in {db_file}; manifest missing "
            "(import incomplete or wrong layout)"
        )
    rows = con.execute(
        f'SELECT key, value FROM backtest."{MANIFEST_TABLE}" ORDER BY key'
    ).fetchall()
    raw: dict[str, Any] = {}
    for key, value in rows:
        name = str(key).strip()
        if name in raw:
            raise DataContractError(
                f"backtest.{MANIFEST_TABLE} has duplicate key {name!r}; manifest is malformed"
            )
        raw[name] = value
    if not raw:
        raise DataContractError(f"backtest.{MANIFEST_TABLE} is empty in {db_file}")
    return _validate_manifest(raw, db_file)


# ── live DB checks + frame fetch ─────────────────────────────────────────


def _verify_live_tables(con: duckdb.DuckDBPyConnection, manifest: dict[str, Any]) -> dict[str, Any]:
    tables = _schema_tables(con)
    missing_tables = [t for t in EXPECTED_TABLES if t not in tables]
    if missing_tables:
        raise DataContractError(
            f"backtest schema is missing tables {missing_tables}; run scripts/import_backtest_db.py"
        )
    row_counts = manifest["row_counts"]
    for table in EXPECTED_TABLES:
        actual = int(con.execute(f'SELECT COUNT(*) FROM backtest."{table}"').fetchone()[0])
        expected = int(row_counts[table])
        if actual != expected:
            raise DataContractError(
                f"backtest.{table} has {actual} rows but manifest row_counts_json says {expected}; "
                "import incomplete or DB content changed (run scripts/import_backtest_db.py --verify-only)"
            )
    columns: dict[str, list[str]] = {}
    column_types: dict[str, dict[str, str]] = {}
    for table in EXPECTED_TABLES:
        names, types = _column_info(con, table)
        columns[table] = names
        column_types[table] = types
        missing_cols = [c for c in _REQUIRED_COLUMNS.get(table, ()) if c not in names]
        if missing_cols:
            raise DataContractError(
                f"backtest.{table} lacks required columns {missing_cols}; available={names}"
            )
    return {"columns": columns, "column_types": column_types}


def _select_columns(table: str, actual: list[str]) -> list[str]:
    if table == "annual_metric_supplement":
        return list(actual)
    return [c for c in _DESIRED_COLUMNS[table] if c in actual]


def _read_table(
    con: duckdb.DuckDBPyConnection,
    table: str,
    columns: list[str],
    *,
    where: list[str] | None = None,
    params: list[Any] | None = None,
) -> pd.DataFrame:
    quoted = ", ".join('"' + c.replace('"', '""') + '"' for c in columns)
    sql = f'SELECT {quoted} FROM backtest."{table}"'
    if where:
        sql += " WHERE " + " AND ".join(where)
    return con.execute(sql, list(params or [])).fetchdf()


def _fetch_frames(
    con: duckdb.DuckDBPyConnection,
    live: dict[str, Any],
    *,
    codes_filter: list[str] | None,
    d_from: dt.date | None,
    d_to: dt.date | None,
    benchmark_id: str | None,
) -> dict[str, pd.DataFrame]:
    columns = live["columns"]
    column_types = live["column_types"]
    frames: dict[str, pd.DataFrame] = {}

    def code_where(table: str) -> tuple[list[str], list[Any]]:
        if codes_filter is None:
            return [], []
        return ['list_contains(?, "stock_code")'], [codes_filter]

    # Small tables first; prices/financial last to keep peak memory flat.
    for table in ("securities", "terminals", "industry", "shares", "actions"):
        where, params = code_where(table)
        if table == "actions":
            if d_from is not None:
                where.append('"event_date" >= ?')
                params.append(d_from)
            if d_to is not None:
                where.append('"event_date" <= ?')
                params.append(d_to)
        elif table == "shares":
            if d_to is not None:
                where.append('"effective_date" <= ?')
                params.append(d_to)
        frames[table] = _read_table(
            con, table, _select_columns(table, columns[table]), where=where, params=params
        )

    # benchmark is NOT filtered by stock codes (same as staging): date window
    # only, expanded 10 days before date_from; benchmark_id selects the index.
    bench_where: list[str] = []
    bench_params: list[Any] = []
    if benchmark_id is not None:
        bench_where.append('"index_code" = ?')
        bench_params.append(benchmark_id)
    if d_from is not None:
        bench_where.append('"trade_date" >= ?')
        bench_params.append(d_from - dt.timedelta(days=10))
    if d_to is not None:
        bench_where.append('"trade_date" <= ?')
        bench_params.append(d_to)
    frames["benchmark"] = _read_table(
        con,
        "benchmark",
        _select_columns("benchmark", columns["benchmark"]),
        where=bench_where,
        params=bench_params,
    )

    # Annual supplement: selected in full; DATE-only columns are normalised to
    # Python ``date`` before the shared StagingData row cleaner so isoformat()
    # matches the parquet path ("YYYY-MM-DD", not a midnight timestamp).
    supp_cols = _select_columns("annual_metric_supplement", columns["annual_metric_supplement"])
    where, params = code_where("annual_metric_supplement")
    supp = _read_table(con, "annual_metric_supplement", supp_cols, where=where, params=params)
    date_only_cols = {c for c, t in column_types["annual_metric_supplement"].items() if t == "DATE"}
    date_only_cols.update({"report_date", "pub_date"})
    for col in sorted(date_only_cols & set(supp.columns)):
        supp[col] = supp[col].map(
            lambda v: v.date() if isinstance(v, dt.datetime) and not pd.isna(v) else v
        )
    frames["annual_metric_supplement"] = supp

    where, params = code_where("prices")
    if d_from is not None:
        where.append('"date" >= ?')
        params.append(d_from)
    if d_to is not None:
        where.append('"date" <= ?')
        params.append(d_to)
    frames["prices"] = _read_table(
        con, "prices", _select_columns("prices", columns["prices"]), where=where, params=params
    )

    where, params = code_where("financial")
    frames["financial"] = _read_table(
        con,
        "financial",
        _select_columns("financial", columns["financial"]),
        where=where,
        params=params,
    )
    return frames


def _load_db_payload(
    db_file: Path,
    *,
    stock_codes: Iterable[str] | None,
    date_from: dt.date | str | None,
    date_to: dt.date | str | None,
    benchmark_id: str | None,
) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    codes_filter: list[str] | None = None
    if stock_codes is not None:
        codes_filter = sorted({str(c).strip() for c in stock_codes})
    d_from = as_date(date_from) if date_from is not None else None
    d_to = as_date(date_to) if date_to is not None else None
    try:
        con = duckdb.connect(str(db_file), read_only=True)
    except duckdb.Error as exc:
        raise DataContractError(
            f"cannot open backtest DB {db_file} in read_only mode: {exc}"
        ) from exc
    try:
        manifest = _read_manifest(con, db_file)
        live = _verify_live_tables(con, manifest)
        frames = _fetch_frames(
            con,
            live,
            codes_filter=codes_filter,
            d_from=d_from,
            d_to=d_to,
            benchmark_id=benchmark_id,
        )
    except duckdb.Error as exc:
        raise DataContractError(
            f"error reading backtest schema from {db_file}: {exc}"
        ) from exc
    finally:
        con.close()
    return manifest, frames


def _build_source_manifest(db_file: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    staging_manifest = dict(manifest["source_manifest"])
    old_fp = manifest["old_tables_fingerprint"]
    verification = manifest["import_verification"]
    source_manifest: dict[str, Any] = dict(staging_manifest)
    source_manifest.update({
        # Layout override: the staging audit blocks stay verbatim, the read
        # layout / DB metadata identify where the records actually came from.
        "layout": "backtest-duckdb",
        "staging_source_layout": staging_manifest.get("layout"),
        "db_path": str(db_file),
        "schema": SCHEMA,
        "schema_version": manifest["schema_version"],
        "builder": manifest["builder"],
        "imported_at": manifest["imported_at"],
        "source_staging_dir": manifest["source_staging_dir"],
        "source_staging_name": manifest["source_staging_name"],
        "tables": {
            table: {
                "row_count": manifest["row_counts"][table],
                "source_parquet_sha256": manifest["source_table_sha256"][table],
            }
            for table in EXPECTED_TABLES
        },
        # Import-time verification evidence copied verbatim; the reader itself
        # does NOT re-hash source parquet or DB tables.
        "hash_verified": verification.get("hash_verified") is True,
        "hash_verification_stage": "import",
        "hash_verified_at": verification.get("verified_at"),
        "import_verification": verification,
        "old_tables_fingerprint": {
            "schema": old_fp.get("schema"),
            "catalog": old_fp.get("catalog"),
            "captured_at": old_fp.get("captured_at"),
            "object_count": old_fp.get("object_count"),
            "base_table_count": old_fp.get("base_table_count"),
            "view_count": old_fp.get("view_count"),
            "fingerprint_sha256": old_fp.get("fingerprint_sha256"),
            "unchanged_at_import": verification.get("old_tables_unchanged") is True,
        },
        "read_time_verification": {
            "performed_by": "app.core.backtest.db_source.from_backtest_db",
            "checked_at_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "schema_present": True,
            "tables_present": True,
            "manifest_row_counts_match_db": True,
            "required_columns_present": True,
            "row_counts_rechecked_at_read": True,
            "table_hashes_recomputed_at_read": False,
        },
    })
    if manifest.get("table_schemas") is not None:
        source_manifest["table_schemas_sha256"] = _sha256_json(manifest["table_schemas"])
    if manifest.get("db_table_fingerprint") is not None:
        source_manifest["db_table_fingerprint_sha256"] = _sha256_json(
            manifest["db_table_fingerprint"]
        )
    if manifest.get("source_build_summary") is not None:
        source_manifest["source_build_summary"] = manifest["source_build_summary"]
    return source_manifest


class DbBacktestData(StagingData):
    """``StagingData`` whose records were read from DuckDB ``backtest`` schema."""

    def staging_manifest(self) -> dict[str, Any]:
        manifest = {
            "kind": "backtest_duckdb",
            "warnings": list(self.staging_warnings),
            "sources": dict(self.staging_sources),
            "snapshot": self.snapshot_manifest(),
        }
        if self.annual_supplement_source.get("present"):
            manifest["annual_metric_supplement"] = dict(self.annual_supplement_source)
        return manifest


def from_backtest_db(
    db_path: str | Path,
    *,
    stock_codes: Iterable[str] | None = None,
    date_from: dt.date | str | None = None,
    date_to: dt.date | str | None = None,
    benchmark_id: str | None = "000300",
    benchmark_is_total_return: bool = False,
    derive_limits: bool = True,
    certify_industry: bool = False,
) -> StagingData:
    """Read ``backtest.*`` from ``db_path`` (read-only) and build ``StagingData``.

    Filter/semantics are equivalent to :func:`from_backtest_staging` with the
    same ``stock_codes`` / ``date_from`` / ``date_to`` / ``benchmark_id``.
    Missing DB → :class:`BacktestError`; missing schema/manifest/tables or a
    malformed/unverified manifest → :class:`DataContractError` (both subclass
    ``BacktestError``, so the CLI maps them to exit code 2).
    """
    db_file = Path(db_path).expanduser()
    if not db_file.exists() or not db_file.is_file():
        raise BacktestError(f"backtest DB not found: {db_file}")
    db_file = db_file.resolve()

    # Materialise the code iterable once (it may be a generator) and reuse it
    # for both SQL filtering and the StagingData subset warning/second filter.
    codes_list: list[str] | None = None
    if stock_codes is not None:
        codes_list = sorted({str(c).strip() for c in stock_codes})
    manifest, frames = _load_db_payload(
        db_file,
        stock_codes=codes_list,
        date_from=date_from,
        date_to=date_to,
        benchmark_id=benchmark_id,
    )
    source_manifest = _build_source_manifest(db_file, manifest)

    d_from = as_date(date_from) if date_from is not None else None
    d_to = as_date(date_to) if date_to is not None else None

    annual_df = frames["annual_metric_supplement"]
    annual_file = manifest["source_manifest"].get("annual_metric_supplement_file") or {}
    annual_source = {
        # Keep the staging-compatible lineage label (source parquet name + its
        # import-time sha) so the run audit / snapshot manifest is identical to
        # the parquet path for the same data; DB-table provenance is carried by
        # the extra keys below and by source_manifest (stats + tables).
        "file": annual_file.get("path") or "annual_metric_supplement.parquet",
        "sha256": manifest["source_table_sha256"]["annual_metric_supplement"],
        "sha256_basis": (
            "import-time sha256 of the source annual_metric_supplement.parquet "
            "(source_table_sha256_json); DB table content checked at import "
            "via db_table_fingerprint_json"
        ),
        "source_file": annual_file.get("path"),
        "origin": "backtest-duckdb",
        "db_table": "backtest.annual_metric_supplement",
        "verified_at_import": manifest["import_verification"].get("hash_verified") is True,
    }

    data = DbBacktestData(
        prices_df=frames["prices"],
        securities_df=frames["securities"],
        actions_df=frames["actions"],
        terminals_df=frames["terminals"],
        industry_df=frames["industry"],
        financial_df=frames["financial"],
        shares_df=frames["shares"],
        benchmark_df=frames["benchmark"],
        annual_supplement_df=annual_df,
        annual_supplement_source=annual_source,
        benchmark_id=benchmark_id,
        benchmark_is_total_return=benchmark_is_total_return,
        derive_limits=derive_limits,
        certify_industry=certify_industry,
        source_manifest=source_manifest,
        stock_codes=codes_list,
        date_from=d_from,
        date_to=d_to,
    )
    return data
