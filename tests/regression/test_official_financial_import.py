"""Regression tests for ``scripts/import_official_financial.py`` (2026-12-29).

Everything runs on tiny temporary DuckDB files + a small 3-stock / 18-row parquet
fixture with the exact Phase 2a ledger schema (copied from the real planning ledger
when present, otherwise synthesized with the same 60 columns/types). The formal
database is NEVER opened or written and no default ``--db-path`` is ever used.
Precedent: ``reports/214`` §2 (backtest schema import/safety contract) and the
Phase 2a report/schema suggestion in
``.planning/2026-12-29-full-completion/official-fin/PHASE2A_REPORT.md``
(``db_schema_suggestion.sql``; candidate only, certified=false, C4 loader must not
read the candidate table).

Covers:
* dry-run: read-only, no backup, no table, no lock/lease;
* import: 18 rows (NULL values stay NULL + missing_reason, never 0), C4 extension
  columns NULL, imported_at uniform, all four certification columns FALSE,
  candidate/manifest only, official_financial absent (never created), exact backup
  sha, main + pre-existing legacy/extra backtest objects unchanged, post-verify PASS;
* verify-only: read-only PASS, official_financial not created, ledger sha/bytes;
* verify-only detects value tamper, NULL->0 tamper, certification-column true
  tamper, missing row, manifest sha tamper;
* idempotent second run: no rewrite/new backup; different ledger sha -> CONFLICT (3)
  needs ``--replace``; ``--replace`` rebuilds ONLY the two owned candidate tables,
  keeps unrelated extra/main/legacy, appends ledger history, backup = pre-replace DB;
  a pre-existing official_financial table is never modified or dropped;
* lock held (real ``exclusive_update`` lease in-process) -> exit 4, no write/backup;
  backup failure -> exit 4; explicit backup path reuse/refuse;
* missing/corrupt/bad-schema/contract-violating ledgers -> exit 2, no write/backup;
* optional summary JSON cross-check (counters/per-field/missing reasons/extractor/
  certification), default sibling discovery, summary sha re-check, inconsistent or
  missing explicit summary -> exit 2;
* CLI mutual-exclusion flags -> exit 2.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from pathlib import Path
from typing import Any

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "import_official_financial.py"
REAL_LEDGER = (
    REPO_ROOT
    / ".planning"
    / "2026-12-29-full-completion"
    / "official-fin"
    / "ledger_2024_nonfin.parquet"
)


def _load_importer() -> Any:
    spec = importlib.util.spec_from_file_location(
        "import_official_financial_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def importer() -> Any:
    return _load_importer()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sql_path(path: Path) -> str:
    return path.resolve().as_posix().replace("'", "''")


# --------------------------------------------------------------------------- #
# mini ledger fixture (exact 60-column schema, 3 stocks x 6 fields = 18 rows)
# --------------------------------------------------------------------------- #
def _synthetic_rows(importer: Any) -> list[tuple[Any, ...]]:
    fields = (
        "short_loan",
        "long_loan",
        "bond_payable",
        "noncurrent_liab_1year",
        "noncurrent_lease_liability",
        "capex_gross",
    )
    base: dict[str, Any] = {
        "stock_code": "000001",
        "name": "测试A",
        "report_year": 2024,
        "report_date": "2024-12-31",
        "industry_l1": "制造业",
        "industry_l2": "测试",
        "announcement_id": "ann-000001",
        "announcement_date": "2025-03-01",
        "announcement_time_ms": 1740000000000,
        "title": "2024年年度报告",
        "org_id": "org-test",
        "source": "cninfo_official_pdf",
        "source_url": "https://example.invalid/1",
        "adjunct_url": "/1.pdf",
        "adjunct_size_kb": 1000,
        "pdf_bytes": 1024,
        "pdf_sha256": "a" * 64,
        "txt_bytes": 2048,
        "txt_sha256": "b" * 64,
        "page_count": 100,
        "extractor_version": "official-fin-extractor-v3-test",
        "extractor_sha256": "c" * 64,
        "extracted_at": "2026-12-29T10:00:00+08:00",
        "field_name": "short_loan",
        "field_label": "短期借款",
        "value": 100.5,
        "unit": "CNY",
        "reported_value": 100500.0,
        "value_raw": "100,500.00",
        "unit_multiplier": 10000.0,
        "unit_label": "万元",
        "page": 10,
        "row_line": 100,
        "quote_lines": "[100]",
        "evidence_quote": "短期借款 100,500.00",
        "row_values_by_column": "[100500.0]",
        "row_values_in_reading_order": "[100500.0]",
        "selection_method": "row_order_full_K",
        "column_index": 0,
        "column_role": "current_period",
        "value_scope": "consolidated",
        "statement_kind": "合并",
        "statement": "bs",
        "label_variant": None,
        "column_layout_k": 2,
        "column_layout": "{}",
        "missing_reason": None,
        "quality_flags": "[]",
        "requires_manual_review": False,
        "auto_consistency_ok": True,
        "auto_consistency_issues": "[]",
        "report_status": "extracted_ok",
        "extract_errors": "[]",
        "version_no": 1,
        "revision_kind": "original",
        "value_verified": False,
        "time_verified": False,
        "version_verified": False,
        "certified": False,
        "review_status": None,
    }
    rows: list[tuple[Any, ...]] = []
    for stock_index, stock in enumerate(("000001", "000002", "000003")):
        for field_index, field in enumerate(fields):
            row = dict(base)
            row["stock_code"] = stock
            row["name"] = f"测试{stock}"
            row["announcement_id"] = f"ann-{stock}"
            row["field_name"] = field
            row["value"] = 100.0 + stock_index + field_index / 10.0
            row["reported_value"] = row["value"] * 10000.0
            row["pdf_sha256"] = "abcdef0123"[stock_index] * 64
            if stock == "000002" and field_index % 2 == 0:
                row["value"] = None
                row["reported_value"] = None
                row["value_raw"] = None
                row["missing_reason"] = "label_present_no_values_on_row"
                row["requires_manual_review"] = True
            elif stock == "000003":
                row["value"] = None
                row["reported_value"] = None
                row["value_raw"] = None
                row["missing_reason"] = "not_attempted"
                row["requires_manual_review"] = True
                row["report_status"] = "extract_failed"
                row["auto_consistency_ok"] = None
                row["selection_method"] = None
                row["statement"] = "unknown"
            rows.append(tuple(row[column] for column in importer.LEDGER_COLUMNS))
    return rows


def _write_synthetic_ledger(importer: Any, path: Path) -> None:
    con = duckdb.connect()
    try:
        types = importer.LEDGER_PARQUET_TYPES
        ddl = ", ".join(f'"{name}" {types[name]}' for name in importer.LEDGER_COLUMNS)
        con.execute(f"CREATE TABLE tmp ({ddl})")
        placeholders = ", ".join("?" for _ in importer.LEDGER_COLUMNS)
        con.executemany(f"INSERT INTO tmp VALUES ({placeholders})", _synthetic_rows(importer))
        con.execute(f"COPY tmp TO '{_sql_path(path)}' (FORMAT PARQUET)")
    finally:
        con.close()


def _real_ledger_mini(importer: Any, path: Path, real_ledger: Path) -> bool:
    """Copy exactly 3 stocks (one all-nonnull, one partial-NULL, one all-NULL) = 18 rows."""
    con = duckdb.connect()
    try:
        src = f"read_parquet('{_sql_path(real_ledger)}')"
        stats = con.execute(
            f"""SELECT stock_code, COUNT(value) AS nonnull, COUNT(*) AS rows
                FROM {src} GROUP BY 1 ORDER BY 1"""
        ).fetchall()
        if not stats or any(int(rows) != 6 for _, _, rows in stats):
            return False
        all_nonnull = next((s for s, n, r in stats if n == r), None)
        partial = next((s for s, n, r in stats if 0 < n < r), None)
        all_null = next((s for s, n, r in stats if n == 0), None)
        chosen: list[str] = []
        for candidate in (all_nonnull, partial, all_null):
            if candidate is not None and candidate not in chosen:
                chosen.append(str(candidate))
        for stock, _, _ in stats:
            if len(chosen) >= 3:
                break
            if str(stock) not in chosen:
                chosen.append(str(stock))
        if len(chosen) != 3:
            return False
        quoted = ", ".join(f"'{stock}'" for stock in chosen)
        con.execute(
            f"""COPY (SELECT * FROM {src} WHERE stock_code IN ({quoted})
                     ORDER BY stock_code, field_name)
                TO '{_sql_path(path)}' (FORMAT PARQUET)"""
        )
        count = con.execute(
            f"SELECT COUNT(*) FROM read_parquet('{_sql_path(path)}')"
        ).fetchone()[0]
        return int(count) == 18
    except Exception:  # noqa: BLE001 - fall back to synthesized fixture
        return False
    finally:
        con.close()


def _make_ledger(importer: Any, path: Path) -> None:
    if REAL_LEDGER.is_file() and _real_ledger_mini(importer, path, REAL_LEDGER):
        return
    _write_synthetic_ledger(importer, path)


def _copy_ledger_with(importer: Any, source: Path, dest: Path, sql: str) -> None:
    con = duckdb.connect()
    try:
        con.execute(f"CREATE TABLE t AS SELECT * FROM read_parquet('{_sql_path(source)}')")
        con.execute(sql)
        con.execute(f"COPY t TO '{_sql_path(dest)}' (FORMAT PARQUET)")
    finally:
        con.close()


def _make_ledger_v2(importer: Any, source: Path, dest: Path) -> None:
    con = duckdb.connect()
    try:
        con.execute(f"CREATE TABLE t AS SELECT * FROM read_parquet('{_sql_path(source)}')")
        target = con.execute(
            "SELECT stock_code, field_name FROM t WHERE value IS NOT NULL "
            "ORDER BY stock_code, field_name LIMIT 1"
        ).fetchone()
        assert target is not None
        con.execute(
            "UPDATE t SET value = value + 123.0, reported_value = reported_value + 123.0 "
            "WHERE stock_code = ? AND field_name = ?",
            [target[0], target[1]],
        )
        con.execute(f"COPY t TO '{_sql_path(dest)}' (FORMAT PARQUET)")
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# tiny DB (main legacy objects + legacy/extra backtest objects, no candidate)
# --------------------------------------------------------------------------- #
def _make_db(db_path: Path) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE main.legacy_holdings (stock_code VARCHAR, weight DOUBLE)")
        con.execute("INSERT INTO main.legacy_holdings VALUES ('000001', 0.5), ('000002', 0.25)")
        con.execute(
            "CREATE TABLE main.legacy_daily (stock_code VARCHAR, trade_date DATE, close DOUBLE)"
        )
        con.execute("INSERT INTO main.legacy_daily VALUES ('000001', DATE '2024-01-02', 10.5)")
        con.execute(
            "CREATE VIEW main.legacy_view AS "
            "SELECT stock_code, weight FROM main.legacy_holdings WHERE weight > 0.1"
        )
        con.execute("CREATE SCHEMA backtest")
        con.execute(
            "CREATE TABLE backtest.securities (stock_code VARCHAR, name VARCHAR, listing_date DATE)"
        )
        con.execute(
            "INSERT INTO backtest.securities VALUES "
            "('000001', 'A', DATE '1991-04-03'), ('000002', 'B', DATE '1992-01-01')"
        )
        con.execute("CREATE TABLE backtest.dataset_manifest (key VARCHAR, value VARCHAR)")
        con.execute(
            "INSERT INTO backtest.dataset_manifest VALUES "
            "('schema_version', 'backtest-schema-v1'), "
            "('builder', 'scripts/import_backtest_db.py')"
        )
        con.execute("CREATE TABLE backtest.industry_panel_history (x INTEGER)")
        con.execute("INSERT INTO backtest.industry_panel_history VALUES (1), (2)")
        con.execute(
            "CREATE TABLE backtest.industry_panel_manifest (key VARCHAR, value VARCHAR)"
        )
        con.execute(
            "INSERT INTO backtest.industry_panel_manifest VALUES ('schema_version', 'industry_panel_history_v1')"
        )
        con.execute("CREATE TABLE backtest.extra_keep_me (k VARCHAR)")
        con.execute("INSERT INTO backtest.extra_keep_me VALUES ('unrelated-extra-object')")
    finally:
        con.close()


@pytest.fixture()
def env(tmp_path: Path, importer: Any) -> dict[str, Any]:
    ledger = tmp_path / "ledger_mini.parquet"
    _make_ledger(importer, ledger)
    ledger_v2 = tmp_path / "ledger_mini_v2.parquet"
    _make_ledger_v2(importer, ledger, ledger_v2)
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    db = db_dir / "tiny.duckdb"
    _make_db(db)
    return {
        "tmp": tmp_path,
        "ledger": ledger,
        "ledger_v2": ledger_v2,
        "db": db,
        "backup_dir": tmp_path / "backups",
        "db_sha_before": _sha256(db),
        "db_size_before": db.stat().st_size,
    }


def _run(
    importer: Any,
    env: dict[str, Any],
    *extra: str,
    report_name: str,
    ledger: Path | None = None,
    manifest: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    report = Path(env["tmp"]) / report_name
    args = [
        "--db-path",
        str(env["db"]),
        "--ledger",
        str(ledger if ledger is not None else env["ledger"]),
        "--report",
        str(report),
    ]
    if manifest is not None:
        args += ["--manifest", str(manifest)]
    args += list(extra)
    code = importer.main(args)
    payload = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    return code, payload


def _import(
    importer: Any,
    env: dict[str, Any],
    *extra: str,
    ledger: Path | None = None,
    manifest: Path | None = None,
    report_name: str = "import.json",
) -> tuple[int, dict[str, Any]]:
    return _run(
        importer,
        env,
        "--backup-dir",
        str(env["backup_dir"]),
        *extra,
        report_name=report_name,
        ledger=ledger,
        manifest=manifest,
    )


def _verify(
    importer: Any,
    env: dict[str, Any],
    *extra: str,
    ledger: Path | None = None,
    manifest: Path | None = None,
    report_name: str = "verify.json",
) -> tuple[int, dict[str, Any]]:
    return _run(
        importer,
        env,
        "--verify-only",
        *extra,
        report_name=report_name,
        ledger=ledger,
        manifest=manifest,
    )


def _backup_files(env: dict[str, Any]) -> list[Path]:
    backup_dir = Path(env["backup_dir"])
    if not backup_dir.is_dir():
        return []
    return sorted(backup_dir.glob("*.duckdb"))


def _main_snapshot(db_path: Path) -> dict[str, Any]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return {
            "objects": con.execute(
                """SELECT table_name, table_type FROM information_schema.tables
                   WHERE table_schema = 'main' ORDER BY table_name"""
            ).fetchall(),
            "holdings": con.execute(
                "SELECT stock_code, weight FROM main.legacy_holdings ORDER BY stock_code"
            ).fetchall(),
            "daily": con.execute(
                "SELECT stock_code, trade_date, close FROM main.legacy_daily ORDER BY stock_code"
            ).fetchall(),
            "view_rows": con.execute(
                "SELECT stock_code, weight FROM main.legacy_view ORDER BY stock_code"
            ).fetchall(),
        }
    finally:
        con.close()


def _legacy_snapshot(db_path: Path) -> dict[str, Any]:
    """All non-owned backtest objects (legacy mini set + unrelated extra table)."""
    owned = {"official_financial_candidate", "official_financial_candidate_manifest"}
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        objects = con.execute(
            """SELECT table_name, table_type FROM information_schema.tables
               WHERE table_schema = 'backtest' ORDER BY table_name"""
        ).fetchall()
        out: dict[str, Any] = {
            "objects": [(name, table_type) for name, table_type in objects if name not in owned]
        }
        for name, _table_type in objects:
            if name in owned:
                continue
            rows = con.execute(f'SELECT * FROM backtest."{name}"').fetchall()
            out[name] = sorted([tuple(row) for row in rows], key=repr)
        return out
    finally:
        con.close()


def _candidate_count(db_path: Path) -> int:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        exists = con.execute(
            """SELECT COUNT(*) FROM information_schema.tables
               WHERE table_schema = 'backtest' AND table_name = 'official_financial_candidate'"""
        ).fetchone()[0]
        if not exists:
            return 0
        return int(
            con.execute("SELECT COUNT(*) FROM backtest.official_financial_candidate").fetchone()[0]
        )
    finally:
        con.close()


def _manifest(db_path: Path) -> dict[str, str]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT key, value FROM backtest.official_financial_candidate_manifest"
        ).fetchall()
        return {str(key): value for key, value in rows}
    finally:
        con.close()


def _official_present(db_path: Path) -> bool:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        count = con.execute(
            """SELECT COUNT(*) FROM information_schema.tables
               WHERE table_schema = 'backtest' AND table_name = 'official_financial'"""
        ).fetchone()[0]
        return bool(count)
    finally:
        con.close()


def _summary_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    coverage = payload["coverage"]
    return {
        "date_beijing": "2026-12-29",
        "ledger_rows": payload["ledger_rows"],
        "stocks_total": coverage["stocks_total"],
        "reports_total": coverage["reports_total"],
        "extracted_ok_reports": coverage["extracted_ok_reports"],
        "extraction_failed_reports": coverage["extraction_failed_reports"],
        "download_failed_reports": coverage["download_failed_reports"],
        "convert_failed_reports": coverage["convert_failed_reports"],
        "nonnull_total": coverage["nonnull_total"],
        "null_total": coverage["null_total"],
        "field_fill_rate_all_cells": coverage["field_fill_rate_all_cells"],
        "per_field": coverage["per_field"],
        "missing_reason_counts_all_rows": coverage["missing_reason_counts_all_rows"],
        "selection_method_counts_nonnull": coverage["selection_method_counts_nonnull"],
        "statement_counts_rows": coverage["statement_counts_rows"],
        "report_status_counts": coverage["report_status_reports"],
        "extractor": payload["extractor"],
        "certification_status": {"C4_certified": False, "certified_rows": 0},
    }


# --------------------------------------------------------------------------- #
# 1. dry-run / 2. import / 3. official never created
# --------------------------------------------------------------------------- #
def test_dry_run_plans_import_without_backup_write_or_lock(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = _run(importer, env, "--dry-run", report_name="dry.json")
    assert code == 0
    assert payload["status"] == "DRY_RUN_OK"
    assert payload["action"] == "import"
    assert payload["would_write"] is True
    assert payload["would_backup"] is True
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert payload["read_only"] is True
    assert payload["ledger_sha256"] == _sha256(env["ledger"])
    assert payload["ledger_rows"] == 18
    assert payload["coverage"]["stocks_total"] == 3
    assert payload["coverage"]["nonnull_total"] + payload["coverage"]["null_total"] == 18
    assert payload["coverage"]["null_total"] > 0
    assert payload["db_size_bytes_before_write"] == env["db_size_before"]
    assert payload["manifest_input"]["kind"] == "ledger_only"
    assert payload["certified_rows"] == 0
    assert payload["candidate_only"] is True
    assert payload["c4_loader_reads_candidate"] is False
    assert payload["c3_version_restatement_done"] is False
    assert payload["plan"][0] == "action=import"
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _candidate_count(env["db"]) == 0
    assert _official_present(env["db"]) is False
    assert not (env["db"].parent / ".value-dashboard.update.lock").exists()
    assert not (env["db"].parent / ".locks").exists()
    preview = Path(payload["backup_path_preview"])
    assert preview.name.startswith("tiny.PRE-OFFICIAL-CANDIDATE-")
    assert not preview.exists()
    output = capsys.readouterr().out
    assert "[dry-run] action=import" in output
    assert "wrote_db=False" in output


def test_import_writes_candidate_rows_manifest_backup_and_keeps_main_legacy(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    main_before = _main_snapshot(env["db"])
    legacy_before = _legacy_snapshot(env["db"])
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0, payload.get("error") or payload.get("failures")
    assert payload["status"] == "IMPORTED"
    assert payload["action"] == "import"
    assert payload["wrote_db"] is True
    assert payload["made_backup"] is True
    assert payload["write_lease_held"] is False
    assert payload["exit_code"] == 0
    assert payload["post_verify"]["status"] == "PASS"
    assert payload["in_txn_verify_status"] == "PASS"
    assert payload["dropped_objects"] == []
    assert payload["db_growth_bytes"] > 0
    assert payload["ledger_sha256"] == _sha256(env["ledger"])
    assert payload["ledger_rows"] == 18
    assert payload["official_financial_present_before"] is False
    assert payload["official_financial_present_after"] is False
    assert payload["certified_rows"] == 0
    assert payload["candidate_only"] is True
    assert payload["c4_loader_reads_candidate"] is False
    assert _sha256(env["db"]) != env["db_sha_before"]
    assert _official_present(env["db"]) is False

    # backup = exact pre-write DB snapshot
    backup = payload["backup"]
    backup_path = Path(backup["backup_path"])
    assert backup["reused_existing_backup"] is False
    assert backup["sha256_before_write"] == env["db_sha_before"]
    assert backup["sha256_backup"] == env["db_sha_before"]
    assert backup["hash_match"] is True
    assert backup["backup_size_bytes"] == env["db_size_before"]
    assert backup_path.is_file()
    assert _sha256(backup_path) == env["db_sha_before"]
    assert backup_path.parent == Path(env["backup_dir"]).resolve()
    assert backup_path.name.startswith("tiny.PRE-OFFICIAL-CANDIDATE-")
    assert backup_path.name.endswith(".duckdb")
    assert _backup_files(env) == [backup_path]
    assert not (env["db"].parent / ".value-dashboard.update.lock").exists()
    assert not (env["db"].parent / ".locks" / "db-write.lease.json").exists()

    # DB content: 18 rows, exact schema (60 ledger cols + 8 C4 extension NULLs +
    # imported_at), all certification flags FALSE, NULL values stay NULL + reason.
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        desc = con.execute("DESCRIBE backtest.official_financial_candidate").fetchall()
        assert [[str(row[0]), str(row[1])] for row in desc] == importer._table_schema()
        expected_columns = [*importer.LEDGER_COLUMNS, *importer.C4_EXTENSION_COLUMNS, "imported_at"]
        assert [str(row[0]) for row in desc] == expected_columns
        assert len(desc) == 69
        count = con.execute("SELECT COUNT(*) FROM backtest.official_financial_candidate").fetchone()[0]
        assert count == 18
        cert_bad = con.execute(
            """SELECT COUNT(*) FROM backtest.official_financial_candidate
               WHERE value_verified IS NOT FALSE OR time_verified IS NOT FALSE
                  OR version_verified IS NOT FALSE OR certified IS NOT FALSE"""
        ).fetchone()[0]
        assert cert_bad == 0
        null_rows = con.execute(
            """SELECT stock_code, field_name, value, missing_reason, report_status
               FROM backtest.official_financial_candidate WHERE value IS NULL"""
        ).fetchall()
        assert len(null_rows) == payload["coverage"]["null_total"]
        assert len(null_rows) > 0
        for _stock, _field, value, reason, _status in null_rows:
            assert value is None
            assert isinstance(reason, str) and reason.strip()
        zero_filled = con.execute(
            """SELECT COUNT(*) FROM backtest.official_financial_candidate
               WHERE value = 0 OR (value IS NULL AND missing_reason IS NULL)"""
        ).fetchone()[0]
        assert zero_filled == 0
        c4_nulls = con.execute(
            """SELECT COUNT(*) FROM backtest.official_financial_candidate
               WHERE available_at IS NOT NULL OR available_at_basis IS NOT NULL
                  OR certified_at IS NOT NULL OR reviewer IS NOT NULL
                  OR review_batch_id IS NOT NULL OR evidence_batch_id IS NOT NULL
                  OR quarantine_reason IS NOT NULL OR supersedes_version_no IS NOT NULL"""
        ).fetchone()[0]
        assert c4_nulls == 0
        distinct_ts = con.execute(
            "SELECT COUNT(DISTINCT imported_at) FROM backtest.official_financial_candidate"
        ).fetchone()[0]
        assert distinct_ts == 1
        unit_nonnull = con.execute(
            "SELECT COUNT(*) FROM backtest.official_financial_candidate WHERE unit = 'CNY'"
        ).fetchone()[0]
        assert unit_nonnull == 18
    finally:
        con.close()

    # manifest metadata complete and consistent
    manifest = _manifest(env["db"])
    assert set(importer.MANIFEST_REQUIRED_KEYS) <= set(manifest)
    assert manifest["schema_version"] == "official_financial_candidate_v1"
    assert manifest["builder"] == "scripts/import_official_financial.py"
    assert manifest["table_name"] == "official_financial_candidate"
    assert manifest["candidate_only"] == "true"
    assert manifest["c4_loader_reads_candidate"] == "false"
    assert manifest["official_financial_created"] == "false"
    assert manifest["c3_version_restatement_done"] == "false"
    assert manifest["independent_review_certified"] == "false"
    assert manifest["certified_rows"] == "0"
    assert manifest["ledger_sha256"] == _sha256(env["ledger"])
    assert manifest["ledger_bytes"] == str(env["ledger"].stat().st_size)
    assert manifest["ledger_rows"] == "18"
    assert manifest["extractor_version"] == payload["extractor"]["version"]
    assert manifest["extractor_sha256"] == payload["extractor"]["sha256"]
    assert manifest["generated_at"] == payload["generated_at"]
    assert manifest["ledger_path"] == str(env["ledger"].resolve())
    assert json.loads(manifest["coverage_json"]) == payload["coverage"]
    assert json.loads(manifest["coverage_json"])["stocks_total"] == 3
    assert json.loads(manifest["coverage_json"])["null_total"] > 0
    assert json.loads(manifest["coverage_json"])["per_field"]
    assert json.loads(manifest["coverage_json"])["missing_reason_counts_all_rows"]
    table_columns = json.loads(manifest["table_columns_json"])
    assert table_columns == expected_columns
    table_schema = json.loads(manifest["table_schema_json"])
    assert [item[0] for item in table_schema] == expected_columns
    assert ["value", "DOUBLE"] in table_schema
    assert ["report_date", "DATE"] in table_schema
    assert ["imported_at", "TIMESTAMP"] in table_schema
    declarations = json.loads(manifest["declarations_json"])
    assert "C4 loader" in declarations["c4_certification"]
    assert "not full-market" in declarations["scope"]
    assert json.loads(manifest["official_financial_state_json"]) == {
        "present_before": False,
        "present_after": False,
    }
    history = json.loads(manifest["ledger_history_json"])
    assert len(history) == 1
    assert history[0]["ledger_sha256"] == _sha256(env["ledger"])
    assert history[0]["imported_at"] == manifest["imported_at"]
    stored_main = json.loads(manifest["main_fingerprint_before_json"])
    stored_main_after = json.loads(manifest["main_fingerprint_after_json"])
    assert stored_main["fingerprint_sha256"] == payload["main_fingerprint_before"]
    assert stored_main_after["fingerprint_sha256"] == payload["main_fingerprint_before"]
    assert payload["main_comparison_before_after"]["equal"] is True
    assert payload["legacy_comparison_before_after"]["unchanged"] is True
    legacy_before_manifest = json.loads(manifest["legacy_backtest_objects_before_json"])
    legacy_after_manifest = json.loads(manifest["legacy_backtest_objects_after_json"])
    assert legacy_before_manifest == legacy_after_manifest
    assert sorted(legacy_before_manifest) == [
        "dataset_manifest",
        "extra_keep_me",
        "industry_panel_history",
        "industry_panel_manifest",
        "securities",
    ]
    verif = json.loads(manifest["import_verification_json"])
    assert verif["status"] == "PASS"
    assert verif["row_count_match"] is True
    assert verif["main_unchanged"] is True
    assert verif["legacy_backtest_objects_unchanged"] is True
    assert verif["official_financial_created"] is False
    assert verif["certified_rows"] == 0
    assert verif["certification_flags_all_false"] is True
    assert verif["candidate_table_fingerprint_sha256"] == payload["post_verify"][
        "table_fingerprint"
    ]["current"]["fingerprint_sha256"]
    assert manifest["table_fingerprint_json"] == json.dumps(
        payload["post_verify"]["table_fingerprint"]["current"], ensure_ascii=False, sort_keys=True
    )
    assert sorted(verif["legacy_objects_checked"]) == sorted(legacy_before_manifest)

    # old main + legacy backtest objects + extra object untouched
    assert _main_snapshot(env["db"]) == main_before
    assert _legacy_snapshot(env["db"]) == legacy_before
    assert payload["existing_state"]["extra_backtest_objects"] == ["extra_keep_me"]
    assert payload["existing_state"]["other_backtest_objects"] == [
        "dataset_manifest",
        "extra_keep_me",
        "industry_panel_history",
        "industry_panel_manifest",
        "securities",
    ]
    output = capsys.readouterr().out
    assert "IMPORT PASS" in output
    assert "NOT FOR CERTIFIED USE" in output


def test_preexisting_official_financial_table_is_never_modified_or_dropped(
    importer: Any, env: dict[str, Any]
) -> None:
    con = duckdb.connect(str(env["db"]))
    try:
        con.execute("CREATE TABLE backtest.official_financial (stock_code VARCHAR, marker VARCHAR)")
        con.execute("INSERT INTO backtest.official_financial VALUES ('600000', 'existing-marker')")
    finally:
        con.close()
    code, payload = _import(importer, env, report_name="import-with-official.json")
    assert code == 0, payload.get("error") or payload.get("failures")
    assert payload["status"] == "IMPORTED"
    assert payload["official_financial_present_before"] is True
    assert payload["official_financial_present_after"] is True
    manifest = _manifest(env["db"])
    assert manifest["official_financial_created"] == "false"
    assert json.loads(manifest["official_financial_state_json"]) == {
        "present_before": True,
        "present_after": True,
    }
    code, verify_payload = _verify(importer, env, report_name="verify-with-official.json")
    assert code == 0 and verify_payload["status"] == "PASS"
    assert verify_payload["official_financial"]["present_now"] is True
    # replace with another ledger must also leave the pre-existing official table untouched
    code, replaced = _import(
        importer,
        env,
        "--replace",
        ledger=env["ledger_v2"],
        report_name="replace-with-official.json",
    )
    assert code == 0 and replaced["status"] == "IMPORTED"
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        rows = con.execute("SELECT stock_code, marker FROM backtest.official_financial").fetchall()
    finally:
        con.close()
    assert rows == [("600000", "existing-marker")]


# --------------------------------------------------------------------------- #
# 4. verify-only
# --------------------------------------------------------------------------- #
def test_verify_only_passes_read_only_without_writing(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, first = _import(importer, env, report_name="import.json")
    assert code == 0 and first["status"] == "IMPORTED"
    db_sha_after_import = _sha256(env["db"])
    backups_before = _backup_files(env)
    manifest_before = _manifest(env["db"])
    code, payload = _verify(importer, env, report_name="verify.json")
    assert code == 0
    assert payload["status"] == "PASS"
    assert payload["mode"] == "verify-only"
    assert payload["read_only"] is True
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert payload["exit_code"] == 0
    assert payload["failures"] == []
    assert payload["cells"]["expected"] == 18
    assert payload["cells"]["db"] == 18
    assert payload["cells"]["mismatched_count"] == 0
    assert payload["cells"]["missing_count"] == 0
    assert payload["cells"]["extra_count"] == 0
    assert payload["cells"]["duplicate_key_count"] == 0
    assert payload["ledger_sha256"] == _sha256(env["ledger"])
    assert all(check["ok"] for check in payload["checks"])
    check_names = {check["name"] for check in payload["checks"]}
    assert {
        "cells_exact",
        "certification_flags_all_false",
        "manifest_integrity",
        "manifest_sections",
        "main_unchanged",
        "legacy_backtest_objects_unchanged",
        "official_financial_not_created",
        "import_verification",
        "ledger_file_sha",
    } <= check_names
    assert payload["official_financial"]["present_now"] is False
    assert _sha256(env["db"]) == db_sha_after_import
    assert _backup_files(env) == backups_before
    assert _manifest(env["db"]) == manifest_before
    output = capsys.readouterr().out
    assert "[verify] PASS" in output
    assert "candidate is uncertified" in output


def test_verify_only_fails_when_state_is_absent(importer: Any, env: dict[str, Any]) -> None:
    code, payload = _verify(importer, env, report_name="verify-absent.json")
    assert code == 1
    assert payload["status"] == "FAIL"
    assert payload["read_only"] is True
    assert payload["wrote_db"] is False
    assert "candidate_table_present" in payload["failures"]
    assert "manifest_table_present" in payload["failures"]
    assert "manifest_keys" in payload["failures"]
    assert payload["cells"]["db"] is None
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _candidate_count(env["db"]) == 0


# --------------------------------------------------------------------------- #
# 5. idempotent + tamper detection
# --------------------------------------------------------------------------- #
def test_second_import_is_idempotent_skip_without_rewrite_or_backup(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, first = _import(importer, env, report_name="import1.json")
    assert code == 0 and first["status"] == "IMPORTED"
    db_sha = _sha256(env["db"])
    backups = _backup_files(env)
    assert len(backups) == 1
    imported_at = first["imported_at"]
    code, second = _import(importer, env, report_name="import2.json")
    assert code == 0
    assert second["status"] == "IDEMPOTENT_SKIP"
    assert second["action"] == "skip_idempotent"
    assert second["wrote_db"] is False
    assert second["made_backup"] is False
    assert second["prior_verify"]["status"] == "PASS"
    assert second["imported_at"] == imported_at
    assert second["ledger_history"] == first["ledger_history"]
    assert _sha256(env["db"]) == db_sha
    assert _backup_files(env) == backups
    assert _manifest(env["db"])["imported_at"] == imported_at
    output = capsys.readouterr().out
    assert "IDEMPOTENT_SKIP" in output


def test_verify_detects_value_null_zero_and_certification_tamper(
    importer: Any, env: dict[str, Any]
) -> None:
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    con = duckdb.connect(str(env["db"]))
    try:
        nonnull = con.execute(
            """SELECT stock_code, report_date, field_name, value
               FROM backtest.official_financial_candidate
               WHERE value IS NOT NULL ORDER BY stock_code, field_name LIMIT 1"""
        ).fetchone()
        null_row = con.execute(
            """SELECT stock_code, report_date, field_name
               FROM backtest.official_financial_candidate
               WHERE value IS NULL ORDER BY stock_code, field_name LIMIT 1"""
        ).fetchone()
        assert nonnull is not None and null_row is not None
        stock, report_date, field, original_value = nonnull
        # 1) value tamper
        con.execute(
            """UPDATE backtest.official_financial_candidate SET value = value + 1.0
               WHERE stock_code = ? AND report_date = ? AND field_name = ?""",
            [stock, report_date, field],
        )
    finally:
        con.close()
    code, verify_payload = _verify(importer, env, report_name="verify-value.json")
    assert code == 1 and verify_payload["status"] == "FAIL"
    assert "cells_exact" in verify_payload["failures"]
    assert "table_fingerprint" in verify_payload["failures"]
    assert "import_verification" in verify_payload["failures"]
    assert verify_payload["cells"]["mismatched_count"] == 1
    mismatch = verify_payload["cells"]["mismatched"][0]
    assert mismatch["stock_code"] == stock
    assert "value" in mismatch["columns"]
    assert mismatch["actual"]["value"] == original_value + 1.0

    con = duckdb.connect(str(env["db"]))
    try:
        # restore
        con.execute(
            """UPDATE backtest.official_financial_candidate SET value = ?
               WHERE stock_code = ? AND report_date = ? AND field_name = ?""",
            [original_value, stock, report_date, field],
        )
    finally:
        con.close()
    code, restored = _verify(importer, env, report_name="verify-restored-value.json")
    assert code == 0 and restored["status"] == "PASS"

    con = duckdb.connect(str(env["db"]))
    try:
        null_stock, null_date, null_field = null_row
        # 2) NULL -> 0 tamper (the forbidden zero-fill)
        con.execute(
            """UPDATE backtest.official_financial_candidate SET value = 0
               WHERE stock_code = ? AND report_date = ? AND field_name = ?""",
            [null_stock, null_date, null_field],
        )
    finally:
        con.close()
    code, verify_payload = _verify(importer, env, report_name="verify-null-zero.json")
    assert code == 1 and verify_payload["status"] == "FAIL"
    assert "cells_exact" in verify_payload["failures"]
    assert verify_payload["cells"]["mismatched_count"] == 1
    mismatch = verify_payload["cells"]["mismatched"][0]
    assert "value" in mismatch["columns"]
    assert mismatch["expected"]["value"] is None
    assert mismatch["actual"]["value"] == 0.0

    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            """UPDATE backtest.official_financial_candidate SET value = NULL
               WHERE stock_code = ? AND report_date = ? AND field_name = ?""",
            [null_stock, null_date, null_field],
        )
        # 3) certification column -> TRUE tamper
        con.execute(
            """UPDATE backtest.official_financial_candidate
               SET certified = TRUE, value_verified = TRUE
               WHERE stock_code = ? AND report_date = ? AND field_name = ?""",
            [stock, report_date, field],
        )
    finally:
        con.close()
    code, verify_payload = _verify(importer, env, report_name="verify-cert-true.json")
    assert code == 1 and verify_payload["status"] == "FAIL"
    assert "certification_flags_all_false" in verify_payload["failures"]
    assert "cells_exact" in verify_payload["failures"]
    assert "table_fingerprint" in verify_payload["failures"]
    cert_check = next(
        check for check in verify_payload["checks"] if check["name"] == "certification_flags_all_false"
    )
    assert cert_check["details"]["certified_true_rows"] == 1
    assert cert_check["details"]["non_false_flag_rows"] == 2
    mismatch = verify_payload["cells"]["mismatched"][0]
    assert {"certified", "value_verified"} <= set(mismatch["columns"])

    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            """UPDATE backtest.official_financial_candidate
               SET certified = FALSE, value_verified = FALSE
               WHERE stock_code = ? AND report_date = ? AND field_name = ?""",
            [stock, report_date, field],
        )
    finally:
        con.close()
    code, restored = _verify(importer, env, report_name="verify-restored-cert.json")
    assert code == 0 and restored["status"] == "PASS"


def test_verify_detects_missing_row_and_manifest_sha_tamper(
    importer: Any, env: dict[str, Any]
) -> None:
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    expected_sha = _sha256(env["ledger"])
    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            "UPDATE backtest.official_financial_candidate_manifest SET value = 'deadbeef' "
            "WHERE key = 'ledger_sha256'"
        )
    finally:
        con.close()
    code, verify_payload = _verify(importer, env, report_name="verify-manifest.json")
    assert code == 1 and verify_payload["status"] == "FAIL"
    assert "manifest_integrity" in verify_payload["failures"]
    assert "ledger_file_sha" in verify_payload["failures"]
    assert "cells_exact" not in verify_payload["failures"]
    assert "table_fingerprint" not in verify_payload["failures"]
    assert verify_payload["cells"]["mismatched_count"] == 0
    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            "UPDATE backtest.official_financial_candidate_manifest SET value = ? "
            "WHERE key = 'ledger_sha256'",
            [expected_sha],
        )
    finally:
        con.close()
    code, restored = _verify(importer, env, report_name="verify-manifest-restored.json")
    assert code == 0 and restored["status"] == "PASS"

    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            """DELETE FROM backtest.official_financial_candidate
               WHERE stock_code = (SELECT MIN(stock_code) FROM backtest.official_financial_candidate)
                 AND field_name = 'short_loan'"""
        )
    finally:
        con.close()
    code, verify_payload = _verify(importer, env, report_name="verify-missing-row.json")
    assert code == 1 and verify_payload["status"] == "FAIL"
    assert "row_count" in verify_payload["failures"]
    assert "cells_exact" in verify_payload["failures"]
    assert verify_payload["cells"]["missing_count"] == 1


# --------------------------------------------------------------------------- #
# 6. different ledger -> conflict; --replace owns only its two tables
# --------------------------------------------------------------------------- #
def test_different_ledger_conflicts_and_replace_rebuilds_owned_only(
    importer: Any, env: dict[str, Any]
) -> None:
    code, first = _import(importer, env, report_name="import-v1.json")
    assert code == 0 and first["status"] == "IMPORTED"
    db_sha_after_v1 = _sha256(env["db"])
    backups_before = _backup_files(env)
    main_before = _main_snapshot(env["db"])
    legacy_before = _legacy_snapshot(env["db"])
    assert _sha256(env["ledger_v2"]) != _sha256(env["ledger"])

    # different ledger sha without --replace -> CONFLICT (3), no backup, no rewrite
    code, conflict = _import(importer, env, ledger=env["ledger_v2"], report_name="import-v2-conflict.json")
    assert code == 3
    assert conflict["status"] == "CONFLICT"
    assert conflict["wrote_db"] is False
    assert conflict["made_backup"] is False
    assert conflict["exit_code"] == 3
    assert any("different ledger sha256" in failure for failure in conflict["prior_verify_failures"])
    assert "official_financial_candidate" in conflict["hint"]
    assert _sha256(env["db"]) == db_sha_after_v1
    assert _backup_files(env) == backups_before
    assert _candidate_count(env["db"]) == 18

    # --replace with the new ledger rebuilds ONLY the two owned tables
    code, replaced = _import(
        importer,
        env,
        "--replace",
        ledger=env["ledger_v2"],
        report_name="import-v2-replace.json",
    )
    assert code == 0, replaced.get("error") or replaced.get("failures")
    assert replaced["status"] == "IMPORTED"
    assert replaced["action"] == "replace"
    assert replaced["wrote_db"] is True
    assert replaced["made_backup"] is True
    assert [item["name"] for item in replaced["dropped_objects"]] == [
        "official_financial_candidate",
        "official_financial_candidate_manifest",
    ]
    assert all(item["type"] == "BASE TABLE" for item in replaced["dropped_objects"])
    assert replaced["ledger_sha256"] == _sha256(env["ledger_v2"])
    assert replaced["backup"]["sha256_before_write"] == db_sha_after_v1
    assert replaced["backup"]["sha256_backup"] == db_sha_after_v1
    replaced_backup = Path(replaced["backup"]["backup_path"])
    assert replaced_backup.is_file()
    assert _sha256(replaced_backup) == db_sha_after_v1
    assert len(_backup_files(env)) == len(backups_before) + 1
    assert _candidate_count(env["db"]) == 18
    assert replaced["post_verify"]["status"] == "PASS"
    assert _official_present(env["db"]) is False

    # unrelated extra / legacy / main kept exactly
    assert _main_snapshot(env["db"]) == main_before
    assert _legacy_snapshot(env["db"]) == legacy_before
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        extra = con.execute("SELECT k FROM backtest.extra_keep_me").fetchall()
        manifest = {
            key: value
            for key, value in con.execute(
                "SELECT key, value FROM backtest.official_financial_candidate_manifest"
            ).fetchall()
        }
        target = con.execute(
            """SELECT stock_code, report_date, field_name, value
               FROM backtest.official_financial_candidate
               WHERE stock_code = (SELECT MIN(stock_code) FROM backtest.official_financial_candidate)
                 AND field_name = 'short_loan'"""
        ).fetchone()
    finally:
        con.close()
    assert target is not None
    con = duckdb.connect()
    try:
        expected_target = con.execute(
            f"""SELECT value FROM read_parquet('{_sql_path(env['ledger_v2'])}')
                WHERE stock_code = ? AND report_date = ? AND field_name = ?""",
            [target[0], target[1], target[2]],
        ).fetchone()
    finally:
        con.close()
    assert expected_target is not None
    assert target[3] == expected_target[0]
    assert extra == [("unrelated-extra-object",)]
    history = json.loads(manifest["ledger_history_json"])
    assert len(history) == 2
    assert {entry["ledger_sha256"] for entry in history} == {
        _sha256(env["ledger"]),
        _sha256(env["ledger_v2"]),
    }
    assert manifest["ledger_sha256"] == _sha256(env["ledger_v2"])
    assert manifest["ledger_rows"] == "18"

    # verify-only with v2 ledger PASS; with old v1 ledger FAIL (ledger sha differs)
    db_sha_after_v2 = _sha256(env["db"])
    code, verify_v2 = _verify(importer, env, ledger=env["ledger_v2"], report_name="verify-v2.json")
    assert code == 0 and verify_v2["status"] == "PASS"
    code, verify_v1 = _verify(importer, env, ledger=env["ledger"], report_name="verify-v1-stale.json")
    assert code == 1 and verify_v1["status"] == "FAIL"
    assert "ledger_file_sha" in verify_v1["failures"]
    assert "manifest_integrity" in verify_v1["failures"]
    assert _sha256(env["db"]) == db_sha_after_v2  # read-only verify left the DB as-is


# --------------------------------------------------------------------------- #
# 7. lock / backup failure / explicit backup path
# --------------------------------------------------------------------------- #
def test_write_lock_held_exits_4_without_write_or_backup(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    from app.core.storage.update_lock import exclusive_update

    lock_file = env["db"].parent / ".value-dashboard.update.lock"
    with exclusive_update(env["db"]):
        assert lock_file.exists()
        code, payload = _import(importer, env, report_name="import-locked.json")
    assert code == 4
    assert payload["status"] == "LOCKED"
    assert payload["exit_code"] == 4
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert "write lock is already active" in payload["error"]
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _candidate_count(env["db"]) == 0
    assert not (env["db"].parent / ".value-dashboard.update.lock").exists()
    assert not (env["db"].parent / ".locks" / "db-write.lease.json").exists()
    output = capsys.readouterr().out
    assert "LOCKED (DB NOT written)" in output


def test_backup_failure_exits_4_and_never_writes(
    importer: Any, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise importer.StateConflictError("insufficient free disk for backup: test")

    monkeypatch.setattr(importer, "_ensure_backup", _boom)
    code, payload = _import(importer, env, report_name="import-backup-fail.json")
    assert code == 4
    assert payload["status"] == "BACKUP_FAILED"
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert "insufficient free disk" in payload["error"]
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _candidate_count(env["db"]) == 0
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        manifest_tables = con.execute(
            """SELECT COUNT(*) FROM information_schema.tables
               WHERE table_schema = 'backtest'
                 AND table_name = 'official_financial_candidate_manifest'"""
        ).fetchone()[0]
    finally:
        con.close()
    assert manifest_tables == 0


def test_explicit_backup_path_reused_and_mismatched_snapshot_refused(
    importer: Any, env: dict[str, Any]
) -> None:
    code, first = _import(importer, env, report_name="import.json")
    assert code == 0 and first["status"] == "IMPORTED"
    reused_path = env["tmp"] / "explicit-snapshot.duckdb"
    shutil.copyfile(env["db"], reused_path)
    current_sha = _sha256(env["db"])
    assert _sha256(reused_path) == current_sha

    # existing explicit backup whose sha equals the current DB is reused (not overwritten)
    code, payload = _import(
        importer,
        env,
        "--replace",
        "--backup-path",
        str(reused_path),
        report_name="import-reuse.json",
    )
    assert code == 0 and payload["status"] == "IMPORTED"
    assert payload["backup"]["reused_existing_backup"] is True
    assert payload["backup"]["sha256_before_write"] == current_sha
    assert payload["backup"]["sha256_backup"] == current_sha
    assert _sha256(reused_path) == current_sha

    # an existing explicit backup with a different sha is refused -> exit 4, no write
    db_sha_now = _sha256(env["db"])
    stale_backup = Path(first["backup"]["backup_path"])
    assert stale_backup.is_file()
    assert _sha256(stale_backup) != db_sha_now
    code, refused = _import(
        importer,
        env,
        "--replace",
        "--backup-path",
        str(stale_backup),
        report_name="import-refuse.json",
    )
    assert code == 4
    assert refused["status"] == "BACKUP_FAILED"
    assert refused["made_backup"] is False
    assert "existing backup" in refused["error"]
    assert _sha256(env["db"]) == db_sha_now


# --------------------------------------------------------------------------- #
# 8. missing/corrupt/bad-schema/contract-violating ledgers
# --------------------------------------------------------------------------- #
def test_missing_corrupt_bad_schema_and_contract_violating_ledgers_exit_2(
    importer: Any, env: dict[str, Any]
) -> None:
    tmp = Path(env["tmp"])
    # 1) missing ledger file
    code, payload = _import(
        importer, env, ledger=tmp / "does-not-exist.parquet", report_name="missing-ledger.json"
    )
    assert code == 2
    assert payload["status"] == "LEDGER_INVALID"
    assert "ledger 不存在" in payload["error"]
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []

    # 2) corrupt parquet (not a parquet file at all)
    corrupt = tmp / "corrupt.parquet"
    corrupt.write_bytes(b"this is not a parquet file")
    code, payload = _import(importer, env, ledger=corrupt, report_name="corrupt-ledger.json")
    assert code == 2
    assert payload["status"] == "LEDGER_INVALID"
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _candidate_count(env["db"]) == 0

    # 3) parquet with wrong schema (one ledger column missing)
    bad_schema = tmp / "bad-schema.parquet"
    cols_without = [c for c in importer.LEDGER_COLUMNS if c != "review_status"]
    select_sql = ", ".join(f'"{c}"' for c in cols_without)
    con = duckdb.connect()
    try:
        con.execute(
            f"COPY (SELECT {select_sql} FROM read_parquet('{_sql_path(env['ledger'])}')) "
            f"TO '{_sql_path(bad_schema)}' (FORMAT PARQUET)"
        )
    finally:
        con.close()
    code, payload = _import(importer, env, ledger=bad_schema, report_name="bad-schema-ledger.json")
    assert code == 2
    assert payload["status"] == "LEDGER_INVALID"
    assert "schema mismatch" in payload["error"]
    assert _sha256(env["db"]) == env["db_sha_before"]

    # 4) contract violation: certification column TRUE in the ledger
    cert_true = tmp / "cert-true.parquet"
    con = duckdb.connect()
    try:
        con.execute(f"CREATE TABLE t AS SELECT * FROM read_parquet('{_sql_path(env['ledger'])}')")
        stock = con.execute("SELECT MIN(stock_code) FROM t").fetchone()[0]
        con.execute("UPDATE t SET certified = TRUE WHERE stock_code = ?", [stock])
        con.execute(f"COPY t TO '{_sql_path(cert_true)}' (FORMAT PARQUET)")
    finally:
        con.close()
    code, payload = _import(importer, env, ledger=cert_true, report_name="cert-true-ledger.json")
    assert code == 2
    assert payload["status"] == "LEDGER_INVALID"
    assert "certification columns" in payload["error"]
    assert "must all be FALSE" in payload["error"]
    assert _backup_files(env) == []

    # 5) contract violation: NULL value without missing_reason
    no_reason = tmp / "null-no-reason.parquet"
    con = duckdb.connect()
    try:
        con.execute(f"CREATE TABLE t AS SELECT * FROM read_parquet('{_sql_path(env['ledger'])}')")
        nulls = con.execute("SELECT COUNT(*) FROM t WHERE value IS NULL").fetchone()[0]
        assert nulls > 0
        con.execute("UPDATE t SET missing_reason = NULL WHERE value IS NULL")
        con.execute(f"COPY t TO '{_sql_path(no_reason)}' (FORMAT PARQUET)")
    finally:
        con.close()
    code, payload = _import(importer, env, ledger=no_reason, report_name="null-no-reason-ledger.json")
    assert code == 2
    assert payload["status"] == "LEDGER_INVALID"
    assert "missing_reason" in payload["error"]
    assert _backup_files(env) == []
    assert _candidate_count(env["db"]) == 0
    assert _sha256(env["db"]) == env["db_sha_before"]

    # 6) verify-only with missing ledger -> exit 2, read-only
    code, payload = _verify(importer, env, ledger=tmp / "does-not-exist.parquet", report_name="verify-missing-ledger.json")
    assert code == 2
    assert payload["status"] == "FAIL"
    assert payload["read_only"] is True
    assert _sha256(env["db"]) == env["db_sha_before"]


# --------------------------------------------------------------------------- #
# 9. optional summary manifest cross-check + default discovery
# --------------------------------------------------------------------------- #
def test_summary_manifest_cross_check_default_discovery_and_sha_verification(
    importer: Any, env: dict[str, Any], tmp_path: Path
) -> None:
    code, dry = _run(importer, env, "--dry-run", report_name="dry-summary.json")
    assert code == 0 and dry["manifest_input"]["kind"] == "ledger_only"
    summary = _summary_from_payload(dry)
    summary_path = tmp_path / "summary_mini.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # default sibling summary_mini.json is discovered, cross-checked and recorded
    code, imported = _import(importer, env, report_name="import-summary.json")
    assert code == 0, imported.get("error") or imported.get("failures")
    assert imported["status"] == "IMPORTED"
    assert imported["manifest_input"]["kind"] == "summary_file"
    assert imported["manifest_input"]["sha256"] == _sha256(summary_path)
    manifest = _manifest(env["db"])
    stored_summary = json.loads(manifest["summary_input_json"])
    assert stored_summary["kind"] == "summary_file"
    assert stored_summary["path"] == str(summary_path.resolve())
    assert stored_summary["sha256"] == _sha256(summary_path)

    code, verified = _verify(importer, env, report_name="verify-summary.json")
    assert code == 0 and verified["status"] == "PASS"
    assert verified["summary_input"]["rechecked"] is True
    assert verified["summary_input"]["current_summary_path"] == str(summary_path)

    # tampered summary file -> verify fails (sha mismatch), not exit 2
    tampered = dict(summary)
    tampered["nonnull_total"] = summary["nonnull_total"] + 1
    summary_path.write_text(json.dumps(tampered, ensure_ascii=False, indent=2), encoding="utf-8")
    code, verify_bad = _verify(importer, env, report_name="verify-summary-tamper.json")
    assert code == 1 and verify_bad["status"] == "FAIL"
    assert "manifest_summary_input" in verify_bad["failures"]

    # normal import with the inconsistent summary -> exit 2 before any write/backup
    db_sha = _sha256(env["db"])
    backups = _backup_files(env)
    code, payload = _import(importer, env, report_name="import-summary-bad.json")
    assert code == 2
    assert payload["status"] == "MANIFEST_INVALID"
    assert "inconsistent with ledger" in payload["error"]
    assert "nonnull_total" in payload["error"]
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert _sha256(env["db"]) == db_sha
    assert _backup_files(env) == backups

    # explicit missing/inconsistent manifest on a fresh DB -> exit 2, no write
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    env2 = {
        **env,
        "db": tmp_path / "db2" / "tiny.duckdb",
        "backup_dir": tmp_path / "backups2",
    }
    env2["db"].parent.mkdir()
    _make_db(env2["db"])
    env2["db_sha_before"] = _sha256(env2["db"])
    env2["db_size_before"] = env2["db"].stat().st_size
    bad = dict(summary)
    bad["per_field"] = dict(summary["per_field"])
    first_field = sorted(bad["per_field"])[0]
    bad["per_field"][first_field] = dict(bad["per_field"][first_field])
    bad["per_field"][first_field]["nonnull"] = bad["per_field"][first_field]["nonnull"] + 7
    bad_path = tmp_path / "bad-summary.json"
    bad_path.write_text(json.dumps(bad, ensure_ascii=False, indent=2), encoding="utf-8")
    code, payload = _import(
        importer, env2, manifest=bad_path, report_name="import-explicit-bad.json"
    )
    assert code == 2
    assert payload["status"] == "MANIFEST_INVALID"
    assert "per_field" in payload["error"]
    assert _candidate_count(env2["db"]) == 0
    assert _backup_files(env2) == []
    assert _sha256(env2["db"]) == env2["db_sha_before"]

    code, payload = _import(
        importer,
        env2,
        manifest=tmp_path / "missing-summary.json",
        report_name="import-explicit-missing.json",
    )
    assert code == 2
    assert payload["status"] == "MANIFEST_INVALID"
    assert "file not found" in payload["error"]
    assert _candidate_count(env2["db"]) == 0
    assert _backup_files(env2) == []


# --------------------------------------------------------------------------- #
# 10. CLI mutual exclusion
# --------------------------------------------------------------------------- #
def test_cli_mutually_exclusive_flags_exit_2(importer: Any) -> None:
    with pytest.raises(SystemExit) as excinfo:
        importer.main(["--verify-only", "--replace"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        importer.main(["--verify-only", "--dry-run"])
    assert excinfo.value.code == 2


# --------------------------------------------------------------------------- #
# 11. v4 ledger extra metadata column tolerance
# --------------------------------------------------------------------------- #
def test_v4_extra_c3_watch_update_before_column_is_tolerated_other_extra_rejected(
    importer: Any, env: dict[str, Any]
) -> None:
    """v4 ledger adds ``c3_watch_update_before``; tolerate/ignore it, still reject unknown columns."""
    tmp = Path(env["tmp"])
    src = env["ledger"]
    ledger = tmp / "ledger_v4_extra.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            f"COPY (SELECT *, TRUE AS c3_watch_update_before FROM read_parquet('{_sql_path(src)}')) "
            f"TO '{_sql_path(ledger)}' (FORMAT PARQUET)"
        )
    finally:
        con.close()
    code, payload = _import(importer, env, ledger=ledger, report_name="v4-extra-import.json")
    assert code == 0, payload
    assert payload["status"] == "IMPORTED"
    assert _candidate_count(env["db"]) == 18
    code2, payload2 = _verify(importer, env, ledger=ledger, report_name="v4-extra-verify.json")
    assert code2 == 0, payload2
    assert payload2["status"] == "PASS"

    bad = tmp / "ledger_unknown_extra.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            f"COPY (SELECT *, TRUE AS unknown_extra_col FROM read_parquet('{_sql_path(src)}')) "
            f"TO '{_sql_path(bad)}' (FORMAT PARQUET)"
        )
    finally:
        con.close()
    code3, payload3 = _run(importer, env, "--dry-run", ledger=bad, report_name="unknown-extra.json")
    assert code3 == 2, payload3
    assert payload3["status"] == "LEDGER_INVALID"
    assert "unknown_extra_col" in payload3.get("error", "")
