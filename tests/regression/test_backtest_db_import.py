"""D1 regression tests for ``scripts/import_backtest_db.py`` (2026-12-18 backtest delivery).

Everything runs on a tiny temporary DuckDB + tiny parquet staging fixture; the formal
database is never opened or written. Covers:

* import builds the 11 ``backtest`` tables + ``dataset_manifest`` with same columns/types
  as parquet, real source sha256/row counts, staging audit (actions overlay + terminal
  settlements), import-time verification evidence and a verified pre-write backup;
* second run is an idempotent no-op (no rewrite, no new backup);
* ``--verify-only`` is read-only and catches: row-content tamper, row-count tamper,
  manifest sha tamper, source-parquet change, old ``main`` table drift, missing manifest;
* ``--replace`` drops/rebuilds ONLY objects inside the ``backtest`` schema; ``main`` stays
  identical and the backup is the exact pre-replace DB snapshot;
* ``--dry-run`` never writes/backups; bad staging contract aborts before any backup/write;
* a mismatched explicit ``--backup-path`` is refused (no write without a valid backup).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "import_backtest_db.py"

TABLES = (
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
REQUIRED_MANIFEST_KEYS = {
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
}
OLD_MAIN_OBJECTS = {"legacy_holdings", "legacy_daily", "legacy_view", "legacy_view2"}

# table -> (column DDL, rows). Includes TIMESTAMP_NS, BOOLEAN, DATE, BIGINT, nullable
# columns so the column-type parity check is exercised across DuckDB types.
TABLE_SPECS: dict[str, tuple[str, list[tuple[Any, ...]]]] = {
    "prices": (
        "stock_code VARCHAR, date DATE, close DOUBLE, volume DOUBLE, is_st INTEGER",
        [
            ("000001", date(2024, 1, 2), 10.5, 100.0, 0),
            ("000001", date(2024, 1, 3), 10.7, 120.0, 0),
            ("000002", date(2024, 1, 2), 20.0, 50.0, 1),
        ],
    ),
    "securities": (
        "stock_code VARCHAR, name VARCHAR, exchange VARCHAR, listing_date DATE, is_listed BOOLEAN",
        [
            ("000001", "平安银行", "SZ", date(1991, 4, 3), True),
            ("000002", "万科A", "SZ", date(1991, 1, 29), False),
        ],
    ),
    "actions": (
        "stock_code VARCHAR, event_date DATE, cash_per_share DOUBLE, bonus_per_share DOUBLE, status VARCHAR",
        [
            ("000001", date(2024, 6, 1), 0.5, 0.0, "confirmed"),
            ("000002", date(2024, 6, 2), 0.0, 1.0, "confirmed"),
        ],
    ),
    "terminals": (
        "stock_code VARCHAR, name VARCHAR, is_listed BOOLEAN, settlement_status VARCHAR, "
        "settlement_type VARCHAR, offer_price DOUBLE",
        [
            ("000001", "A", True, "settled", "swap_merger", None),
            ("000002", "B", False, "settled", "cash_offer", 3.5),
            ("000003", "C", False, "unresolved", None, None),
            ("000004", "D", False, "missing", None, None),
        ],
    ),
    "financial": (
        "stock_code VARCHAR, statement VARCHAR, report_date DATE, field_name VARCHAR, value DOUBLE, "
        "available_at TIMESTAMP, version_key VARCHAR, revision_kind VARCHAR",
        [
            ("000001", "income", date(2023, 12, 31), "net_profit", 100.0, "2024-03-10 08:00:00", "v1", "original"),
            ("000001", "income", date(2023, 12, 31), "net_profit", 105.0, "2024-03-11 08:00:00", "v2", "revision"),
        ],
    ),
    "industry": (
        "stock_code VARCHAR, report_date TIMESTAMP_NS, taxonomy VARCHAR, level1_name VARCHAR, certified BOOLEAN",
        [
            ("000001", "2023-12-31 00:00:00", "csrc_2012", "银行", False),
            ("000002", "2023-12-31 00:00:00", "csrc_2012", "房地产", False),
        ],
    ),
    "shares": (
        "stock_code VARCHAR, effective_date DATE, total_shares DOUBLE",
        [
            ("000001", date(2024, 1, 1), 1000.0),
            ("000002", date(2024, 1, 1), 2000.0),
        ],
    ),
    "benchmark": (
        "index_code VARCHAR, trade_date DATE, close DOUBLE, is_total_return BOOLEAN",
        [
            ("000300", date(2024, 1, 2), 3000.0, True),
            ("000300", date(2024, 1, 3), 3010.0, True),
        ],
    ),
    "benchmark_price": (
        "index_code VARCHAR, trade_date DATE, open DOUBLE, close DOUBLE",
        [
            ("000300", date(2024, 1, 2), 2990.0, 3000.0),
            ("000300", date(2024, 1, 3), 3005.0, 3010.0),
        ],
    ),
    "benchmark_proxy": (
        "index_code VARCHAR, trade_date DATE, close DOUBLE, is_proxy BOOLEAN",
        [("000300", date(2024, 1, 2), 3000.0, True)],
    ),
    "annual_metric_supplement": (
        "stock_code VARCHAR, target_year BIGINT, available_at TIMESTAMP_NS, roe DOUBLE, source VARCHAR",
        [
            ("000001", 2023, "2024-03-10 08:00:00", 0.12, "test"),
            ("000002", 2023, "2024-03-10 08:00:00", 0.08, "test"),
        ],
    ),
}


def _load_importer() -> Any:
    spec = importlib.util.spec_from_file_location("import_backtest_db_under_test", SCRIPT_PATH)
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
    return "'" + path.as_posix().replace("'", "''") + "'"


def _make_parquet(path: Path, columns_sql: str, rows: list[tuple[Any, ...]]) -> None:
    con = duckdb.connect()
    try:
        con.execute(f"CREATE TABLE t ({columns_sql})")
        if rows:
            placeholders = ", ".join(["?"] * len(rows[0]))
            con.executemany(f"INSERT INTO t VALUES ({placeholders})", rows)
        con.execute(f"COPY t TO {_sql_path(path)} (FORMAT PARQUET)")
    finally:
        con.close()


def _write_staging_manifests(staging: Path) -> None:
    actions_sha = _sha256(staging / "actions.parquet")
    overlay = {
        "present": True,
        "source": "unit-test overlay",
        "sources": [
            {"name": "cninfo_official", "rows": 1},
            {"name": "sina_public", "rows": 1},
            {"name": "placeholder", "rows": 0},
        ],
        "rule": "test rule",
        "overrides": 1,
        "same": 0,
        "override": 1,
        "holder_skips": 0,
        "fetched_codes": 2,
        "official_rows": 2,
        "official_sha256": "0" * 64,
        "staging_actions_sha256": actions_sha,
        "cninfo": {"rows": 1},
        "sina": {"rows": 1},
        "holder_class_dividends": {"rows": 0},
        "placeholder_dedup": {"rows": 0},
    }
    (staging / "actions_official_overlay_manifest.json").write_text(
        json.dumps(overlay, ensure_ascii=False), encoding="utf-8"
    )
    terminal = {
        "present": True,
        "policy": "unit-test policy",
        "terminals_sha256": _sha256(staging / "terminals.parquet"),
        "n_total": 4,
        "n_settled_override": 2,
        "n_swap": 1,
        "n_cash_offer": 1,
        "n_left_missing": 2,
        "settled": [{"stock_code": "000001"}, {"stock_code": "000002"}],
        "sources": "unit-test fixture",
    }
    (staging / "terminal_settlements_manifest.json").write_text(
        json.dumps(terminal, ensure_ascii=False), encoding="utf-8"
    )


def _make_db(db_path: Path) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE main.legacy_holdings (stock_code VARCHAR, weight DOUBLE)")
        con.execute(
            "INSERT INTO main.legacy_holdings VALUES ('000001', 0.5), ('000002', 0.25)"
        )
        con.execute(
            "CREATE TABLE main.legacy_daily AS "
            "SELECT '000001' AS stock_code, DATE '2024-01-02' AS trade_date, 10.5 AS close"
        )
        con.execute(
            "CREATE VIEW main.legacy_view AS "
            "SELECT stock_code, weight FROM main.legacy_holdings WHERE weight > 0.1"
        )
        con.execute("CREATE VIEW main.legacy_view2 AS SELECT * FROM main.legacy_daily")
    finally:
        con.close()


@pytest.fixture()
def env(tmp_path: Path) -> dict[str, Any]:
    staging = tmp_path / "staging"
    staging.mkdir()
    for table, (columns_sql, rows) in TABLE_SPECS.items():
        _make_parquet(staging / f"{table}.parquet", columns_sql, rows)
    _write_staging_manifests(staging)
    (staging / "build-summary.json").write_text(
        json.dumps({"note": "tiny fixture", "tables": len(TABLE_SPECS)}), encoding="utf-8"
    )
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    db = db_dir / "tiny.duckdb"
    _make_db(db)
    return {
        "tmp": tmp_path,
        "staging": staging,
        "db": db,
        "backup_dir": tmp_path / "backups",
        "db_sha_before": _sha256(db),
        "db_size_before": db.stat().st_size,
    }


def _run(
    importer: Any, env: dict[str, Any], *extra: str, report_name: str
) -> tuple[int, str, dict[str, Any]]:
    report = Path(env["tmp"]) / report_name
    code = importer.main(
        [
            "--db-path",
            str(env["db"]),
            "--staging-dir",
            str(env["staging"]),
            "--report",
            str(report),
            *extra,
        ]
    )
    payload = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    return code, payload


def _import(importer: Any, env: dict[str, Any], *extra: str, report_name: str = "import.json"):
    args = ["--backup-dir", str(env["backup_dir"]), *extra]
    return _run(importer, env, *args, report_name=report_name)


def _verify(importer: Any, env: dict[str, Any], *extra: str, report_name: str = "verify.json"):
    return _run(importer, env, "--verify-only", *extra, report_name=report_name)


def _read_manifest(db_path: Path) -> dict[str, str]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute("SELECT key, value FROM backtest.dataset_manifest").fetchall()
        return {str(key): value for key, value in rows}
    finally:
        con.close()


def _backup_files(env: dict[str, Any]) -> list[Path]:
    backup_dir = Path(env["backup_dir"])
    if not backup_dir.is_dir():
        return []
    return sorted(backup_dir.glob("*.duckdb"))


def _main_snapshot(db_path: Path) -> dict[str, Any]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return {
            "holdings": con.execute(
                "SELECT stock_code, weight FROM main.legacy_holdings ORDER BY stock_code"
            ).fetchall(),
            "view_rows": con.execute("SELECT COUNT(*) FROM main.legacy_view").fetchone()[0],
            "view2_rows": con.execute("SELECT COUNT(*) FROM main.legacy_view2").fetchone()[0],
        }
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 1. import: tables, manifest, audit, backup
# --------------------------------------------------------------------------- #
def test_import_builds_11_tables_manifest_audit_and_backup(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, rep = _import(importer, env, report_name="import-full.json")
    out = capsys.readouterr().out
    assert code == 0, out
    assert rep["status"] == "IMPORTED" and rep["action"] == "import"
    assert rep["wrote_db"] is True and rep["made_backup"] is True
    assert rep["post_verify"]["status"] == "PASS"
    assert "IMPORT PASS" in out

    manifest = _read_manifest(env["db"])
    assert set(manifest) >= REQUIRED_MANIFEST_KEYS
    assert len(manifest) == len(REQUIRED_MANIFEST_KEYS) + 1  # + source_build_summary_json
    assert manifest["schema_version"] == "backtest-schema-v1"
    assert manifest["builder"] == "scripts/import_backtest_db.py"
    assert manifest["source_staging_dir"] == str(env["staging"].resolve())
    assert manifest["source_staging_name"] == "staging"
    assert manifest["imported_at"] == rep["imported_at"]

    shas = json.loads(manifest["source_table_sha256_json"])
    counts = json.loads(manifest["row_counts_json"])
    schemas = json.loads(manifest["table_schemas_json"])
    assert set(shas) == set(TABLES) and set(counts) == set(TABLES) and set(schemas) == set(TABLES)
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        backtest_objects = {
            str(name): str(kind)
            for name, kind in con.execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = 'backtest' ORDER BY table_name"
            ).fetchall()
        }
        assert set(backtest_objects) == set(TABLES) | {"dataset_manifest"}
        assert manifest["source_manifest_json"]  # non-empty
        for table in TABLES:
            parquet = env["staging"] / f"{table}.parquet"
            expected_rows = len(TABLE_SPECS[table][1])
            assert shas[table] == _sha256(parquet)
            assert counts[table] == expected_rows
            db_rows = con.execute(f"SELECT COUNT(*) FROM backtest.{table}").fetchone()[0]
            assert db_rows == expected_rows
            db_desc = [
                [str(row[0]), str(row[1])]
                for row in con.execute(f"DESCRIBE backtest.{table}").fetchall()
            ]
            live_desc = [
                [str(row[0]), str(row[1])]
                for row in con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet({_sql_path(parquet)})"
                ).fetchall()
            ]
            assert db_desc == live_desc == schemas[table], table
            assert {column[1] for column in db_desc} <= {
                "DATE",
                "VARCHAR",
                "DOUBLE",
                "INTEGER",
                "BOOLEAN",
                "TIMESTAMP",
                "TIMESTAMP_NS",
                "BIGINT",
            }
        assert any(col[1] == "TIMESTAMP_NS" for col in schemas["annual_metric_supplement"])
        assert any(col[1] == "TIMESTAMP_NS" for col in schemas["industry"])
        # main old objects still exactly the 4 fixture objects
        main_objects = {
            str(name): str(kind)
            for name, kind in con.execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = 'main' ORDER BY table_name"
            ).fetchall()
        }
        assert set(main_objects) == OLD_MAIN_OBJECTS
    finally:
        con.close()

    source_manifest = json.loads(manifest["source_manifest_json"])
    assert source_manifest["layout"] == "backtest-staging"
    assert source_manifest["staging_root"] == str(env["staging"].resolve())
    assert source_manifest["annual_metric_supplement_file"] == {
        "path": "annual_metric_supplement.parquet",
        "sha256": shas["annual_metric_supplement"],
    }
    overlay = source_manifest["actions_official_overlay"]
    assert overlay["file"] == "actions_official_overlay_manifest.json"
    assert overlay["manifest_sha256"] == _sha256(
        env["staging"] / "actions_official_overlay_manifest.json"
    )
    assert overlay["actions_sha256"] == shas["actions"]
    assert overlay["hash_verified"] is True
    assert overlay["overrides"] == 1 and overlay["same"] == 0 and overlay["override"] == 1
    assert overlay["source"] == "unit-test overlay" and len(overlay["sources"]) == 3
    assert overlay["rule"] == "test rule"
    terminals = source_manifest["terminal_settlements"]
    assert terminals["file"] == "terminal_settlements_manifest.json"
    assert terminals["manifest_sha256"] == _sha256(
        env["staging"] / "terminal_settlements_manifest.json"
    )
    assert terminals["terminals_sha256"] == shas["terminals"]
    assert terminals["hash_verified"] is True and terminals["counts_verified"] is True
    assert terminals["n_total"] == 4 and terminals["n_settled_override"] == 2
    assert terminals["n_swap"] == 1 and terminals["n_cash_offer"] == 1
    assert terminals["n_left_missing"] == 2
    assert terminals["settled"] == [{"stock_code": "000001"}, {"stock_code": "000002"}]
    assert terminals["policy"] == "unit-test policy"

    verification = json.loads(manifest["import_verification_json"])
    for flag in (
        "hash_verified",
        "source_sha256_match",
        "row_count_match",
        "schema_match",
        "old_tables_unchanged",
        "actions_overlay_hash_verified",
        "terminal_settlements_counts_verified",
    ):
        assert verification[flag] is True, flag
    assert all(verification["per_table"][table]["match"] is True for table in TABLES)
    assert verification["per_table"]["prices"]["db_rows"] == 3
    assert verification["old_tables_comparison"]["equal"] is True

    old = json.loads(manifest["old_tables_fingerprint_json"])
    assert {item["name"] for item in old["objects"]} == OLD_MAIN_OBJECTS
    assert old["object_count"] == 4 and old["base_table_count"] == 2 and old["view_count"] == 2
    holdings = next(item for item in old["objects"] if item["name"] == "legacy_holdings")
    assert holdings["row_count"] == 2 and holdings["type"] == "BASE TABLE"
    assert [column["name"] for column in holdings["columns"]] == ["stock_code", "weight"]
    assert holdings["sql_sha256"] and len(holdings["sql_sha256"]) == 64
    assert old["fingerprint_sha256"] == rep["old_tables_before_fingerprint_sha256"]
    assert old["fingerprint_sha256"] == rep["old_tables_after_fingerprint_sha256"]

    backup = rep["backup"]
    assert backup["reused_existing_backup"] is False and backup["hash_match"] is True
    assert backup["sha256_before_write"] == env["db_sha_before"]
    assert backup["sha256_backup"] == env["db_sha_before"]
    assert backup["backup_size_bytes"] == env["db_size_before"]
    backup_path = Path(backup["backup_path"])
    assert backup_path.is_file() and _sha256(backup_path) == env["db_sha_before"]
    assert backup_path.parent == env["backup_dir"]
    # backup is the exact PRE-write DB: main only, no backtest schema
    bcon = duckdb.connect(str(backup_path), read_only=True)
    try:
        schemas_in_backup = {
            row[0]
            for row in bcon.execute(
                "SELECT schema_name FROM information_schema.schemata"
            ).fetchall()
        }
        assert "backtest" not in schemas_in_backup
        assert bcon.execute("SELECT COUNT(*) FROM main.legacy_holdings").fetchone()[0] == 2
    finally:
        bcon.close()
    assert rep["db_size_bytes_after"] >= rep["db_size_bytes_before"]
    assert rep["timings"]["total_seconds"] > 0
    assert {"ctas_seconds", "checkpoint_seconds", "write_transaction_seconds"} <= set(
        rep["timings"]
    )


# --------------------------------------------------------------------------- #
# 2. idempotency
# --------------------------------------------------------------------------- #
def test_second_import_is_idempotent_no_op(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, first = _import(importer, env, report_name="first.json")
    capsys.readouterr()
    assert code == 0 and first["status"] == "IMPORTED"
    manifest_before = _read_manifest(env["db"])
    stat_before = env["db"].stat()
    backups_before = _backup_files(env)

    code, second = _import(importer, env, report_name="second.json")
    out = capsys.readouterr().out
    assert code == 0, out
    assert second["status"] == "IDEMPOTENT_SKIP"
    assert second["wrote_db"] is False and second["made_backup"] is False
    assert "IDEMPOTENT_SKIP" in out
    assert "backup" not in second
    assert _read_manifest(env["db"]) == manifest_before
    stat_after = env["db"].stat()
    assert (stat_after.st_mtime_ns, stat_after.st_size) == (
        stat_before.st_mtime_ns,
        stat_before.st_size,
    )
    assert _backup_files(env) == backups_before
    assert second["prior_verify"]["status"] == "PASS"


# --------------------------------------------------------------------------- #
# 3. verify-only happy path / read-only
# --------------------------------------------------------------------------- #
def test_verify_only_passes_read_only_and_uses_declared_staging(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    stat_before = env["db"].stat()
    backups_before = _backup_files(env)

    # No --staging-dir: verify must use manifest source_staging_dir (absolute temp path).
    code, rep = _verify(importer, env, report_name="verify-default-staging.json")
    out = capsys.readouterr().out
    assert code == 0, out
    assert rep["status"] == "PASS" and rep["read_only"] is True
    assert rep["mode"] == "verify-only"
    assert "VERIFY PASS" in out
    assert len(rep["tables"]) == 11
    assert all(check["ok"] for check in rep["checks"])
    assert rep["old_tables"]["compared"] is True
    assert rep["old_tables"]["comparison"]["equal"] is True
    assert (env["db"].stat().st_mtime_ns, env["db"].stat().st_size) == (
        stat_before.st_mtime_ns,
        stat_before.st_size,
    )
    assert _backup_files(env) == backups_before

    # Explicit --staging-dir also passes.
    code, rep2 = _verify(importer, env, report_name="verify-explicit-staging.json")
    capsys.readouterr()
    assert code == 0 and rep2["status"] == "PASS"
    check_names = {check["name"] for check in rep2["checks"]}
    assert {
        "manifest_required_keys",
        "backtest_tables_present",
        "table_schemas_match",
        "source_parquet_sha256",
        "row_counts_match",
        "db_content_fingerprint",
        "source_audit_consistent",
        "import_verification_flags",
        "old_tables_unchanged",
    } <= check_names


# --------------------------------------------------------------------------- #
# 4-8. verify catches tampering
# --------------------------------------------------------------------------- #
def test_verify_catches_db_row_content_tamper(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    con = duckdb.connect(str(env["db"]))
    con.execute("UPDATE backtest.prices SET close = close + 1.0 WHERE stock_code = '000001'")
    con.close()
    code, rep = _verify(importer, env, report_name="verify-tamper.json")
    capsys.readouterr()
    assert code == 1 and rep["status"] == "FAIL"
    assert "db_content_fingerprint" in rep["failures"]
    assert "row_counts_match" not in rep["failures"]
    assert "table_schemas_match" not in rep["failures"]
    assert "source_parquet_sha256" not in rep["failures"]
    prices = rep["tables"]["prices"]
    assert prices["db_rows"] == 3 and prices["row_count_ok"] is True
    assert prices["db_fingerprint_ok"] is False
    assert prices["db_fingerprint_actual"]["fingerprint_sha256"] != json.loads(
        _read_manifest(env["db"])["db_table_fingerprint_json"]
    )["prices"]["fingerprint_sha256"]


def test_verify_catches_row_count_tamper(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    con = duckdb.connect(str(env["db"]))
    con.execute("DELETE FROM backtest.prices WHERE stock_code = '000002'")
    con.close()
    code, rep = _verify(importer, env, report_name="verify-rowcount.json")
    capsys.readouterr()
    assert code == 1 and rep["status"] == "FAIL"
    assert "row_counts_match" in rep["failures"]
    assert "db_content_fingerprint" in rep["failures"]
    assert rep["tables"]["prices"]["db_rows"] == 2
    assert rep["tables"]["prices"]["manifest_rows"] == 3
    assert rep["tables"]["prices"]["source_rows"] == 3


def test_verify_catches_manifest_sha_tamper(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    manifest = _read_manifest(env["db"])
    shas = json.loads(manifest["source_table_sha256_json"])
    shas["prices"] = "f" * 64
    con = duckdb.connect(str(env["db"]))
    con.execute(
        "UPDATE backtest.dataset_manifest SET value = ? WHERE key = 'source_table_sha256_json'",
        [json.dumps(shas)],
    )
    con.close()
    code, rep = _verify(importer, env, report_name="verify-sha.json")
    capsys.readouterr()
    assert code == 1 and rep["status"] == "FAIL"
    assert "source_parquet_sha256" in rep["failures"]
    assert rep["tables"]["prices"]["sha256_ok"] is False
    assert rep["tables"]["prices"]["manifest_sha256"] == "f" * 64
    # other tamper checks still pass: DB rows/schema/fingerprint untouched
    assert rep["tables"]["prices"]["row_count_ok"] is True
    assert rep["tables"]["prices"]["db_fingerprint_ok"] is True


def test_verify_catches_source_parquet_change(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    columns_sql, rows = TABLE_SPECS["prices"]
    _make_parquet(
        env["staging"] / "prices.parquet",
        columns_sql,
        [*rows, ("000003", date(2024, 1, 4), 30.0, 10.0, 0)],
    )
    code, rep = _verify(importer, env, report_name="verify-source.json")
    capsys.readouterr()
    assert code == 1 and rep["status"] == "FAIL"
    assert "source_parquet_sha256" in rep["failures"]
    assert "row_counts_match" in rep["failures"]
    prices = rep["tables"]["prices"]
    assert prices["source_rows"] == 4 and prices["db_rows"] == 3
    assert prices["row_count_ok"] is False and prices["sha256_ok"] is False
    assert prices["source_sha256"] == _sha256(env["staging"] / "prices.parquet")
    # staging audit manifests themselves still validate
    assert any(
        check["name"] == "staging_manifests_validate" and check["ok"] for check in rep["checks"]
    )


def test_verify_catches_old_main_table_drift(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    con = duckdb.connect(str(env["db"]))
    con.execute("INSERT INTO main.legacy_holdings VALUES ('000003', 0.1)")
    con.close()
    code, rep = _verify(importer, env, report_name="verify-old-main.json")
    capsys.readouterr()
    assert code == 1 and rep["status"] == "FAIL"
    assert rep["failures"] == ["old_tables_unchanged"]
    comparison = rep["old_tables"]["comparison"]
    assert comparison["equal"] is False
    assert comparison["changed"] == [{"name": "legacy_holdings", "fields": ["row_count"]}]
    assert comparison["fingerprint_before"] != comparison["fingerprint_after"]
    # backtest data itself is still intact
    assert rep["tables"]["prices"]["row_count_ok"] is True
    assert rep["tables"]["prices"]["db_fingerprint_ok"] is True


# --------------------------------------------------------------------------- #
# 9. missing manifest
# --------------------------------------------------------------------------- #
def test_missing_manifest_fails_verify_and_requires_replace(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    con = duckdb.connect(str(env["db"]))
    con.execute("DROP TABLE backtest.dataset_manifest")
    con.close()
    db_sha_after_drop = _sha256(env["db"])
    backups_before = _backup_files(env)

    code, verify_rep = _verify(importer, env, report_name="verify-missing-manifest.json")
    capsys.readouterr()
    assert code == 1 and verify_rep["status"] == "FAIL"
    assert "manifest_present" in verify_rep["failures"]
    assert "backtest_tables_present" in verify_rep["failures"]

    # plain import: conflict, asks for --replace, does NOT write/backup
    code, rep = _import(importer, env, report_name="import-conflict.json")
    out = capsys.readouterr().out
    assert code == 2 and rep["status"] == "CONFLICT"
    assert "--replace" in out and "--replace" in rep["hint"]
    assert rep["wrote_db"] is False and rep["made_backup"] is False
    assert _sha256(env["db"]) == db_sha_after_drop
    assert _backup_files(env) == backups_before

    # --replace rebuilds the manifest + tables, and verifies
    code, rep = _import(importer, env, "--replace", report_name="import-replace.json")
    capsys.readouterr()
    assert code == 0 and rep["status"] == "IMPORTED" and rep["action"] == "replace"
    assert rep["post_verify"]["status"] == "PASS"
    assert len(_read_manifest(env["db"])) == len(REQUIRED_MANIFEST_KEYS) + 1
    assert len(_backup_files(env)) == len(backups_before) + 1


# --------------------------------------------------------------------------- #
# 10. --replace rebuilds only backtest
# --------------------------------------------------------------------------- #
def test_replace_rebuilds_only_backtest_schema_and_keeps_main(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    main_before = _main_snapshot(env["db"])

    # Drift the backtest schema and add two unmanaged objects inside it.
    con = duckdb.connect(str(env["db"]))
    con.execute("UPDATE backtest.securities SET name = 'tampered'")
    con.execute("CREATE TABLE backtest.stale_extra (x INTEGER)")
    con.execute("INSERT INTO backtest.stale_extra VALUES (1), (2)")
    con.execute("CREATE VIEW backtest.stale_view AS SELECT * FROM backtest.stale_extra")
    con.close()
    db_sha_before_replace = _sha256(env["db"])
    backups_before = _backup_files(env)

    code, rep = _import(importer, env, "--replace", report_name="replace.json")
    out = capsys.readouterr().out
    assert code == 0, out
    assert rep["status"] == "IMPORTED" and rep["action"] == "replace"
    assert rep["post_verify"]["status"] == "PASS"
    dropped = {item["name"] for item in rep["dropped_objects"]}
    assert dropped == {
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
        "dataset_manifest",
        "stale_extra",
        "stale_view",
    }
    assert rep["old_tables_before_fingerprint_sha256"] == rep["old_tables_after_fingerprint_sha256"]

    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        backtest_objects = {
            str(name): str(kind)
            for name, kind in con.execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = 'backtest' ORDER BY table_name"
            ).fetchall()
        }
        assert set(backtest_objects) == set(TABLES) | {"dataset_manifest"}
        assert con.execute("SELECT name FROM backtest.securities ORDER BY stock_code").fetchall() == [
            ("平安银行",),
            ("万科A",),
        ]
        main_objects = {
            str(name)
            for (name,) in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
            ).fetchall()
        }
        assert main_objects == OLD_MAIN_OBJECTS
        for table in TABLES:
            assert (
                con.execute(f"SELECT COUNT(*) FROM backtest.{table}").fetchone()[0]
                == len(TABLE_SPECS[table][1])
            )
    finally:
        con.close()
    assert _main_snapshot(env["db"]) == main_before

    # backup from the --replace run is the exact pre-replace snapshot (tampered DB)
    backups_after = _backup_files(env)
    assert len(backups_after) == len(backups_before) + 1
    new_backup = next(path for path in backups_after if path not in backups_before)
    assert rep["backup"]["backup_path"] == str(new_backup)
    assert rep["backup"]["sha256_before_write"] == db_sha_before_replace
    assert _sha256(new_backup) == db_sha_before_replace
    bcon = duckdb.connect(str(new_backup), read_only=True)
    try:
        assert bcon.execute("SELECT COUNT(*) FROM backtest.stale_extra").fetchone()[0] == 2
        assert bcon.execute("SELECT COUNT(*) FROM main.legacy_holdings").fetchone()[0] == 2
    finally:
        bcon.close()


# --------------------------------------------------------------------------- #
# 11. drifted backtest + plain import => conflict, no write
# --------------------------------------------------------------------------- #
def test_import_conflicts_without_replace_when_backtest_drifted(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    con = duckdb.connect(str(env["db"]))
    con.execute("UPDATE backtest.securities SET name = 'tampered'")
    con.close()
    db_sha_drifted = _sha256(env["db"])
    backups_before = _backup_files(env)
    manifest_before = _read_manifest(env["db"])

    code, rep = _import(importer, env, report_name="conflict.json")
    out = capsys.readouterr().out
    assert code == 2 and rep["status"] == "CONFLICT"
    assert rep["wrote_db"] is False and rep["made_backup"] is False
    assert "--replace" in out and "--replace" in rep["hint"]
    assert rep["prior_verify"]["status"] == "FAIL"
    assert "db_content_fingerprint" in rep["prior_verify"]["failures"]
    assert _sha256(env["db"]) == db_sha_drifted
    assert _backup_files(env) == backups_before
    assert _read_manifest(env["db"]) == manifest_before


# --------------------------------------------------------------------------- #
# 12. dry-run
# --------------------------------------------------------------------------- #
def test_dry_run_never_writes_or_backs_up(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, rep = _import(importer, env, "--dry-run", report_name="dry-before.json")
    out = capsys.readouterr().out
    assert code == 0, out
    assert rep["status"] == "DRY_RUN_OK" and rep["action"] == "import"
    assert rep["dry_run"] is True and rep["wrote_db"] is False and rep["made_backup"] is False
    assert rep["would_backup"] is True and rep["would_write"] is True
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert not _backup_files(env)
    assert set(rep["source_summary"]["tables"]) == set(TABLES)
    assert rep["source_summary"]["total_rows"] == sum(len(rows) for _, rows in TABLE_SPECS.values())
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        schemas = {
            str(row[0])
            for row in con.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
        }
        assert "backtest" not in schemas
    finally:
        con.close()

    code, _ = _import(importer, env, report_name="import.json")
    capsys.readouterr()
    assert code == 0
    stat_after_import = env["db"].stat()
    backups_after_import = _backup_files(env)
    code, rep = _import(importer, env, "--dry-run", report_name="dry-after.json")
    capsys.readouterr()
    assert code == 0 and rep["action"] == "skip_idempotent"
    assert rep["wrote_db"] is False and rep["made_backup"] is False
    assert (env["db"].stat().st_mtime_ns, env["db"].stat().st_size) == (
        stat_after_import.st_mtime_ns,
        stat_after_import.st_size,
    )
    assert _backup_files(env) == backups_after_import


# --------------------------------------------------------------------------- #
# 13. bad staging contract aborts before backup / write
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("corruption", "expected_fragment"),
    [
        ("overlay_sha_claim", "actions overlay hash mismatch"),
        ("terminal_count_claim", "terminal settlement manifest does not match"),
        ("missing_parquet", "missing parquet tables"),
        ("missing_overlay_manifest", "missing actions_official_overlay_manifest.json"),
        ("missing_terminal_manifest", "missing terminal_settlements_manifest.json"),
    ],
)
def test_bad_staging_contract_aborts_before_backup(
    importer: Any,
    env: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    corruption: str,
    expected_fragment: str,
) -> None:
    staging = env["staging"]
    if corruption == "overlay_sha_claim":
        path = staging / "actions_official_overlay_manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["staging_actions_sha256"] = "0" * 64
        path.write_text(json.dumps(data), encoding="utf-8")
    elif corruption == "terminal_count_claim":
        path = staging / "terminal_settlements_manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["n_settled_override"] = 3
        path.write_text(json.dumps(data), encoding="utf-8")
    elif corruption == "missing_parquet":
        (staging / "benchmark_proxy.parquet").unlink()
    elif corruption == "missing_overlay_manifest":
        (staging / "actions_official_overlay_manifest.json").unlink()
    elif corruption == "missing_terminal_manifest":
        (staging / "terminal_settlements_manifest.json").unlink()

    code, rep = _import(importer, env, report_name=f"bad-{corruption}.json")
    out = capsys.readouterr().out
    assert code == 1, out
    assert rep["status"] == "STAGING_CONTRACT_FAIL"
    assert expected_fragment in rep["error"]
    assert rep["wrote_db"] is False and rep["made_backup"] is False
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert not _backup_files(env)
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        schemas = {
            str(row[0])
            for row in con.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
        }
        assert "backtest" not in schemas
    finally:
        con.close()

    # dry-run reports the same contract failure and also does not write
    code, dry = _import(importer, env, "--dry-run", report_name=f"dry-{corruption}.json")
    capsys.readouterr()
    assert code == 1 and dry["status"] == "FAIL" and expected_fragment in dry["error"]
    assert _sha256(env["db"]) == env["db_sha_before"]


# --------------------------------------------------------------------------- #
# 14. backup gating: mismatched explicit backup path refused; valid path created
# --------------------------------------------------------------------------- #
def test_mismatched_backup_path_is_refused_and_valid_path_is_created(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    bogus = Path(env["tmp"]) / "bogus-backup.duckdb"
    bogus.write_bytes(b"this is not a backup of the database")
    code, rep = _import(importer, env, "--backup-path", str(bogus), report_name="bad-backup.json")
    out = capsys.readouterr().out
    assert code == 2 and rep["status"] == "BACKUP_FAILED"
    assert "BACKUP_FAILED" in out
    assert rep["wrote_db"] is False and rep["made_backup"] is False
    assert "not a snapshot of this DB" in rep["error"]
    assert bogus.read_bytes() == b"this is not a backup of the database"  # never overwritten
    assert _sha256(env["db"]) == env["db_sha_before"]
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        schemas = {
            str(row[0])
            for row in con.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
        }
        assert "backtest" not in schemas
    finally:
        con.close()

    custom = Path(env["tmp"]) / "custom-backup.duckdb"
    code, rep = _import(importer, env, "--backup-path", str(custom), report_name="good-backup.json")
    capsys.readouterr()
    assert code == 0 and rep["status"] == "IMPORTED"
    assert rep["backup"]["backup_path"] == str(custom)
    assert rep["backup"]["reused_existing_backup"] is False
    assert custom.is_file() and _sha256(custom) == env["db_sha_before"]
    assert rep["post_verify"]["status"] == "PASS"


def test_missing_db_is_not_created(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    missing = Path(env["tmp"]) / "does-not-exist.duckdb"
    report = Path(env["tmp"]) / "missing-db.json"
    code = importer.main(
        [
            "--db-path",
            str(missing),
            "--staging-dir",
            str(env["staging"]),
            "--backup-dir",
            str(env["backup_dir"]),
            "--report",
            str(report),
        ]
    )
    capsys.readouterr()
    assert code == 2 and not missing.exists()
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["status"] == "FAIL" and "DB file not found" in payload["error"]
    assert not _backup_files(env)

    verify_report = Path(env["tmp"]) / "missing-db-verify.json"
    code = importer.main(["--db-path", str(missing), "--verify-only", "--report", str(verify_report)])
    capsys.readouterr()
    assert code == 2 and not missing.exists()
    assert json.loads(verify_report.read_text(encoding="utf-8"))["status"] == "FAIL"
