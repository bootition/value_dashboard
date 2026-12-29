"""F (2026-12-29): import the industry panel history artifact into formal DuckDB.

What this does
--------------
Imports a validated ``industry_history_v1`` research artifact (default
``.planning/2026-12-29-full-completion/industry/industry_history_asof.json``) into two
new tables in the isolated ``backtest`` schema of the formal DuckDB:

* ``backtest.industry_panel_history`` -- one row per artifact cell (target year x
  industry x metric; the 25-metric x 7-year x 19-industry build is 3,325 rows):
  artifact identity, year/as-of/taxonomy/mode, industry identity + member counts,
  metric cell (``value`` double, ``unit``, ``n_effective``/``n_total``, ``null_reason``,
  ``status``), formula/run provenance, ``trust_level`` and ``imported_at``.
  ``value`` is NULL when the artifact cell is null and the artifact's non-empty
  ``null_reason`` is stored verbatim -- never 0-filled.
* ``backtest.industry_panel_manifest`` -- key/value metadata rows for the current
  artifact snapshot (artifact id/sha256/path/generated_at, trust, scope, full catalog,
  not_covered/limitations, provenance/run_artifacts/coverage, year-level run metadata,
  per-cell row fingerprint, the pre-import ``main`` object fingerprint, fingerprints
  of every pre-existing legacy backtest object, import verification flags and
  ``artifact_history_json``).

Why a separate key/value manifest table: it follows the existing
``backtest.dataset_manifest`` precedent (readable rows, one key per auditable fact),
keeps the 3,325 cell table narrow and queryable, and lets ``--verify-only`` recompute
every check from the artifact + manifest without the staging parquet set.

Ownership / non-interference
----------------------------
* Never touches ``main`` or any other schema; only creates/inserts these two tables
  (creating the ``backtest`` schema if absent, as the base importer does).
* Legacy backtest objects (the base importer's 11 tables + ``dataset_manifest``) and
  all ``main`` objects are fingerprinted before and after the write and must stay
  identical (row count + content hash + type per object). ``--verify-only`` and the
  idempotent check compare the current state against the stored import-time
  fingerprints; extra objects in ``backtest`` are tolerated and reported.
* ``--replace`` drops ONLY ``backtest.industry_panel_history`` and
  ``backtest.industry_panel_manifest`` (and refuses if either is not a base table);
  it never drops other backtest objects. NOTE: ``scripts/import_backtest_db.py
  --replace`` is a different tool and drops EVERY object in the ``backtest`` schema
  (including this importer's two tables). Do not run that importer's ``--replace``
  while these tables must survive; re-run this importer afterwards if it is ever used.

Artifact version policy
-----------------------
The cells table holds exactly ONE current artifact snapshot (single source of truth
for "what is in the DB now"). The same artifact (same artifact id + sha256) is an
idempotent no-op: the second normal run verifies and skips without backup or rewrite.
A DIFFERENT artifact while tables exist is a state conflict (exit 3) until
``--replace`` is passed; ``--replace`` rebuilds the two owned tables with the new
artifact and appends the new artifact identity to ``artifact_history_json``
(previous artifact ids/shas/imported_at are retained in the manifest; previous cell
rows are not). ``imported_at`` is refreshed on a rebuild, which is also the way to
refresh the strict main/legacy fingerprint baseline after legitimate writes by other
tools (strict verify will fail once main or legacy backtest changes; see below).

Safety contract
---------------
* Write mode validates the artifact first (via ``scripts.industry_screen.load_artifact``
  / its ``validate_artifact`` trust boundary -- research_approximate only), then takes
  the cross-session write lease ``exclusive_update`` for the whole backup + fingerprint
  + write + post-verify window. If another write lock is active, exit 4 without write.
* A pre-write full-DB backup is mandatory before any DB write: default path
  ``<db dir>/backup_accept/<db stem>.PRE-INDUSTRY-PANEL-<UTCstamp>.duckdb`` copied and
  sha256-verified against the pre-write DB via the base importer's ``_ensure_backup``
  (free space must be >= DB size + 256 MiB). An explicit ``--backup-path`` that
  already exists is reused only when its sha256 equals the current DB; otherwise it is
  refused (never overwritten). Auto-named backups are unique and freshly created.
  Backup / disk / lock failure -> exit 4, no DB write (no partial import).
* The write is one transaction (drop own tables only for --replace, create own tables,
  insert cells + manifest, in-transaction read-back verification comparing every cell
  with the artifact and checking main/legacy unchanged), then CHECKPOINT, then a
  read-only post-verify still under the lease. Any write failure rolls back (exit 1;
  backup stays intact).
* ``--verify-only`` is strictly read-only: manifest keys/content vs artifact,
  artifact sha vs manifest, row count = metrics x industries x years, no missing /
  extra / duplicate cells, exact cell-by-cell comparison (value incl. NULL and
  null_reason, plus every identity/provenance column), unified imported_at,
  table fingerprint, strict ``main`` object fingerprint and legacy backtest object
  fingerprints vs import-time baseline. It FAILS after legitimate later changes to
  main or legacy backtest objects; re-run this importer with ``--replace`` to refresh
  the baseline (backup mandatory).

Exit codes
----------
0 = OK (PASS / imported / idempotent skip / dry-run OK)
1 = verification failure (verify-only FAIL, post-verify FAIL, import rolled back)
2 = argument / artifact invalid or contract error / DB file missing (argparse = 2)
3 = state conflict (needs ``--replace``) or replace refused (unexpected object type)
4 = write lock held or backup/disk failure (nothing written)

Usage
-----
    uv run --locked python scripts/import_industry_panel_history.py --dry-run
    uv run --locked python scripts/import_industry_panel_history.py --verify-only
    uv run --locked python scripts/import_industry_panel_history.py
    uv run --locked python scripts/import_industry_panel_history.py --replace
    uv run --locked python scripts/import_industry_panel_history.py --artifact <json> \
        --db-path <duckdb> --backup-dir <dir> --report <json>

Only the Lead performs the formal-DB write (after artifact build + independent
review); this module itself contains no production side effects on import.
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
    _canonical,
    _collect_old_tables_fingerprint,
    _compare_object_fingerprints,
    _db_table_fingerprint,
    _ensure_backup,
    _human_bytes,
    _jdump,
    _now_iso,
    _q,
    _sha256_file,
    _sha256_json,
    _write_report,
    default_db_path,
)
from scripts.industry_screen import (  # noqa: E402
    ArtifactError,
    ScreenError,
    load_artifact,
)

PANEL_SCHEMA_VERSION = "industry_panel_history_v1"
PANEL_BUILDER = "scripts/import_industry_panel_history.py"
HISTORY_TABLE = "industry_panel_history"
PANEL_MANIFEST_TABLE = "industry_panel_manifest"
OWNED_OBJECTS: tuple[str, ...] = (HISTORY_TABLE, PANEL_MANIFEST_TABLE)
LEGACY_OBJECTS: tuple[str, ...] = tuple(EXPECTED_OBJECTS)
DEFAULT_BACKUP_PREFIX = "PRE-INDUSTRY-PANEL"
DEFAULT_ARTIFACT_REL = (".planning", "2026-12-29-full-completion", "industry", "industry_history_asof.json")

#: ``backtest.industry_panel_history`` columns, in order. ``imported_at`` is last.
HISTORY_VALUE_COLUMNS: tuple[str, ...] = (
    "artifact_id",
    "artifact_sha256",
    "generated_at",
    "target_year",
    "as_of",
    "taxonomy",
    "taxonomy_version",
    "mode",
    "industry_code",
    "industry_name",
    "n_stocks",
    "n_financial_valid",
    "n_price_valid",
    "metric",
    "value",
    "unit",
    "n_effective",
    "n_total",
    "null_reason",
    "status",
    "formula_version",
    "run_id",
    "trust_level",
)
HISTORY_COLUMNS: tuple[str, ...] = (*HISTORY_VALUE_COLUMNS, "imported_at")
HISTORY_COLUMN_TYPES: dict[str, str] = {
    "artifact_id": "VARCHAR",
    "artifact_sha256": "VARCHAR",
    "generated_at": "VARCHAR",
    "target_year": "INTEGER",
    "as_of": "DATE",
    "taxonomy": "VARCHAR",
    "taxonomy_version": "VARCHAR",
    "mode": "VARCHAR",
    "industry_code": "VARCHAR",
    "industry_name": "VARCHAR",
    "n_stocks": "INTEGER",
    "n_financial_valid": "INTEGER",
    "n_price_valid": "INTEGER",
    "metric": "VARCHAR",
    "value": "DOUBLE",
    "unit": "VARCHAR",
    "n_effective": "INTEGER",
    "n_total": "INTEGER",
    "null_reason": "VARCHAR",
    "status": "VARCHAR",
    "formula_version": "VARCHAR",
    "run_id": "VARCHAR",
    "trust_level": "VARCHAR",
    "imported_at": "TIMESTAMP",
}
HISTORY_NOT_NULL_COLUMNS: tuple[str, ...] = (
    "artifact_id",
    "artifact_sha256",
    "generated_at",
    "target_year",
    "as_of",
    "taxonomy",
    "mode",
    "industry_code",
    "industry_name",
    "metric",
    "unit",
    "trust_level",
    "imported_at",
)
HISTORY_DDL = (
    f"CREATE TABLE backtest.{_q(HISTORY_TABLE)} ("
    + ", ".join(
        f"{_q(name)} {HISTORY_COLUMN_TYPES[name]}"
        + (" NOT NULL" if name in HISTORY_NOT_NULL_COLUMNS else "")
        for name in HISTORY_COLUMNS
    )
    + ")"
)
MANIFEST_DDL = f"CREATE TABLE backtest.{_q(PANEL_MANIFEST_TABLE)} (key VARCHAR, value VARCHAR)"

YEAR_META_KEYS: tuple[str, ...] = (
    "target_year",
    "as_of",
    "taxonomy",
    "taxonomy_versions",
    "mode",
    "backtest_eligible",
    "verdict",
    "reason_codes",
    "run_id",
    "engine_version",
    "formula_version",
    "config_hash",
    "snapshot_hash",
    "result_hash",
    "n_universe_listed_asof",
    "n_industry_unknown",
    "n_industries",
    "n_stocks_mapped",
    "run_artifact",
    "taxonomy_note",
    "panel_warnings",
)
ARTIFACT_META_KEYS: tuple[str, ...] = (
    "schema_version",
    "kind",
    "artifact_id",
    "generated_at",
    "trust",
    "scope",
    "metrics_catalog",
    "not_covered",
    "limitations",
    "provenance",
    "coverage",
)
MANIFEST_FIXED_KEYS: tuple[str, ...] = (
    "schema_version",
    "builder",
    "artifact_id",
    "artifact_sha256",
    "generated_at",
    "trust_level",
    "artifact_schema_version",
    "artifact_kind",
    "metric_count",
    "year_count",
    "cell_count",
    "industry_rows_total",
)
MANIFEST_SECTION_KEYS: tuple[str, ...] = (
    "trust_json",
    "scope_json",
    "metrics_catalog_json",
    "metric_names_json",
    "target_years_json",
    "n_industries_by_year_json",
    "not_covered_json",
    "limitations_json",
    "provenance_json",
    "run_artifacts_json",
    "coverage_json",
    "year_meta_json",
)
MANIFEST_EXTRA_KEYS: tuple[str, ...] = (
    "imported_at",
    "imported_at_db",
    "artifact_path",
    "artifact_meta_json",
    "artifact_meta_sha256",
    "artifact_history_json",
    "main_fingerprint_before_json",
    "legacy_backtest_objects_before_json",
    "table_fingerprint_json",
    "table_schema_json",
    "table_columns_json",
    "import_verification_json",
)
MANIFEST_REQUIRED_KEYS: tuple[str, ...] = (
    *MANIFEST_FIXED_KEYS,
    *MANIFEST_SECTION_KEYS,
    *MANIFEST_EXTRA_KEYS,
)


# --------------------------------------------------------------------------- #
# defaults / small helpers
# --------------------------------------------------------------------------- #
def default_artifact_path() -> Path:
    """New panel artifact: prefer this checkout, else the main checkout sharing data/."""
    rel = Path(*DEFAULT_ARTIFACT_REL)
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


def _resolve_db(args: argparse.Namespace) -> Path:
    return Path(args.db_path).expanduser().resolve() if args.db_path else default_db_path()


def _resolve_artifact(args: argparse.Namespace) -> Path:
    if args.artifact:
        return Path(args.artifact).expanduser().resolve()
    return default_artifact_path().resolve()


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


def _unique_panel_backup_path(db_path: Path, backup_dir: Path | None) -> Path:
    base = backup_dir if backup_dir is not None else db_path.parent / DEFAULT_BACKUP_DIRNAME
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    candidate = base / f"{db_path.stem}.{DEFAULT_BACKUP_PREFIX}-{stamp}.duckdb"
    index = 1
    while candidate.exists():
        candidate = base / f"{db_path.stem}.{DEFAULT_BACKUP_PREFIX}-{stamp}-{index}.duckdb"
        index += 1
    return candidate


# --------------------------------------------------------------------------- #
# artifact load / contract extraction
# --------------------------------------------------------------------------- #
def _load_artifact_with_sha(path: Path) -> tuple[dict[str, Any], str]:
    """Hash + validate via industry_screen.load_artifact; reject a changing file."""
    if not path.is_file():
        raise ArtifactError(f"artifact 不存在: {path}")
    try:
        sha_before = _sha256_file(path)
    except OSError as exc:
        raise ArtifactError(f"artifact 不可读: {path}: {type(exc).__name__}: {exc}") from exc
    artifact = load_artifact(path)
    try:
        sha_after = _sha256_file(path)
    except OSError as exc:
        raise ArtifactError(f"artifact 复读失败: {path}: {type(exc).__name__}: {exc}") from exc
    if sha_before != sha_after:
        raise ArtifactError(f"artifact 在读取/校验过程中被修改: {path} ({sha_before} -> {sha_after})")
    return artifact, sha_before


def _opt_str(value: Any, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ArtifactError(f"{what}={value!r} 不是字符串（允许 null 或字符串）")
    return value


def _opt_nonneg_int(value: Any, what: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ArtifactError(f"{what}={value!r} 不是非负整数（允许 null 或非负整数）")
    return value


def _extract_expected_rows(
    artifact: dict[str, Any], artifact_sha: str
) -> list[tuple[Any, ...]]:
    """Flatten validated artifact cells to rows in ``HISTORY_VALUE_COLUMNS`` order.

    ``validate_artifact`` already enforces schema/trust/cell status consistency. This
    function adds the importer-specific completeness contract: every catalog metric
    must be present in every industry row and no non-catalog metric may sneak in; the
    result is the exact expected DB content used for cell-by-cell verification.
    """
    artifact_id = artifact.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id:
        raise ArtifactError("artifact.artifact_id 缺失")
    generated_at = artifact.get("generated_at")
    if not isinstance(generated_at, str) or not generated_at.strip():
        raise ArtifactError("artifact.generated_at 缺失或不是非空字符串（导入需要可追溯生成时间）")
    catalog = artifact.get("metrics_catalog")
    if not isinstance(catalog, dict) or not catalog:
        raise ArtifactError("artifact.metrics_catalog 缺失或为空")
    metric_names = list(catalog.keys())
    trust = artifact.get("trust")
    trust_level = trust.get("level") if isinstance(trust, dict) else None
    if not isinstance(trust_level, str) or not trust_level:
        raise ArtifactError("artifact.trust.level 缺失（无法记录 trust_level）")
    rows: list[tuple[Any, ...]] = []
    for year_key in sorted(artifact["years"]):
        year = artifact["years"][year_key]
        target_year = year.get("target_year")
        if isinstance(target_year, bool) or not isinstance(target_year, int):
            raise ArtifactError(f"years[{year_key!r}].target_year={target_year!r} 不是整数")
        try:
            as_of = date.fromisoformat(str(year.get("as_of")))
        except (TypeError, ValueError) as exc:
            raise ArtifactError(f"years[{year_key!r}].as_of={year.get('as_of')!r} 不是 ISO 日期") from exc
        taxonomy = year.get("taxonomy")
        if not isinstance(taxonomy, str) or not taxonomy:
            raise ArtifactError(f"years[{year_key!r}].taxonomy 缺失")
        mode = year.get("mode")
        if mode not in ("L", "A"):
            raise ArtifactError(f"years[{year_key!r}].mode={mode!r} 非 L/A")
        run_id = _opt_str(year.get("run_id"), f"years[{year_key!r}].run_id")
        year_formula = _opt_str(year.get("formula_version"), f"years[{year_key!r}].formula_version")
        year_tax_versions = year.get("taxonomy_versions")
        fallback_tax_version: str | None = None
        if isinstance(year_tax_versions, list) and len(year_tax_versions) == 1:
            fallback_tax_version = _opt_str(
                year_tax_versions[0], f"years[{year_key!r}].taxonomy_versions[0]"
            )
        industries = year.get("industries")
        if not isinstance(industries, list) or not industries:
            raise ArtifactError(f"years[{year_key!r}].industries 缺失或为空")
        for index, row in enumerate(industries):
            where = f"years[{year_key!r}].industries[{index}]"
            if not isinstance(row, dict):
                raise ArtifactError(f"{where} 不是对象")
            code = row.get("industry_code")
            name = row.get("industry_name")
            if not isinstance(code, str) or not code.strip():
                raise ArtifactError(f"{where}.industry_code 缺失")
            if not isinstance(name, str) or not name.strip():
                raise ArtifactError(f"{where}.industry_name 缺失")
            if row.get("mode") is not None and row.get("mode") != mode:
                raise ArtifactError(f"{where}.mode={row.get('mode')!r} 与 year mode={mode!r} 不一致")
            taxonomy_version = _opt_str(row.get("taxonomy_version"), f"{where}.taxonomy_version")
            if taxonomy_version is None or not taxonomy_version.strip():
                taxonomy_version = fallback_tax_version
            row_formula = _opt_str(row.get("formula_version"), f"{where}.formula_version")
            n_stocks = _opt_nonneg_int(row.get("n_stocks"), f"{where}.n_stocks")
            n_financial_valid = _opt_nonneg_int(
                row.get("n_financial_valid"), f"{where}.n_financial_valid"
            )
            n_price_valid = _opt_nonneg_int(row.get("n_price_valid"), f"{where}.n_price_valid")
            metrics = row.get("metrics")
            if not isinstance(metrics, dict):
                raise ArtifactError(f"{where}.metrics 缺失或不是对象")
            extra_metrics = sorted(set(metrics) - set(metric_names))
            missing_metrics = sorted(set(metric_names) - set(metrics))
            if extra_metrics or missing_metrics:
                raise ArtifactError(
                    f"{where}.metrics 与 artifact.metrics_catalog 不一致: "
                    f"extra={extra_metrics} missing={missing_metrics}"
                )
            for metric in metric_names:
                cell = metrics[metric]
                cwhere = f"{where}.metrics.{metric}"
                if not isinstance(cell, dict):
                    raise ArtifactError(f"{cwhere} 不是对象")
                raw_value = cell.get("value")
                value: float | None
                if raw_value is None:
                    value = None
                else:
                    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
                        raise ArtifactError(f"{cwhere}.value={raw_value!r} 不是数值")
                    value = float(raw_value)
                unit = cell.get("unit")
                if not isinstance(unit, str) or not unit:
                    raise ArtifactError(f"{cwhere}.unit 缺失")
                null_reason = _opt_str(cell.get("null_reason"), f"{cwhere}.null_reason")
                status = _opt_str(cell.get("status"), f"{cwhere}.status")
                cell_formula = _opt_str(cell.get("formula_version"), f"{cwhere}.formula_version")
                formula_version = cell_formula if cell_formula is not None else row_formula
                if formula_version is None:
                    formula_version = year_formula
                n_effective = _opt_nonneg_int(cell.get("n_effective"), f"{cwhere}.n_effective")
                n_total = _opt_nonneg_int(cell.get("n_total"), f"{cwhere}.n_total")
                rows.append(
                    (
                        artifact_id,
                        artifact_sha,
                        generated_at,
                        target_year,
                        as_of,
                        taxonomy,
                        taxonomy_version,
                        mode,
                        code,
                        name,
                        n_stocks,
                        n_financial_valid,
                        n_price_valid,
                        metric,
                        value,
                        unit,
                        n_effective,
                        n_total,
                        null_reason,
                        status,
                        formula_version,
                        run_id,
                        trust_level,
                    )
                )
    return rows


def _row_key(row: tuple[Any, ...]) -> tuple[int, str, str]:
    return (
        int(row[HISTORY_VALUE_COLUMNS.index("target_year")]),
        str(row[HISTORY_VALUE_COLUMNS.index("metric")]),
        str(row[HISTORY_VALUE_COLUMNS.index("industry_code")]),
    )


# --------------------------------------------------------------------------- #
# artifact summaries / manifest helpers
# --------------------------------------------------------------------------- #
def _int_years(artifact: dict[str, Any]) -> list[int]:
    return sorted(int(key) for key in artifact["years"])


def _n_industries_by_year(artifact: dict[str, Any]) -> dict[str, int]:
    return {
        str(key): len(year.get("industries") or [])
        for key, year in sorted(artifact["years"].items())
    }


def _industry_rows_total(artifact: dict[str, Any]) -> int:
    return sum(len(year.get("industries") or []) for year in artifact["years"].values())


def _artifact_summary(
    artifact: dict[str, Any], artifact_path: Path, artifact_sha: str, rows: list[tuple[Any, ...]]
) -> dict[str, Any]:
    scope = artifact.get("scope") or {}
    return {
        "artifact_path": str(artifact_path),
        "artifact_sha256": artifact_sha,
        "artifact_id": artifact.get("artifact_id"),
        "generated_at": artifact.get("generated_at"),
        "schema_version": artifact.get("schema_version"),
        "kind": artifact.get("kind"),
        "trust_level": (artifact.get("trust") or {}).get("level"),
        "mode": scope.get("mode"),
        "membership": scope.get("membership"),
        "metric_count": len(artifact.get("metrics_catalog") or {}),
        "metric_names": list((artifact.get("metrics_catalog") or {}).keys()),
        "target_years": _int_years(artifact),
        "year_count": len(artifact["years"]),
        "n_industries_by_year": _n_industries_by_year(artifact),
        "industry_rows_total": _industry_rows_total(artifact),
        "cell_count": len(rows),
        "expected_cell_count": _industry_rows_total(artifact)
        * len(artifact.get("metrics_catalog") or {}),
    }


def _manifest_fixed_values(
    artifact: dict[str, Any], artifact_sha: str, cell_count: int, industry_rows_total: int
) -> dict[str, str]:
    return {
        "schema_version": PANEL_SCHEMA_VERSION,
        "builder": PANEL_BUILDER,
        "artifact_id": str(artifact.get("artifact_id")),
        "artifact_sha256": artifact_sha,
        "generated_at": str(artifact.get("generated_at")),
        "trust_level": str((artifact.get("trust") or {}).get("level")),
        "artifact_schema_version": str(artifact.get("schema_version")),
        "artifact_kind": str(artifact.get("kind")),
        "metric_count": str(len(artifact.get("metrics_catalog") or {})),
        "year_count": str(len(artifact["years"])),
        "cell_count": str(cell_count),
        "industry_rows_total": str(industry_rows_total),
    }


def _year_meta(artifact: dict[str, Any]) -> dict[str, Any]:
    return {
        str(year_key): {key: year[key] for key in YEAR_META_KEYS if key in year}
        for year_key, year in sorted(artifact["years"].items())
    }


def _manifest_sections(artifact: dict[str, Any]) -> dict[str, str]:
    provenance = artifact.get("provenance")
    run_artifacts = provenance.get("run_artifacts") if isinstance(provenance, dict) else None
    catalog = artifact.get("metrics_catalog") or {}
    return {
        "trust_json": _canonical(artifact.get("trust")),
        "scope_json": _canonical(artifact.get("scope")),
        "metrics_catalog_json": _canonical(catalog),
        "metric_names_json": _jdump(list(catalog.keys())),
        "target_years_json": _jdump(_int_years(artifact)),
        "n_industries_by_year_json": _jdump(_n_industries_by_year(artifact)),
        "not_covered_json": _canonical(artifact.get("not_covered")),
        "limitations_json": _canonical(artifact.get("limitations")),
        "provenance_json": _canonical(provenance),
        "run_artifacts_json": _canonical(run_artifacts),
        "coverage_json": _canonical(artifact.get("coverage")),
        "year_meta_json": _canonical(_year_meta(artifact)),
    }


def _artifact_meta(artifact: dict[str, Any]) -> dict[str, Any]:
    return {key: artifact[key] for key in ARTIFACT_META_KEYS if key in artifact}


def _manifest_summary(manifest: dict[str, str] | None) -> dict[str, Any]:
    if not manifest:
        return {"present": False, "key_count": 0, "keys": []}
    history = _safe_json(manifest.get("artifact_history_json"))
    return {
        "present": True,
        "key_count": len(manifest),
        "keys": sorted(manifest),
        "schema_version": manifest.get("schema_version"),
        "builder": manifest.get("builder"),
        "imported_at": manifest.get("imported_at"),
        "imported_at_db": manifest.get("imported_at_db"),
        "artifact_id": manifest.get("artifact_id"),
        "artifact_sha256": manifest.get("artifact_sha256"),
        "generated_at": manifest.get("generated_at"),
        "cell_count": manifest.get("cell_count"),
        "artifact_history": history if isinstance(history, list) else [],
    }


def _artifact_history(
    prior_manifest: dict[str, str] | None, new_entry: dict[str, Any]
) -> list[dict[str, Any]]:
    """Distinct (artifact_id, sha) history; replace same artifact entry, keep others."""
    history: list[dict[str, Any]] = []
    if prior_manifest:
        parsed = _safe_json(prior_manifest.get("artifact_history_json"))
        if isinstance(parsed, list):
            history = [dict(item) for item in parsed if isinstance(item, dict)]
        if not history and prior_manifest.get("artifact_id") and prior_manifest.get("artifact_sha256"):
            history.append(
                {
                    "artifact_id": prior_manifest.get("artifact_id"),
                    "artifact_sha256": prior_manifest.get("artifact_sha256"),
                    "generated_at": prior_manifest.get("generated_at"),
                    "imported_at": prior_manifest.get("imported_at"),
                }
            )
    history = [
        entry
        for entry in history
        if not (
            entry.get("artifact_id") == new_entry["artifact_id"]
            and entry.get("artifact_sha256") == new_entry["artifact_sha256"]
        )
    ]
    history.append(new_entry)
    return history


def _build_manifest(
    artifact: dict[str, Any],
    artifact_path: Path,
    artifact_sha: str,
    expected_rows: list[tuple[Any, ...]],
    *,
    imported_at: str,
    history: list[dict[str, Any]],
    main_before: dict[str, Any],
    legacy_before: dict[str, Any],
    table_fp: dict[str, Any],
    verification: dict[str, Any],
) -> dict[str, str]:
    fixed = _manifest_fixed_values(
        artifact, artifact_sha, len(expected_rows), _industry_rows_total(artifact)
    )
    sections = _manifest_sections(artifact)
    meta = _artifact_meta(artifact)
    manifest: dict[str, Any] = {
        **fixed,
        **sections,
        "imported_at": imported_at,
        "imported_at_db": _db_timestamp_text(imported_at),
        "artifact_path": str(artifact_path),
        "artifact_meta_json": _canonical(meta),
        "artifact_meta_sha256": _sha256_json(meta),
        "artifact_history_json": _jdump(history),
        "main_fingerprint_before_json": _jdump(main_before),
        "legacy_backtest_objects_before_json": _jdump(legacy_before),
        "table_fingerprint_json": _jdump(table_fp),
        "table_schema_json": _jdump(
            [[name, HISTORY_COLUMN_TYPES[name]] for name in HISTORY_COLUMNS]
        ),
        "table_columns_json": _jdump(list(HISTORY_COLUMNS)),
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
    """Fingerprint every pre-existing legacy backtest object that is present now."""
    objects = _backtest_objects(con)
    out: dict[str, dict[str, Any]] = {}
    for name in LEGACY_OBJECTS:
        if name in objects:
            out[name] = {
                "type": objects[name],
                "fingerprint": _db_table_fingerprint(con, name),
            }
    return out


def _compare_legacy_objects(
    stored: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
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
        "legacy_present": [name for name in LEGACY_OBJECTS if name in objects],
        "legacy_missing": [name for name in LEGACY_OBJECTS if name not in objects],
        "extra_backtest_objects": sorted(
            set(objects) - set(LEGACY_OBJECTS) - set(OWNED_OBJECTS)
        ),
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
        "legacy_present": existing["legacy_present"],
        "legacy_missing": existing["legacy_missing"],
        "extra_backtest_objects": existing["extra_backtest_objects"],
        "panel_manifest": _manifest_summary(manifest),
        "panel_manifest_error": manifest_error,
    }


def _read_panel_manifest(
    con: duckdb.DuckDBPyConnection,
) -> tuple[dict[str, str] | None, str | None]:
    objects = _backtest_objects(con)
    if PANEL_MANIFEST_TABLE not in objects:
        return None, f"backtest.{PANEL_MANIFEST_TABLE} is missing"
    if objects[PANEL_MANIFEST_TABLE] != "BASE TABLE":
        return None, (
            f"backtest.{PANEL_MANIFEST_TABLE} type is {objects[PANEL_MANIFEST_TABLE]}, "
            "not a base table"
        )
    try:
        rows = con.execute(
            f"SELECT key, value FROM backtest.{_q(PANEL_MANIFEST_TABLE)}"
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 - report unreadable manifest instead of hiding it
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"
    keys = [str(row[0]) for row in rows]
    if len(set(keys)) != len(keys):
        return None, f"duplicate keys in backtest.{PANEL_MANIFEST_TABLE}"
    manifest: dict[str, str] = {}
    bad_values = []
    for key, value in rows:
        if not isinstance(value, str):
            bad_values.append(str(key))
        manifest[str(key)] = value
    if bad_values:
        return None, f"non-string manifest values for keys: {sorted(bad_values)[:10]}"
    return manifest, None


# --------------------------------------------------------------------------- #
# verification (read-only; used by --verify-only, idempotent check, in-txn, post)
# --------------------------------------------------------------------------- #
def _verify_panel(
    con: duckdb.DuckDBPyConnection,
    artifact: dict[str, Any],
    artifact_sha: str,
    artifact_path: Path,
    expected_rows: list[tuple[Any, ...]],
    *,
    current_artifact_sha: str | None = None,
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
    history_present = objects.get(HISTORY_TABLE) == "BASE TABLE"
    manifest_present = objects.get(PANEL_MANIFEST_TABLE) == "BASE TABLE"
    manifest, manifest_error = _read_panel_manifest(con)
    out: dict[str, Any] = {
        "status": "FAIL",
        "verified_at": _now_iso(),
        "artifact_path": str(artifact_path),
        "artifact_sha256": artifact_sha,
        "checks": checks,
        "failures": failures,
        "cells": {},
        "backtest_objects": existing["objects"],
        "extra_backtest_objects": existing["extra_backtest_objects"],
        "manifest_summary": _manifest_summary(manifest),
        "artifact_summary": _artifact_summary(artifact, artifact_path, artifact_sha, expected_rows),
        "main": {},
        "legacy": {},
        "table_fingerprint": {},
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
        "history_table_present",
        history_present,
        f"backtest.{HISTORY_TABLE} is a base table"
        if history_present
        else f"backtest.{HISTORY_TABLE} missing or not a base table: {objects.get(HISTORY_TABLE)!r}",
    )
    add(
        "manifest_table_present",
        manifest_present,
        f"backtest.{PANEL_MANIFEST_TABLE} is a base table"
        if manifest_present
        else f"backtest.{PANEL_MANIFEST_TABLE} missing or not a base table: "
        f"{objects.get(PANEL_MANIFEST_TABLE)!r}",
    )

    if manifest is None:
        add("manifest_keys", False, manifest_error or "panel manifest unreadable")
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
        fixed = _manifest_fixed_values(
            artifact, artifact_sha, len(expected_rows), _industry_rows_total(artifact)
        )
        bad_fixed = [key for key, value in fixed.items() if manifest.get(key) != value]
        add(
            "manifest_integrity",
            not bad_fixed,
            f"mismatch={bad_fixed}"
            if bad_fixed
            else "schema/builder/artifact id+sha/generated_at/trust/counts match artifact and this importer",
        )
        sections = _manifest_sections(artifact)
        bad_sections = [key for key, value in sections.items() if manifest.get(key) != value]
        add(
            "manifest_sections",
            not bad_sections,
            f"mismatch={bad_sections}"
            if bad_sections
            else "trust/scope/catalog/not_covered/limitations/provenance/run_artifacts/"
            "coverage/year-meta match artifact",
        )
        meta = _artifact_meta(artifact)
        meta_ok = (
            manifest.get("artifact_meta_json") == _canonical(meta)
            and manifest.get("artifact_meta_sha256") == _sha256_json(meta)
        )
        add(
            "manifest_artifact_metadata",
            meta_ok,
            "artifact_meta_json + sha256 match artifact metadata"
            if meta_ok
            else "artifact_meta_json or artifact_meta_sha256 does not match artifact metadata",
        )
        try:
            imported_ok = _db_timestamp_text(str(manifest.get("imported_at"))) == manifest.get(
                "imported_at_db"
            )
        except (TypeError, ValueError):
            imported_ok = False
        add(
            "manifest_imported_at",
            imported_ok,
            f"imported_at={manifest.get('imported_at')} imported_at_db="
            f"{manifest.get('imported_at_db')}",
        )

    db_rows: list[tuple[Any, ...]] | None = None
    db_count: int | None = None
    if history_present:
        try:
            desc = con.execute(f"DESCRIBE backtest.{_q(HISTORY_TABLE)}").fetchall()
            db_schema = [[str(row[0]), str(row[1])] for row in desc]
            expected_schema = [[name, HISTORY_COLUMN_TYPES[name]] for name in HISTORY_COLUMNS]
            add(
                "table_schema",
                db_schema == expected_schema,
                f"columns={[row[0] for row in db_schema]}"
                + ("" if db_schema == expected_schema else " (expected column names/types/order differ)"),
            )
            select_cols = ", ".join(_q(name) for name in HISTORY_VALUE_COLUMNS)
            raw_rows = con.execute(
                f"SELECT {select_cols} FROM backtest.{_q(HISTORY_TABLE)}"
            ).fetchall()
            db_rows = [tuple(row) for row in raw_rows]
            db_count = len(db_rows)
        except Exception as exc:  # noqa: BLE001 - record unreadable table as failure
            add("table_readable", False, f"{type(exc).__name__}: {str(exc)[:200]}")
    else:
        add("table_schema", False, f"backtest.{HISTORY_TABLE} missing; cannot check schema")

    expected_map = {_row_key(row): row for row in expected_rows}
    manifest_count_raw = manifest.get("cell_count") if manifest else None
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
        f"db_rows={db_count} expected_rows={len(expected_rows)} manifest_cell_count={manifest_count_raw}",
    )

    cells: dict[str, Any] = {
        "expected": len(expected_rows),
        "db": db_count,
        "missing": [],
        "extra": [],
        "duplicate_keys": [],
        "mismatched": [],
    }
    if db_rows is not None:
        db_map: dict[tuple[int, str, str], tuple[Any, ...]] = {}
        duplicate_keys: list[tuple[int, str, str]] = []
        for row in db_rows:
            key = _row_key(row)
            if key in db_map:
                duplicate_keys.append(key)
            else:
                db_map[key] = row
        missing = sorted(set(expected_map) - set(db_map))
        extra = sorted(set(db_map) - set(expected_map))
        mismatched: list[dict[str, Any]] = []
        for key in sorted(set(expected_map) & set(db_map)):
            expected_row = expected_map[key]
            actual_row = db_map[key]
            diff_cols = [
                HISTORY_VALUE_COLUMNS[index]
                for index in range(len(HISTORY_VALUE_COLUMNS))
                if expected_row[index] != actual_row[index]
            ]
            if diff_cols:
                mismatched.append(
                    {
                        "target_year": key[0],
                        "metric": key[1],
                        "industry_code": key[2],
                        "columns": diff_cols,
                        "expected": {
                            col: expected_row[HISTORY_VALUE_COLUMNS.index(col)] for col in diff_cols
                        },
                        "actual": {
                            col: actual_row[HISTORY_VALUE_COLUMNS.index(col)] for col in diff_cols
                        },
                    }
                )
        cells.update(
            missing=[list(key) for key in missing[:20]],
            extra=[list(key) for key in extra[:20]],
            duplicate_keys=[list(key) for key in duplicate_keys[:20]],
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
            f"mismatched={len(mismatched)}",
            missing_count=len(missing),
            extra_count=len(extra),
            duplicate_key_count=len(duplicate_keys),
            mismatched_count=len(mismatched),
            mismatched_sample=mismatched[:5],
        )
        try:
            distinct_identity = con.execute(
                f"""SELECT DISTINCT artifact_id, artifact_sha256, generated_at, trust_level
                    FROM backtest.{_q(HISTORY_TABLE)}"""
            ).fetchall()
            expected_identity = {
                (
                    str(artifact.get("artifact_id")),
                    artifact_sha,
                    str(artifact.get("generated_at")),
                    str((artifact.get("trust") or {}).get("level")),
                )
            }
            actual_identity = {tuple(str(value) for value in row) for row in distinct_identity}
            add(
                "artifact_identity_columns",
                actual_identity == expected_identity,
                f"actual={sorted(actual_identity)} expected={sorted(expected_identity)}",
            )
            ts_rows = con.execute(
                f"SELECT DISTINCT imported_at FROM backtest.{_q(HISTORY_TABLE)}"
            ).fetchall()
            ts_texts = sorted({_format_db_timestamp(row[0]) for row in ts_rows})
            expected_ts = manifest.get("imported_at_db") if manifest else None
            imported_ok = (
                len(ts_texts) == 1 and expected_ts is not None and ts_texts[0] == expected_ts
            )
            add(
                "imported_at_consistent",
                imported_ok,
                f"distinct={ts_texts} manifest_imported_at_db={expected_ts}",
            )
        except Exception as exc:  # noqa: BLE001
            add("imported_at_consistent", False, f"{type(exc).__name__}: {str(exc)[:200]}")
    else:
        out["cells"] = cells
        add("cells_exact", False, "history table unavailable; cells cannot be compared")
        add("artifact_identity_columns", False, "history table unavailable")
        add("imported_at_consistent", False, "history table unavailable")

    stored_fp = _safe_json(manifest.get("table_fingerprint_json")) if manifest else None
    current_fp: dict[str, Any] | None = None
    if history_present:
        try:
            current_fp = _db_table_fingerprint(con, HISTORY_TABLE)
        except Exception as exc:  # noqa: BLE001
            current_fp = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    out["table_fingerprint"] = {"current": current_fp, "stored": stored_fp}
    add(
        "table_fingerprint",
        isinstance(stored_fp, dict)
        and isinstance(current_fp, dict)
        and "error" not in current_fp
        and current_fp == stored_fp,
        "current table content fingerprint == import-time table_fingerprint_json"
        if isinstance(stored_fp, dict) and current_fp == stored_fp
        else "table fingerprint missing/malformed or differs from import-time fingerprint",
    )

    stored_main = _safe_json(manifest.get("main_fingerprint_before_json")) if manifest else None
    current_main = _collect_old_tables_fingerprint(con)
    main_comparison: dict[str, Any] | None = None
    if isinstance(stored_main, dict) and isinstance(stored_main.get("objects"), list):
        main_comparison = _compare_object_fingerprints(stored_main, current_main)
        main_ok = bool(main_comparison["equal"])
        main_detail = (
            f"main objects {main_comparison['object_count_before']} -> "
            f"{main_comparison['object_count_after']}; missing={len(main_comparison['missing'])} "
            f"added={len(main_comparison['added'])} changed={len(main_comparison['changed'])}"
        )
    else:
        main_ok = False
        main_detail = "stored main_fingerprint_before_json missing/malformed"
    out["main"] = {
        "compared": main_comparison is not None,
        "comparison": main_comparison,
        "current_fingerprint_sha256": current_main["fingerprint_sha256"],
        "object_count": current_main["object_count"],
    }
    add("main_unchanged", main_ok, main_detail)

    stored_legacy = (
        _safe_json(manifest.get("legacy_backtest_objects_before_json")) if manifest else None
    )
    current_legacy = _collect_legacy(con)
    if isinstance(stored_legacy, dict):
        legacy_comparison = _compare_legacy_objects(stored_legacy, current_legacy)
        legacy_ok = bool(legacy_comparison["unchanged"])
        legacy_detail = (
            f"checked={len(legacy_comparison['checked'])} missing={legacy_comparison['missing']} "
            f"changed={[item['name'] for item in legacy_comparison['changed']]} "
            f"extra_current={legacy_comparison['extra_present_not_recorded']}"
        )
    else:
        legacy_comparison = None
        legacy_ok = False
        legacy_detail = "stored legacy_backtest_objects_before_json missing/malformed"
    out["legacy"] = {
        "compared": legacy_comparison is not None,
        "comparison": legacy_comparison,
        "current_present": sorted(current_legacy),
    }
    add("legacy_backtest_objects_unchanged", legacy_ok, legacy_detail)

    if current_artifact_sha is not None:
        add(
            "artifact_file_sha",
            manifest is not None and manifest.get("artifact_sha256") == current_artifact_sha,
            f"artifact_file_sha256={current_artifact_sha} manifest_sha256="
            f"{manifest.get('artifact_sha256') if manifest else None}",
        )

    return finish()


def _assess_action(
    con: duckdb.DuckDBPyConnection,
    artifact: dict[str, Any],
    artifact_sha: str,
    artifact_path: Path,
    expected_rows: list[tuple[Any, ...]],
    *,
    replace: bool,
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    existing = _inspect_state(con)
    prior_verify: dict[str, Any] | None = None
    if existing["own_state"] != "absent" and not replace:
        prior_verify = _verify_panel(
            con, artifact, artifact_sha, artifact_path, expected_rows,
            current_artifact_sha=artifact_sha,
        )
    if existing["own_state"] == "absent":
        action = "import"
    elif replace:
        action = "replace"
    elif prior_verify is not None and prior_verify["status"] == "PASS":
        action = "skip_idempotent"
    else:
        action = "conflict"
    return existing, action, prior_verify


# --------------------------------------------------------------------------- #
# write transaction
# --------------------------------------------------------------------------- #
def _write_panel(
    db_path: Path,
    artifact: dict[str, Any],
    artifact_path: Path,
    artifact_sha: str,
    expected_rows: list[tuple[Any, ...]],
    *,
    action: str,
    imported_at: str,
    history: list[dict[str, Any]],
    main_before: dict[str, Any],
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
                f"[industry-panel] --replace dropped ONLY owned objects: {dropped}",
                flush=True,
            )
        con.execute("CREATE SCHEMA IF NOT EXISTS backtest")
        legacy_before = _collect_legacy(con)
        con.execute(HISTORY_DDL)
        con.execute(MANIFEST_DDL)
        insert_sql = (
            f"INSERT INTO backtest.{_q(HISTORY_TABLE)} "
            f"({', '.join(_q(name) for name in HISTORY_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in HISTORY_COLUMNS)})"
        )
        con.executemany(insert_sql, [(*row, imported_ts) for row in expected_rows])
        table_fp = _db_table_fingerprint(con, HISTORY_TABLE)
        main_after = _collect_old_tables_fingerprint(con)
        main_cmp = _compare_object_fingerprints(main_before, main_after)
        legacy_after = _collect_legacy(con)
        legacy_cmp = _compare_legacy_objects(legacy_before, legacy_after)
        if not main_cmp["equal"]:
            raise ContractError(
                "in-transaction verification failed: main objects changed: "
                f"missing={main_cmp['missing']} added={main_cmp['added']} "
                f"changed={main_cmp['changed']}"
            )
        if not legacy_cmp["unchanged"]:
            raise ContractError(
                "in-transaction verification failed: legacy backtest objects changed: "
                f"missing={legacy_cmp['missing']} changed={legacy_cmp['changed']}"
            )
        verification = {
            "verified_at": _now_iso(),
            "hash_verified": True,
            "row_count_match": table_fp["rows"] == len(expected_rows),
            "cells_expected": len(expected_rows),
            "main_unchanged": True,
            "legacy_backtest_objects_unchanged": True,
            "main_fingerprint_before": main_before["fingerprint_sha256"],
            "main_fingerprint_after": main_after["fingerprint_sha256"],
            "legacy_objects_checked": sorted(legacy_before),
            "table_fingerprint_sha256": table_fp["fingerprint_sha256"],
        }
        manifest = _build_manifest(
            artifact,
            artifact_path,
            artifact_sha,
            expected_rows,
            imported_at=imported_at,
            history=history,
            main_before=main_before,
            legacy_before=legacy_before,
            table_fp=table_fp,
            verification=verification,
        )
        con.executemany(
            f"INSERT INTO backtest.{_q(PANEL_MANIFEST_TABLE)} (key, value) VALUES (?, ?)",
            list(manifest.items()),
        )
        in_txn_verify = _verify_panel(
            con, artifact, artifact_sha, artifact_path, expected_rows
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
        "main_comparison_before_after": main_cmp,
        "legacy_comparison_before_after": legacy_cmp,
        "table_fingerprint": table_fp,
        "in_txn_verify": in_txn_verify,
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
        f"artifact_id={result.get('artifact_id')} artifact_sha256={result.get('artifact_sha256')}",
        flush=True,
    )
    print(
        f"[verify] cells expected={cells.get('expected')} db={cells.get('db')} "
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
        print("[verify] PASS: all checks OK", flush=True)


# --------------------------------------------------------------------------- #
# --verify-only
# --------------------------------------------------------------------------- #
def _run_verify_only(args: argparse.Namespace) -> int:
    started = time.time()
    db_path = _resolve_db(args)
    artifact_path = _resolve_artifact(args)
    result: dict[str, Any] = {
        "mode": "verify-only",
        "status": "FAIL",
        "db_path": str(db_path),
        "artifact_path": str(artifact_path),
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
        artifact, artifact_sha = _load_artifact_with_sha(artifact_path)
        expected_rows = _extract_expected_rows(artifact, artifact_sha)
    except (ScreenError, OSError, ValueError, TypeError, KeyError) as exc:
        return early(2, f"{type(exc).__name__}: {exc}")
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        verification = _verify_panel(
            con, artifact, artifact_sha, artifact_path, expected_rows,
            current_artifact_sha=artifact_sha,
        )
    finally:
        con.close()
    result.update(verification)
    result.update(
        mode="verify-only",
        db_path=str(db_path),
        artifact_path=str(artifact_path),
        artifact_id=artifact.get("artifact_id"),
        artifact_sha256=artifact_sha,
        read_only=True,
        wrote_db=False,
        made_backup=False,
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
    artifact_path = _resolve_artifact(args)
    result: dict[str, Any] = {
        "mode": "dry-run",
        "dry_run": True,
        "status": "FAIL",
        "db_path": str(db_path),
        "artifact_path": str(artifact_path),
        "wrote_db": False,
        "made_backup": False,
    }
    if not db_path.is_file():
        result.update(
            status="FAIL", error=f"DB file not found: {db_path}", exit_code=2,
            total_seconds=round(time.time() - started, 2),
        )
        print(f"[dry-run] ERROR DB file not found: {db_path}", flush=True)
        _write_report(args.report, result)
        return 2
    try:
        artifact, artifact_sha = _load_artifact_with_sha(artifact_path)
        expected_rows = _extract_expected_rows(artifact, artifact_sha)
    except (ScreenError, OSError, ValueError, TypeError, KeyError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        result.update(
            status="ARTIFACT_INVALID", error=error, exit_code=2,
            total_seconds=round(time.time() - started, 2),
        )
        print(f"[dry-run] ARTIFACT_INVALID: {error}", flush=True)
        _write_report(args.report, result)
        return 2
    result["artifact_id"] = artifact.get("artifact_id")
    result["artifact_sha256"] = artifact_sha
    result["artifact_summary"] = _artifact_summary(
        artifact, artifact_path, artifact_sha, expected_rows
    )
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        existing, action, prior_verify = _assess_action(
            con, artifact, artifact_sha, artifact_path, expected_rows,
            replace=bool(args.replace),
        )
        panel_manifest, panel_manifest_error = _read_panel_manifest(con)
    finally:
        con.close()
    would_write = action in ("import", "replace")
    backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else None
    backup_preview = (
        Path(args.backup_path).expanduser().resolve()
        if args.backup_path
        else _unique_panel_backup_path(db_path, backup_dir)
    )
    result.update(
        action=action,
        would_write=would_write,
        would_backup=would_write,
        backup_path_preview=str(backup_preview),
        write_lock_active=any_write_lock_active(db_path),
        existing_state=_existing_summary(existing, panel_manifest, panel_manifest_error),
        prior_verify_status=prior_verify["status"] if prior_verify else None,
        prior_verify_failures=prior_verify["failures"] if prior_verify else [],
        prior_verify=prior_verify,
        free_bytes_before_write=shutil.disk_usage(db_path.parent).free,
        db_size_bytes_before_write=db_path.stat().st_size,
        required_backup_free_bytes=db_path.stat().st_size + 256 * 1024 * 1024,
        plan=(
            [f"action={action}"]
            + (
                [
                    "validate artifact (done, read-only)",
                    "backup pre-write DB snapshot (mandatory; sha256 verified)",
                    "fingerprint main + legacy backtest objects",
                    "write: drop own tables only if action=replace, create own tables, "
                    "insert cells + manifest, in-transaction verify",
                    "CHECKPOINT",
                    "post-verify read-only (still under write lease)",
                ]
                if would_write
                else (
                    ["idempotent: no backup, no rewrite"]
                    if action == "skip_idempotent"
                    else ["conflict: re-run with --replace (drops only this importer's tables)"]
                )
            )
        ),
    )
    if action == "conflict":
        result.update(
            status="CONFLICT", exit_code=3,
            total_seconds=round(time.time() - started, 2),
        )
        failures = result["prior_verify_failures"] or ["existing panel state does not verify"]
        print(
            "[dry-run] CONFLICT: existing panel state does not verify against this artifact; "
            "would need --replace. failures=" + "; ".join(failures),
            flush=True,
        )
    else:
        result.update(
            status="DRY_RUN_OK", exit_code=0,
            total_seconds=round(time.time() - started, 2),
        )
        print(
            f"[dry-run] action={action} would_write={would_write} would_backup={would_write} "
            f"wrote_db=False backup_preview={backup_preview} "
            f"write_lock_active={result['write_lock_active']}",
            flush=True,
        )
        if would_write and result["write_lock_active"]:
            print(
                "[dry-run] NOTE: another write lock is active; a real run would exit 4 (LOCKED) "
                "without writing until the lock is released",
                flush=True,
            )
    _write_report(args.report, result)
    return result["exit_code"]


# --------------------------------------------------------------------------- #
# import (write mode)
# --------------------------------------------------------------------------- #
def _import_under_lease(
    args: argparse.Namespace,
    db_path: Path,
    artifact: dict[str, Any],
    artifact_sha: str,
    artifact_path: Path,
    expected_rows: list[tuple[Any, ...]],
    result: dict[str, Any],
) -> int:
    started = time.time()

    def done(code: int, status: str, **extra: Any) -> int:
        result.update(status=status, exit_code=code, **extra)
        return code

    t_state = time.perf_counter()
    ro = duckdb.connect(str(db_path), read_only=True)
    try:
        existing = _inspect_state(ro)
        prior_manifest, prior_manifest_error = _read_panel_manifest(ro)
        prior_verify: dict[str, Any] | None = None
        if existing["own_state"] != "absent" and not args.replace:
            prior_verify = _verify_panel(
                ro, artifact, artifact_sha, artifact_path, expected_rows,
                current_artifact_sha=artifact_sha,
            )
    finally:
        ro.close()
    result["timings"]["existing_state_seconds"] = round(time.perf_counter() - t_state, 2)
    result["existing_state"] = _existing_summary(existing, prior_manifest, prior_manifest_error)
    if existing["own_state"] == "absent":
        action = "import"
    elif args.replace:
        action = "replace"
    elif prior_verify is not None and prior_verify["status"] == "PASS":
        action = "skip_idempotent"
    else:
        action = "conflict"
    result["action"] = action
    print(
        f"[industry-panel] existing panel state={existing['own_state']} "
        f"schema_exists={existing['schema_exists']} objects={len(existing['objects'])} "
        f"legacy_present={len(existing['legacy_present'])} -> action={action}",
        flush=True,
    )

    if action == "skip_idempotent":
        imported_at = prior_manifest.get("imported_at") if prior_manifest else None
        print(
            "[industry-panel] IDEMPOTENT_SKIP: existing panel state verifies against this "
            f"artifact (manifest imported_at={imported_at}); no backup, no rewrite",
            flush=True,
        )
        return done(
            0,
            "IDEMPOTENT_SKIP",
            wrote_db=False,
            made_backup=False,
            prior_verify=prior_verify,
            imported_at=imported_at,
            artifact_history=_manifest_summary(prior_manifest).get("artifact_history"),
        )
    if action == "conflict":
        failures = (
            prior_verify["failures"]
            if prior_verify is not None
            else [
                prior_manifest_error
                or "existing panel objects exist without a usable industry_panel_manifest"
            ]
        )
        print(
            "[industry-panel] CONFLICT: existing panel state does not verify against this "
            "artifact; re-run with --replace (rebuilds ONLY this importer's two tables). "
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
                "existing panel state is incomplete/inconsistent or stores a different artifact; "
                "re-run with --replace (drops/rebuilds only backtest.industry_panel_history + "
                "backtest.industry_panel_manifest; mandatory backup applies)"
            ),
        )

    # Re-check artifact file identity inside the lease before spending time on the backup.
    try:
        current_artifact_sha = _sha256_file(artifact_path)
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"
        print(f"[industry-panel] ARTIFACT_CHANGED (DB NOT written): {error}", flush=True)
        return done(2, "ARTIFACT_CHANGED", error=error, wrote_db=False, made_backup=False)
    if current_artifact_sha != artifact_sha:
        error = (
            f"artifact changed while waiting for the write lease: {artifact_sha} -> "
            f"{current_artifact_sha}; reload and retry"
        )
        print(f"[industry-panel] ARTIFACT_CHANGED (DB NOT written): {error}", flush=True)
        return done(2, "ARTIFACT_CHANGED", error=error, wrote_db=False, made_backup=False)

    # ---- mandatory backup BEFORE any DB write ----
    backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else None
    if args.backup_path:
        backup_path = Path(args.backup_path).expanduser().resolve()
    else:
        backup_path = _unique_panel_backup_path(db_path, backup_dir)
    db_size_before = db_path.stat().st_size
    try:
        backup = _ensure_backup(db_path, backup_dir=backup_dir, backup_path=backup_path)
    except (StateConflictError, ContractError, OSError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        result.update(
            status="BACKUP_FAILED", exit_code=4, wrote_db=False, made_backup=False,
            error=error, action=action,
        )
        print(f"[industry-panel] BACKUP_FAILED (DB NOT written): {error}", flush=True)
        return 4
    result["backup"] = backup
    result["made_backup"] = True
    print(
        f"[industry-panel] backup "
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
    result["timings"]["main_fingerprint_before_seconds"] = round(
        time.perf_counter() - t_fp, 2
    )
    print(
        f"[industry-panel] main before: {main_before['object_count']} objects "
        f"({main_before['base_table_count']} tables + {main_before['view_count']} views) "
        f"fingerprint={main_before['fingerprint_sha256']}",
        flush=True,
    )

    imported_at = _now_iso()
    new_entry = {
        "artifact_id": artifact.get("artifact_id"),
        "artifact_sha256": artifact_sha,
        "generated_at": artifact.get("generated_at"),
        "imported_at": imported_at,
    }
    history = _artifact_history(prior_manifest, new_entry)
    result["artifact_history"] = history

    # ---- transactional write + in-txn verify ----
    t_write = time.perf_counter()
    try:
        write_info = _write_panel(
            db_path, artifact, artifact_path, artifact_sha, expected_rows,
            action=action, imported_at=imported_at, history=history,
            main_before=main_before,
        )
    except StateConflictError as exc:
        error = f"{type(exc).__name__}: {exc}"
        result.update(
            status="CONFLICT", exit_code=3, wrote_db=False, made_backup=True,
            error=error, action=action, backup=backup,
        )
        print(f"[industry-panel] CONFLICT (DB NOT written): {error}", flush=True)
        return 3
    except Exception as exc:  # noqa: BLE001 - report any write failure, backup stays intact
        error = f"{type(exc).__name__}: {exc}"
        result.update(
            status="IMPORT_FAILED_ROLLED_BACK", exit_code=1, wrote_db=False, made_backup=True,
            error=error, action=action, backup=backup, imported_at=imported_at,
        )
        print(
            "[industry-panel] IMPORT_FAILED (transaction rolled back; backup intact at "
            f"{backup['backup_path']}): {error}",
            flush=True,
        )
        return 1
    result["timings"]["write_transaction_seconds"] = round(
        time.perf_counter() - t_write, 2
    )
    result["timings"]["checkpoint_seconds"] = write_info["checkpoint_seconds"]
    result["timings"]["transaction_seconds_excl_checkpoint"] = write_info["transaction_seconds"]
    result["action"] = action
    result["wrote_db"] = True
    result["imported_at"] = imported_at
    result["dropped_objects"] = write_info["dropped_objects"]
    result["legacy_objects_checked"] = sorted(write_info["legacy_before"])
    result["main_fingerprint_before"] = main_before["fingerprint_sha256"]
    result["main_comparison_before_after"] = write_info["main_comparison_before_after"]
    result["legacy_comparison_before_after"] = write_info["legacy_comparison_before_after"]
    result["in_txn_verify_status"] = write_info["in_txn_verify"]["status"]
    print(
        f"[industry-panel] wrote {len(expected_rows)} cell rows + manifest under action={action}; "
        f"in-txn verify={write_info['in_txn_verify']['status']}",
        flush=True,
    )

    # ---- post-verify read-only, still inside the lease ----
    t_ver = time.perf_counter()
    try:
        artifact_sha_after = _sha256_file(artifact_path)
    except OSError as exc:
        artifact_sha_after = f"unreadable: {type(exc).__name__}: {exc}"
    ro = duckdb.connect(str(db_path), read_only=True)
    try:
        post_verify = _verify_panel(
            ro, artifact, artifact_sha, artifact_path, expected_rows,
            current_artifact_sha=artifact_sha_after,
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
            "[industry-panel] POST_VERIFY_FAIL: " + "; ".join(post_verify["failures"]),
            flush=True,
        )
        return 1
    result.update(status="IMPORTED", exit_code=0)
    print(
        f"[industry-panel] IMPORTED action={action} rows={len(expected_rows)} "
        f"backup={backup['backup_path']} db_growth={_human_bytes(result['db_growth_bytes'])} "
        f"total={result['timings']['total_until_post_verify_seconds']}s; post-verify PASS",
        flush=True,
    )
    return 0


def _run_import(args: argparse.Namespace) -> int:
    started = time.time()
    db_path = _resolve_db(args)
    artifact_path = _resolve_artifact(args)
    result: dict[str, Any] = {
        "mode": "import",
        "status": "FAIL",
        "db_path": str(db_path),
        "artifact_path": str(artifact_path),
        "started_at": _now_iso(),
        "replace_requested": bool(args.replace),
        "timings": {},
        "wrote_db": False,
        "made_backup": False,
        "write_lease_held": False,
    }

    def finish(code: int, status: str, **extra: Any) -> int:
        result.update(status=status, exit_code=code, **extra)
        result["total_seconds"] = round(time.time() - started, 2)
        _write_report(args.report, result)
        return code

    if not db_path.is_file():
        error = f"DB file not found (this tool never creates a new DB): {db_path}"
        print(f"[industry-panel] FAIL: {error}", flush=True)
        return finish(2, "FAIL", error=error)

    try:
        artifact, artifact_sha = _load_artifact_with_sha(artifact_path)
        expected_rows = _extract_expected_rows(artifact, artifact_sha)
    except (ScreenError, OSError, ValueError, TypeError, KeyError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        print(f"[industry-panel] ARTIFACT_INVALID (DB NOT written): {error}", flush=True)
        return finish(2, "ARTIFACT_INVALID", error=error)

    result["artifact_id"] = artifact.get("artifact_id")
    result["artifact_sha256"] = artifact_sha
    result["artifact_summary"] = _artifact_summary(
        artifact, artifact_path, artifact_sha, expected_rows
    )
    print(
        f"[industry-panel] artifact={artifact_path} id={artifact.get('artifact_id')} "
        f"cells={len(expected_rows)} sha256={artifact_sha} trust="
        f"{(artifact.get('trust') or {}).get('level')}",
        flush=True,
    )

    if any_write_lock_active(db_path):
        error = "another write lock is already active on the formal DB"
        print(f"[industry-panel] LOCKED (DB NOT written): {error}", flush=True)
        return finish(4, "LOCKED", error=error)

    try:
        with exclusive_update(db_path):
            result["write_lease_held"] = True
            code = _import_under_lease(
                args, db_path, artifact, artifact_sha, artifact_path, expected_rows, result
            )
    except UpdateLockError as exc:
        error = f"could not acquire exclusive_update write lease: {exc}"
        print(f"[industry-panel] LOCKED (DB NOT written): {error}", flush=True)
        result["write_lease_held"] = False
        return finish(4, "LOCKED", error=error)
    except Exception as exc:  # noqa: BLE001 - unexpected failure: report without hiding it
        error = f"{type(exc).__name__}: {exc}"
        print(f"[industry-panel] FAIL (unexpected; backup state: {result.get('made_backup')}): {error}",
              flush=True)
        result["write_lease_held"] = False
        return finish(1, "FAIL", error=error)

    result["write_lease_held"] = False
    result["total_seconds"] = round(time.time() - started, 2)
    if result.get("status") == "IMPORTED":
        backup_path = (result.get("backup") or {}).get("backup_path")
        print(
            "IMPORT PASS: industry_panel_history + industry_panel_manifest in backtest schema; "
            "legacy backtest objects + main unchanged; "
            f"backup sha256={(result.get('backup') or {}).get('sha256_before_write')} "
            f"path={backup_path}",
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
            "Import an industry_history_v1 research artifact into formal DuckDB "
            "backtest.industry_panel_history (+ industry_panel_manifest); idempotent, "
            "mandatory pre-write backup, exclusive write lease, strict read-only verify."
        )
    )
    parser.add_argument(
        "--artifact",
        default=None,
        help=(
            "industry_history_v1 artifact JSON (default: "
            ".planning/2026-12-29-full-completion/industry/industry_history_asof.json)"
        ),
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="DuckDB file (default: formal data/valuedashboard.duckdb shared across worktrees)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="read-only: inspect artifact + existing state, print the plan; no backup, no write, no lock",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help=(
            "read-only: verify DB cells + manifest against the artifact and stored "
            "main/legacy fingerprints (strict; fails after other legitimate writes)"
        ),
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help=(
            "drop and rebuild ONLY backtest.industry_panel_history + "
            "backtest.industry_panel_manifest (never main, never other backtest objects; "
            "mandatory pre-write backup applies)"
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
            "files named <stem>.PRE-INDUSTRY-PANEL-<UTCstamp>.duckdb)"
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
