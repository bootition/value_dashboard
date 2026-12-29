"""F2 regression tests for ``scripts/import_industry_panel_history.py`` (2026-12-29).

Everything runs on tiny temporary DuckDB files + a hand-built mini
``industry_history_v1`` artifact (25 metrics x 1 year x 2 industries = 50 cells); the
formal database is never opened or written. The mini artifact is validated through
``scripts.industry_screen.validate_artifact`` so the real trust-boundary contract is
exercised without depending on the (possibly still building) new production artifact.
Precedent: ``reports/214`` §2 (backtest schema import/safety contract) and
``reports/216`` (industry panel artifact); an optional probe validates the real
25-metric artifact if it has been built at its planning path (skipped otherwise).

Covers:
* dry-run: read-only, no backup, no table, no lock/lease;
* import: 50 rows (NULL cells kept NULL + null_reason, never 0), manifest metadata,
  main + legacy backtest fingerprints unchanged, verified pre-write backup sha,
  post-verify PASS, imported_at consistent, extra backtest objects preserved;
* verify-only: read-only PASS, detects cell value tamper, null->0 tamper, null_reason
  tamper, missing row, extra row, duplicate row, manifest sha tamper, different artifact;
* idempotent second run: no rewrite, no new backup; different artifact -> CONFLICT (3)
  and needs ``--replace``; ``--replace`` rebuilds ONLY the two owned tables, keeps other
  backtest objects (incl. an unrelated extra table) + main + legacy, appends artifact
  history, and the backup equals the pre-replace DB;
* explicit backup path: same-content snapshot reused; mismatched snapshot refused (4);
* lock held (real ``exclusive_update`` lease in-process) -> exit 4, no write/backup;
  backup failure (monkeypatched ``_ensure_backup``) -> exit 4, no write;
* invalid artifacts / missing DB / missing artifact -> exit 2, no write/backup;
* empty (absent) ``backtest`` schema still imports and verifies;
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
SCRIPT_PATH = REPO_ROOT / "scripts" / "import_industry_panel_history.py"


def _load_importer() -> Any:
    spec = importlib.util.spec_from_file_location(
        "import_industry_panel_history_under_test", SCRIPT_PATH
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


# --------------------------------------------------------------------------- #
# mini artifact (25 metrics x 1 year x 2 industries) that passes validate_artifact
# --------------------------------------------------------------------------- #
def _make_artifact(
    *,
    value_shift: float = 0.0,
    artifact_id: str = "industry_history_2024_2024_A_test_approx",
    generated_at: str = "2026-12-29T12:00:00+08:00",
) -> dict[str, Any]:
    from scripts import industry_screen

    metric_names = list(industry_screen.METRIC_CATALOG.keys())
    catalog = {name: dict(industry_screen.METRIC_CATALOG[name]) for name in metric_names}
    null_metric = metric_names[3]

    def _cell(metric: str, index: int, industry_index: int) -> dict[str, Any]:
        unit = catalog[metric]["unit"]
        if metric == null_metric:
            return {
                "metric": metric,
                "value": None,
                "unit": unit,
                "n_effective": 0,
                "n_total": 5 + industry_index,
                "null_reason": "insufficient_history",
                "status": "blocked",
                "formula_version": "industry_panel_v1",
            }
        value = round(0.125 * (index + 1) + 0.25 * industry_index + value_shift, 6)
        return {
            "metric": metric,
            "value": value,
            "unit": unit,
            "n_effective": 4 + industry_index,
            "n_total": 5 + industry_index,
            "null_reason": None,
            "status": "ok",
            "formula_version": "industry_panel_v1",
        }

    def _industry(code: str, name: str, industry_index: int, n_stocks: int) -> dict[str, Any]:
        return {
            "industry_code": code,
            "industry_name": name,
            "taxonomy": "capco_association",
            "taxonomy_version": "capco_association_v1",
            "level": "L1",
            "mode": "A",
            "backtest_eligible": False,
            "n_stocks": n_stocks,
            "n_financial_valid": n_stocks - 1,
            "n_price_valid": n_stocks,
            "formula_version": "industry_panel_v1",
            "metrics": {
                metric: _cell(metric, index, industry_index)
                for index, metric in enumerate(metric_names)
            },
        }

    industries = [
        _industry("C1", "制造业A", 0, 5),
        _industry("C2", "制造业B", 1, 3),
    ]
    year = {
        "target_year": 2024,
        "as_of": "2025-05-06",
        "taxonomy": "capco_association",
        "taxonomy_versions": ["capco_association_v1"],
        "mode": "A",
        "backtest_eligible": False,
        "verdict": "research_approximate_only",
        "reason_codes": ["uncertified_approximation"],
        "run_id": "bt-test-panel-2024",
        "engine_version": "test-engine-v1",
        "formula_version": "industry_panel_v1",
        "config_hash": "cfg-test",
        "snapshot_hash": "snap-test",
        "result_hash": "res-test",
        "n_universe_listed_asof": 5200,
        "n_industry_unknown": 1,
        "n_industries": len(industries),
        "n_stocks_mapped": 8,
        "run_artifact": "runs/panel_A_2025-05-06_capco_association_A.json",
        "taxonomy_note": "test taxonomy note",
        "panel_warnings": [],
        "industries": industries,
    }
    return {
        "schema_version": "industry_history_v1",
        "kind": "industry_history",
        "artifact_id": artifact_id,
        "generated_at": generated_at,
        "trust": industry_screen._default_trust(),
        "scope": {
            "target_years": [2024],
            "as_of_by_target_year": {"2024": "2025-05-06"},
            "taxonomy_by_target_year": {"2024": "capco_association"},
            "level": "L1",
            "lookback_years": 5,
            "hurdle": 0.1,
            "hurdle_basis": "after_tax",
            "mode": "A",
            "membership": "asof",
            "panel_formula_version": "industry_panel_v1",
            "metric_count": len(metric_names),
            "backtest_eligible": False,
        },
        "metrics_catalog": catalog,
        "years": {"2024": year},
        "not_covered": [
            {
                "metric": "whole_industry_market_share",
                "label": "全行业真实份额",
                "reason": "test fixture only; no full-market denominator",
            }
        ],
        "limitations": ["tiny test fixture; research approximate only"],
        "provenance": {
            "kind": "industry_history_build",
            "builder": "tests/regression/test_industry_panel_history_import.py",
            "built_at": "2026-12-29T11:00:00+08:00",
            "source": "backtest-db",
            "data_snapshot_hash": "snap-test",
            "run_artifacts": {"2024": "runs/panel_A_2025-05-06_capco_association_A.json"},
            "engine": {
                "engine_version": "test-engine-v1",
                "panel_formula_version": "industry_panel_v1",
            },
            "membership": {"requested": "asof", "panel_mode": "A"},
        },
        "coverage": {"n_cells": len(metric_names) * len(industries), "cells_ok": 48},
    }


def _write_artifact(path: Path, artifact: dict[str, Any]) -> None:
    path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")


def _first_null_metric(artifact: dict[str, Any]) -> str:
    for name, cell in artifact["years"]["2024"]["industries"][0]["metrics"].items():
        if cell["value"] is None:
            return name
    raise AssertionError("fixture must contain a null cell")


def _first_nonnull_metric(artifact: dict[str, Any]) -> str:
    for name, cell in artifact["years"]["2024"]["industries"][0]["metrics"].items():
        if cell["value"] is not None:
            return name
    raise AssertionError("fixture must contain a non-null cell")


# --------------------------------------------------------------------------- #
# tiny DB
# --------------------------------------------------------------------------- #
def _make_db(db_path: Path, *, with_backtest: bool = True) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE main.legacy_holdings (stock_code VARCHAR, weight DOUBLE)")
        con.execute(
            "INSERT INTO main.legacy_holdings VALUES ('000001', 0.5), ('000002', 0.25)"
        )
        con.execute(
            "CREATE TABLE main.legacy_daily (stock_code VARCHAR, trade_date DATE, close DOUBLE)"
        )
        con.execute(
            "INSERT INTO main.legacy_daily VALUES ('000001', DATE '2024-01-02', 10.5)"
        )
        con.execute(
            "CREATE VIEW main.legacy_view AS "
            "SELECT stock_code, weight FROM main.legacy_holdings WHERE weight > 0.1"
        )
        if with_backtest:
            con.execute("CREATE SCHEMA backtest")
            con.execute(
                "CREATE TABLE backtest.securities "
                "(stock_code VARCHAR, name VARCHAR, listing_date DATE)"
            )
            con.execute(
                "INSERT INTO backtest.securities VALUES "
                "('000001', 'A', DATE '1991-04-03'), ('000002', 'B', DATE '1992-01-01')"
            )
            con.execute(
                "CREATE TABLE backtest.dataset_manifest (key VARCHAR, value VARCHAR)"
            )
            con.execute(
                "INSERT INTO backtest.dataset_manifest VALUES "
                "('schema_version', 'backtest-schema-v1'), "
                "('builder', 'scripts/import_backtest_db.py')"
            )
            con.execute("CREATE TABLE backtest.extra_keep_me (k VARCHAR)")
            con.execute("INSERT INTO backtest.extra_keep_me VALUES ('unrelated-extra-object')")
    finally:
        con.close()


@pytest.fixture()
def env(tmp_path: Path, importer: Any) -> dict[str, Any]:
    artifact_path = tmp_path / "industry_history_asof.json"
    artifact = _make_artifact()
    _write_artifact(artifact_path, artifact)
    artifact_v2_path = tmp_path / "industry_history_asof_v2.json"
    artifact_v2 = _make_artifact(
        value_shift=0.25, generated_at="2026-12-29T13:30:00+08:00"
    )
    _write_artifact(artifact_v2_path, artifact_v2)
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    db = db_dir / "tiny.duckdb"
    _make_db(db)
    return {
        "tmp": tmp_path,
        "artifact": artifact_path,
        "artifact_data": artifact,
        "artifact_v2": artifact_v2_path,
        "artifact_v2_data": artifact_v2,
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
    artifact: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    report = Path(env["tmp"]) / report_name
    code = importer.main(
        [
            "--db-path",
            str(env["db"]),
            "--artifact",
            str(artifact if artifact is not None else env["artifact"]),
            "--report",
            str(report),
            *extra,
        ]
    )
    payload = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    return code, payload


def _import(
    importer: Any,
    env: dict[str, Any],
    *extra: str,
    artifacts: Path | None = None,
    report_name: str = "import.json",
) -> tuple[int, dict[str, Any]]:
    return _run(
        importer,
        env,
        "--backup-dir",
        str(env["backup_dir"]),
        *extra,
        report_name=report_name,
        artifact=artifacts,
    )


def _verify(
    importer: Any,
    env: dict[str, Any],
    *extra: str,
    artifacts: Path | None = None,
    report_name: str = "verify.json",
) -> tuple[int, dict[str, Any]]:
    return _run(importer, env, "--verify-only", *extra, report_name=report_name, artifact=artifacts)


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
    owned = {"industry_panel_history", "industry_panel_manifest"}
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


def _panel_count(db_path: Path, table: str = "industry_panel_history") -> int:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        exists = con.execute(
            """SELECT COUNT(*) FROM information_schema.tables
               WHERE table_schema = 'backtest' AND table_name = ?""",
            [table],
        ).fetchone()[0]
        if not exists:
            return 0
        return int(con.execute(f'SELECT COUNT(*) FROM backtest."{table}"').fetchone()[0])
    finally:
        con.close()


def _manifest(db_path: Path) -> dict[str, str]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT key, value FROM backtest.industry_panel_manifest"
        ).fetchall()
        return {str(key): value for key, value in rows}
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 1. dry-run / 2. import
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
    assert payload["artifact_sha256"] == _sha256(env["artifact"])
    assert payload["db_size_bytes_before_write"] == env["db_size_before"]
    assert payload["plan"][0] == "action=import"
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _panel_count(env["db"]) == 0
    assert not (env["db"].parent / ".value-dashboard.update.lock").exists()
    assert not (env["db"].parent / ".locks").exists()
    assert not Path(payload["backup_path_preview"]).exists()
    output = capsys.readouterr().out
    assert "[dry-run] action=import" in output
    assert "wrote_db=False" in output


def test_import_writes_cells_manifest_backup_and_keeps_main_legacy(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    main_before = _main_snapshot(env["db"])
    legacy_before = _legacy_snapshot(env["db"])
    artifact = env["artifact_data"]
    null_metric = _first_null_metric(artifact)
    nonnull_metric = _first_nonnull_metric(artifact)
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0, payload.get("error") or payload.get("failures")
    assert payload["status"] == "IMPORTED"
    assert payload["action"] == "import"
    assert payload["wrote_db"] is True
    assert payload["made_backup"] is True
    assert payload["write_lease_held"] is False  # report written after lease released
    assert payload["exit_code"] == 0
    assert payload["post_verify"]["status"] == "PASS"
    assert payload["in_txn_verify_status"] == "PASS"
    assert payload["dropped_objects"] == []
    assert payload["db_growth_bytes"] > 0
    assert payload["artifact_sha256"] == _sha256(env["artifact"])
    expected_cells = 25 * 1 * 2
    assert payload["artifact_summary"]["cell_count"] == expected_cells
    assert payload["artifact_summary"]["metric_count"] == 25
    assert payload["artifact_summary"]["target_years"] == [2024]
    assert payload["artifact_summary"]["n_industries_by_year"] == {"2024": 2}
    assert _sha256(env["db"]) != env["db_sha_before"]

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
    assert backup_path.name.startswith("tiny.PRE-INDUSTRY-PANEL-")
    assert backup_path.name.endswith(".duckdb")
    assert _backup_files(env) == [backup_path]
    assert payload["write_lease_held"] is False
    assert not (env["db"].parent / ".value-dashboard.update.lock").exists()
    assert not (env["db"].parent / ".locks" / "db-write.lease.json").exists()

    # DB content: 50 rows, exact cell values, NULL cells are NULL with reason (never 0)
    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        count = con.execute("SELECT COUNT(*) FROM backtest.industry_panel_history").fetchone()[0]
        assert count == expected_cells
        null_rows = con.execute(
            "SELECT value, null_reason, n_effective, n_total, status "
            "FROM backtest.industry_panel_history WHERE value IS NULL ORDER BY industry_code"
        ).fetchall()
        assert len(null_rows) == 2
        for value, reason, n_eff, n_total, status in null_rows:
            assert value is None
            assert reason == "insufficient_history"
            assert n_eff == 0
            assert n_total >= 5
            assert status == "blocked"
        zero_count = con.execute(
            "SELECT COUNT(*) FROM backtest.industry_panel_history WHERE value = 0"
        ).fetchone()[0]
        assert zero_count == 0
        row = con.execute(
            "SELECT value, unit, n_effective, n_total, null_reason, artifact_id, "
            "artifact_sha256, target_year, as_of, taxonomy, taxonomy_version, mode, "
            "industry_code, industry_name, run_id, trust_level, formula_version, status "
            "FROM backtest.industry_panel_history "
            "WHERE industry_code = 'C1' AND metric = ?",
            [nonnull_metric],
        ).fetchone()
        expected_cell = artifact["years"]["2024"]["industries"][0]["metrics"][nonnull_metric]
        assert row[0] == expected_cell["value"]
        assert row[1] == expected_cell["unit"]
        assert row[2] == expected_cell["n_effective"]
        assert row[3] == expected_cell["n_total"]
        assert row[4] is None
        assert row[5] == artifact["artifact_id"]
        assert row[6] == _sha256(env["artifact"])
        assert row[7] == 2024
        assert str(row[8]) == "2025-05-06"
        assert row[9] == "capco_association"
        assert row[10] == "capco_association_v1"
        assert row[11] == "A"
        assert row[12] == "C1"
        assert row[13] == "制造业A"
        assert row[14] == "bt-test-panel-2024"
        assert row[15] == "research_approximate"
        assert row[16] == "industry_panel_v1"
        assert row[17] == "ok"
        distinct_ts = con.execute(
            "SELECT COUNT(DISTINCT imported_at) FROM backtest.industry_panel_history"
        ).fetchone()[0]
        assert distinct_ts == 1
        null_metric_cell = con.execute(
            "SELECT value, null_reason, n_effective FROM backtest.industry_panel_history "
            "WHERE industry_code = 'C1' AND metric = ?",
            [null_metric],
        ).fetchone()
        assert null_metric_cell == (None, "insufficient_history", 0)
    finally:
        con.close()

    # manifest metadata is complete and matches the artifact
    manifest = _manifest(env["db"])
    assert manifest["schema_version"] == "industry_panel_history_v1"
    assert manifest["builder"] == "scripts/import_industry_panel_history.py"
    assert manifest["artifact_id"] == artifact["artifact_id"]
    assert manifest["artifact_sha256"] == _sha256(env["artifact"])
    assert manifest["generated_at"] == artifact["generated_at"]
    assert manifest["trust_level"] == "research_approximate"
    assert manifest["cell_count"] == str(expected_cells)
    assert manifest["metric_count"] == "25"
    assert manifest["year_count"] == "1"
    assert manifest["industry_rows_total"] == "2"
    assert json.loads(manifest["metric_names_json"]) == list(artifact["metrics_catalog"])
    assert json.loads(manifest["scope_json"]) == artifact["scope"]
    assert json.loads(manifest["provenance_json"]) == artifact["provenance"]
    assert json.loads(manifest["run_artifacts_json"]) == artifact["provenance"]["run_artifacts"]
    assert json.loads(manifest["not_covered_json"]) == artifact["not_covered"]
    assert json.loads(manifest["limitations_json"]) == artifact["limitations"]
    history = json.loads(manifest["artifact_history_json"])
    assert len(history) == 1
    assert history[0]["artifact_sha256"] == _sha256(env["artifact"])
    assert history[0]["imported_at"] == manifest["imported_at"]
    verif = json.loads(manifest["import_verification_json"])
    assert verif["hash_verified"] is True
    assert verif["row_count_match"] is True
    assert verif["main_unchanged"] is True
    assert verif["legacy_backtest_objects_unchanged"] is True
    assert sorted(verif["legacy_objects_checked"]) == ["dataset_manifest", "securities"]
    stored_main = json.loads(manifest["main_fingerprint_before_json"])
    assert stored_main["fingerprint_sha256"] == payload["main_fingerprint_before"]
    assert payload["main_comparison_before_after"]["equal"] is True
    assert payload["legacy_comparison_before_after"]["unchanged"] is True
    assert manifest["table_fingerprint_json"] == json.dumps(
        payload["post_verify"]["table_fingerprint"]["current"],
        ensure_ascii=False,
        sort_keys=True,
    )
    assert manifest["table_columns_json"]
    table_schema = json.loads(manifest["table_schema_json"])
    assert [item[0] for item in table_schema][-1] == "imported_at"
    assert ["value", "DOUBLE"] in table_schema

    # old main + legacy backtest objects + extra object untouched
    assert _main_snapshot(env["db"]) == main_before
    assert _legacy_snapshot(env["db"]) == legacy_before
    assert payload["existing_state"]["extra_backtest_objects"] == ["extra_keep_me"]
    output = capsys.readouterr().out
    assert "IMPORT PASS" in output


def test_verify_only_passes_read_only_without_writing(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    db_sha_after_import = _sha256(env["db"])
    backups_before = _backup_files(env)
    code, payload = _verify(importer, env, report_name="verify.json")
    assert code == 0
    assert payload["status"] == "PASS"
    assert payload["read_only"] is True
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert payload["artifact_id"] == env["artifact_data"]["artifact_id"]
    assert payload["artifact_sha256"] == _sha256(env["artifact"])
    assert payload["cells"]["expected"] == 50
    assert payload["cells"]["db"] == 50
    assert payload["cells"]["mismatched_count"] == 0
    assert payload["cells"]["missing_count"] == 0
    assert payload["cells"]["extra_count"] == 0
    assert payload["cells"]["duplicate_key_count"] == 0
    checks = {check["name"]: check["ok"] for check in payload["checks"]}
    assert checks["main_unchanged"] is True
    assert checks["legacy_backtest_objects_unchanged"] is True
    assert checks["artifact_file_sha"] is True
    assert checks["manifest_artifact_metadata"] is True
    assert all(checks.values())
    assert _sha256(env["db"]) == db_sha_after_import
    assert _backup_files(env) == backups_before
    output = capsys.readouterr().out
    assert "[verify] PASS" in output


def test_verify_only_fails_when_state_is_absent(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = _verify(importer, env, report_name="verify.json")
    assert code == 1
    assert payload["status"] == "FAIL"
    assert payload["read_only"] is True
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert "history_table_present" in payload["failures"]
    assert "manifest_table_present" in payload["failures"]
    assert payload["cells"]["db"] is None
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _panel_count(env["db"]) == 0
    output = capsys.readouterr().out
    assert "[verify] FAILURES" in output
    # a normal import on the same DB then succeeds and verifies
    code, payload = _import(importer, env, report_name="import-after-absent.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    code, payload = _verify(importer, env, report_name="verify-after-import.json")
    assert code == 0 and payload["status"] == "PASS"


# --------------------------------------------------------------------------- #
# 3. idempotent + tamper detection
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
    assert second["artifact_history"] == first["artifact_history"]
    assert _sha256(env["db"]) == db_sha
    assert _backup_files(env) == backups
    assert _manifest(env["db"])["imported_at"] == imported_at
    output = capsys.readouterr().out
    assert "IDEMPOTENT_SKIP" in output


def test_verify_detects_cell_value_null_and_null_reason_tamper(
    importer: Any, env: dict[str, Any]
) -> None:
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    artifact = env["artifact_data"]
    null_metric = _first_null_metric(artifact)
    nonnull_metric = _first_nonnull_metric(artifact)
    expected_value = artifact["years"]["2024"]["industries"][0]["metrics"][nonnull_metric][
        "value"
    ]
    con = duckdb.connect(str(env["db"]))
    try:
        # 1) value tamper
        con.execute(
            "UPDATE backtest.industry_panel_history SET value = value + 1.0 "
            "WHERE industry_code = 'C1' AND metric = ?",
            [nonnull_metric],
        )
        # 2) NULL -> 0 tamper (the forbidden 0-fill)
        con.execute(
            "UPDATE backtest.industry_panel_history SET value = 0 "
            "WHERE industry_code = 'C1' AND metric = ?",
            [null_metric],
        )
    finally:
        con.close()
    code, payload = _verify(importer, env, report_name="verify-tamper.json")
    assert code == 1
    assert payload["status"] == "FAIL"
    assert "cells_exact" in payload["failures"]
    assert "table_fingerprint" in payload["failures"]
    assert payload["read_only"] is True
    assert payload["cells"]["mismatched_count"] == 2
    columns_by_key = {
        (item["target_year"], item["metric"], item["industry_code"]): item["columns"]
        for item in payload["cells"]["mismatched"]
    }
    assert "value" in columns_by_key[(2024, nonnull_metric, "C1")]
    assert "value" in columns_by_key[(2024, null_metric, "C1")]
    assert payload["cells"]["mismatched"][0]["actual"] is not None

    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            "UPDATE backtest.industry_panel_history SET value = ? "
            "WHERE industry_code = 'C1' AND metric = ?",
            [expected_value, nonnull_metric],
        )
        con.execute(
            "UPDATE backtest.industry_panel_history SET value = NULL "
            "WHERE industry_code = 'C1' AND metric = ?",
            [null_metric],
        )
    finally:
        con.close()
    code, payload = _verify(importer, env, report_name="verify-restored.json")
    assert code == 0 and payload["status"] == "PASS"

    con = duckdb.connect(str(env["db"]))
    try:
        # 3) null_reason tamper on the NULL cell
        con.execute(
            "UPDATE backtest.industry_panel_history SET null_reason = 'zero_filled' "
            "WHERE industry_code = 'C1' AND metric = ?",
            [null_metric],
        )
    finally:
        con.close()
    code, payload = _verify(importer, env, report_name="verify-reason.json")
    assert code == 1 and payload["status"] == "FAIL"
    assert "cells_exact" in payload["failures"]
    columns_by_key = {
        (item["target_year"], item["metric"], item["industry_code"]): item["columns"]
        for item in payload["cells"]["mismatched"]
    }
    assert "null_reason" in columns_by_key[(2024, null_metric, "C1")]
    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            "UPDATE backtest.industry_panel_history SET null_reason = 'insufficient_history' "
            "WHERE industry_code = 'C1' AND metric = ?",
            [null_metric],
        )
    finally:
        con.close()
    code, payload = _verify(importer, env, report_name="verify-restored2.json")
    assert code == 0 and payload["status"] == "PASS"


def test_verify_detects_missing_extra_and_duplicate_rows(
    importer: Any, env: dict[str, Any]
) -> None:
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            "DELETE FROM backtest.industry_panel_history "
            "WHERE industry_code = 'C2' AND metric = 'roic_nopat_median'"
        )
    finally:
        con.close()
    code, payload = _verify(importer, env, report_name="verify-missing.json")
    assert code == 1 and payload["status"] == "FAIL"
    assert "row_count" in payload["failures"]
    assert "cells_exact" in payload["failures"]
    assert payload["cells"]["missing_count"] == 1
    assert payload["cells"]["missing"] == [[2024, "roic_nopat_median", "C2"]]

    # fresh DB for extra + duplicate-row tamper
    db2 = env["tmp"] / "extra.duckdb"
    _make_db(db2)
    env2 = {
        **env,
        "db": db2,
        "backup_dir": env["tmp"] / "backups2",
        "db_sha_before": _sha256(db2),
        "db_size_before": db2.stat().st_size,
    }
    code, payload = _import(importer, env2, report_name="import-extra.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    con = duckdb.connect(str(db2))
    try:
        con.execute(
            "INSERT INTO backtest.industry_panel_history "
            "SELECT artifact_id, artifact_sha256, generated_at, target_year, as_of, taxonomy, "
            "taxonomy_version, mode, 'CZ' AS industry_code, '额外行' AS industry_name, n_stocks, "
            "n_financial_valid, n_price_valid, metric, value, unit, n_effective, n_total, "
            "null_reason, status, formula_version, run_id, trust_level, imported_at "
            "FROM backtest.industry_panel_history "
            "WHERE industry_code = 'C1' AND metric = 'roic_nopat_median'"
        )
        con.execute(
            "INSERT INTO backtest.industry_panel_history "
            "SELECT * FROM backtest.industry_panel_history "
            "WHERE industry_code = 'C1' AND metric = 'cr3'"
        )
    finally:
        con.close()
    code, payload = _verify(importer, env2, report_name="verify-extra.json")
    assert code == 1 and payload["status"] == "FAIL"
    assert "row_count" in payload["failures"]
    assert "cells_exact" in payload["failures"]
    assert payload["cells"]["extra_count"] == 1
    assert payload["cells"]["duplicate_key_count"] == 1
    assert payload["cells"]["extra"] == [[2024, "roic_nopat_median", "CZ"]]
    assert [2024, "cr3", "C1"] in payload["cells"]["duplicate_keys"]


def test_verify_detects_manifest_sha_tamper(
    importer: Any, env: dict[str, Any]
) -> None:
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            "UPDATE backtest.industry_panel_manifest SET value = 'deadbeef' "
            "WHERE key = 'artifact_sha256'"
        )
    finally:
        con.close()
    code, payload = _verify(importer, env, report_name="verify-manifest-sha.json")
    assert code == 1 and payload["status"] == "FAIL"
    assert "manifest_integrity" in payload["failures"]
    assert payload["cells"]["mismatched_count"] == 0
    assert payload["table_fingerprint"]["current"] == payload["table_fingerprint"]["stored"]
    # main/legacy still unchanged; only the manifest sha row is wrong
    checks = {check["name"]: check["ok"] for check in payload["checks"]}
    assert checks["main_unchanged"] is True
    assert checks["legacy_backtest_objects_unchanged"] is True
    assert checks["cells_exact"] is True
    assert checks["manifest_integrity"] is False


def test_verify_fails_on_different_artifact_file(
    importer: Any, env: dict[str, Any]
) -> None:
    code, payload = _import(importer, env, report_name="import.json")
    assert code == 0 and payload["status"] == "IMPORTED"
    code, payload = _verify(
        importer, env, artifacts=env["artifact_v2"], report_name="verify-v2.json"
    )
    assert code == 1 and payload["status"] == "FAIL"
    assert "manifest_integrity" in payload["failures"]
    assert "cells_exact" in payload["failures"]
    assert "artifact_identity_columns" in payload["failures"]
    assert "artifact_file_sha" in payload["failures"]
    assert payload["cells"]["mismatched_count"] == 50  # every row carries old sha/id + values
    assert payload["cells"]["mismatched"][0]["actual"] != payload["cells"]["mismatched"][0][
        "expected"
    ]


# --------------------------------------------------------------------------- #
# 4. conflict / replace / artifact history
# --------------------------------------------------------------------------- #
def test_drifted_or_different_artifact_conflicts_and_replace_rebuilds_owned_only(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, first = _import(importer, env, report_name="import-v1.json")
    assert code == 0 and first["status"] == "IMPORTED"
    assert _backup_files(env) and len(_backup_files(env)) == 1
    main_before = _main_snapshot(env["db"])
    legacy_before = _legacy_snapshot(env["db"])
    v1_sha = _sha256(env["artifact"])
    v2_sha = _sha256(env["artifact_v2"])
    nonnull_metric = _first_nonnull_metric(env["artifact_data"])
    v2_cell = env["artifact_v2_data"]["years"]["2024"]["industries"][0]["metrics"][
        nonnull_metric
    ]

    # drifted DB: regular run against same artifact must conflict, no backup/write
    con = duckdb.connect(str(env["db"]))
    try:
        con.execute(
            "UPDATE backtest.industry_panel_history SET value = value + 1.0 "
            "WHERE industry_code = 'C1' AND metric = ?",
            [nonnull_metric],
        )
    finally:
        con.close()
    drifted_sha = _sha256(env["db"])
    backups_before = _backup_files(env)
    code, conflict = _import(importer, env, report_name="import-conflict.json")
    assert code == 3
    assert conflict["status"] == "CONFLICT"
    assert conflict["action"] == "conflict"
    assert conflict["wrote_db"] is False
    assert conflict["made_backup"] is False
    assert "cells_exact" in conflict["prior_verify_failures"]
    assert conflict["hint"].startswith("existing panel state")
    assert _sha256(env["db"]) == drifted_sha
    assert _backup_files(env) == backups_before
    assert _panel_count(env["db"]) == 50

    # different artifact without --replace also conflicts (no backup/write)
    code, conflict = _import(
        importer, env, artifacts=env["artifact_v2"], report_name="import-conflict-v2.json"
    )
    assert code == 3
    assert conflict["status"] == "CONFLICT"
    assert conflict["made_backup"] is False
    assert "manifest_integrity" in conflict["prior_verify_failures"]
    assert _sha256(env["db"]) == drifted_sha
    assert _backup_files(env) == backups_before

    # --replace with v2: rebuilds ONLY the two owned tables; backup is pre-replace DB
    code, replaced = _import(
        importer,
        env,
        "--replace",
        artifacts=env["artifact_v2"],
        report_name="import-replace-v2.json",
    )
    assert code == 0, replaced.get("error") or replaced.get("failures")
    assert replaced["status"] == "IMPORTED"
    assert replaced["action"] == "replace"
    assert replaced["wrote_db"] is True
    assert replaced["made_backup"] is True
    assert replaced["post_verify"]["status"] == "PASS"
    dropped = replaced["dropped_objects"]
    assert [item["name"] for item in dropped] == [
        "industry_panel_history",
        "industry_panel_manifest",
    ]
    assert all(item["type"] == "BASE TABLE" for item in dropped)
    backup = replaced["backup"]
    assert backup["sha256_before_write"] == drifted_sha
    assert _sha256(Path(backup["backup_path"])) == drifted_sha
    assert len(_backup_files(env)) == 2
    assert _main_snapshot(env["db"]) == main_before
    assert _legacy_snapshot(env["db"]) == legacy_before  # extra_keep_me survives --replace
    assert replaced["existing_state"]["extra_backtest_objects"] == ["extra_keep_me"]

    con = duckdb.connect(str(env["db"]), read_only=True)
    try:
        assert (
            con.execute("SELECT COUNT(*) FROM backtest.industry_panel_history").fetchone()[0]
            == 50
        )
        row = con.execute(
            "SELECT value, artifact_id, artifact_sha256 FROM backtest.industry_panel_history "
            "WHERE industry_code = 'C1' AND metric = ?",
            [nonnull_metric],
        ).fetchone()
        assert row == (v2_cell["value"], env["artifact_v2_data"]["artifact_id"], v2_sha)
        identity = con.execute(
            "SELECT DISTINCT artifact_id, artifact_sha256 FROM backtest.industry_panel_history"
        ).fetchall()
        assert identity == [(env["artifact_v2_data"]["artifact_id"], v2_sha)]
        assert con.execute(
            "SELECT COUNT(*) FROM backtest.extra_keep_me"
        ).fetchone()[0] == 1
        assert con.execute(
            "SELECT COUNT(*) FROM backtest.securities"
        ).fetchone()[0] == 2
    finally:
        con.close()

    history = json.loads(_manifest(env["db"])["artifact_history_json"])
    assert len(history) == 2
    assert [entry["artifact_sha256"] for entry in history] == [v1_sha, v2_sha]
    assert history[0]["generated_at"] == env["artifact_data"]["generated_at"]
    assert history[1]["generated_at"] == env["artifact_v2_data"]["generated_at"]
    assert history[1]["imported_at"] == replaced["imported_at"]
    assert replaced["artifact_history"] == history

    # verify-only with v2 passes; with v1 fails (manifest artifact sha mismatch)
    code, payload = _verify(
        importer, env, artifacts=env["artifact_v2"], report_name="verify-v2.json"
    )
    assert code == 0 and payload["status"] == "PASS"
    code, payload = _verify(
        importer, env, artifacts=env["artifact"], report_name="verify-v1.json"
    )
    assert code == 1 and payload["status"] == "FAIL"
    assert "manifest_integrity" in payload["failures"]
    output = capsys.readouterr().out
    assert "--replace dropped ONLY owned objects" in output


def test_replace_on_verified_same_artifact_refreshes_with_backup(
    importer: Any, env: dict[str, Any]
) -> None:
    code, first = _import(importer, env, report_name="import.json")
    assert code == 0 and first["status"] == "IMPORTED"
    main_before = _main_snapshot(env["db"])
    legacy_before = _legacy_snapshot(env["db"])
    db_sha_before_replace = _sha256(env["db"])
    code, replaced = _import(
        importer, env, "--replace", report_name="import-replace.json"
    )
    assert code == 0
    assert replaced["status"] == "IMPORTED"
    assert replaced["action"] == "replace"
    assert replaced["wrote_db"] is True
    assert replaced["post_verify"]["status"] == "PASS"
    assert replaced["backup"]["sha256_before_write"] == db_sha_before_replace
    assert _sha256(Path(replaced["backup"]["backup_path"])) == db_sha_before_replace
    assert len(_backup_files(env)) == 2
    assert [item["name"] for item in replaced["dropped_objects"]] == [
        "industry_panel_history",
        "industry_panel_manifest",
    ]
    assert _main_snapshot(env["db"]) == main_before
    assert _legacy_snapshot(env["db"]) == legacy_before
    assert _panel_count(env["db"]) == 50
    history = json.loads(_manifest(env["db"])["artifact_history_json"])
    assert len(history) == 1
    assert history[0]["artifact_sha256"] == _sha256(env["artifact"])
    assert history[0]["imported_at"] == replaced["imported_at"]
    code, payload = _verify(importer, env, report_name="verify-after-replace.json")
    assert code == 0 and payload["status"] == "PASS"


# --------------------------------------------------------------------------- #
# 5. backup path reuse / refusal, lock, backup failure, artifact errors
# --------------------------------------------------------------------------- #
def test_explicit_backup_path_reused_when_same_content_and_refused_when_mismatched(
    importer: Any, env: dict[str, Any]
) -> None:
    reuse_path = env["tmp"] / "explicit-reuse.duckdb"
    shutil.copy2(env["db"], reuse_path)
    code, payload = _import(
        importer, env, "--backup-path", str(reuse_path), report_name="import-reuse.json"
    )
    assert code == 0, payload.get("error") or payload.get("failures")
    assert payload["status"] == "IMPORTED"
    backup = payload["backup"]
    assert backup["reused_existing_backup"] is True
    assert Path(backup["backup_path"]) == reuse_path.resolve()
    assert backup["copy_seconds"] == 0.0
    assert backup["sha256_backup"] == env["db_sha_before"]
    assert backup["sha256_before_write"] == env["db_sha_before"]
    assert backup["hash_verified_against_current_db"] is True
    assert _backup_files(env) == []  # explicit path lives outside backup_dir
    assert _sha256(reuse_path) == env["db_sha_before"]

    # now the DB has changed; reusing the old snapshot for --replace must be refused
    db_sha_after_import = _sha256(env["db"])
    backups_before = _backup_files(env)
    code, refused = _import(
        importer,
        env,
        "--replace",
        "--backup-path",
        str(reuse_path),
        report_name="import-refused-backup.json",
    )
    assert code == 4
    assert refused["status"] == "BACKUP_FAILED"
    assert refused["wrote_db"] is False
    assert refused["made_backup"] is False
    assert "existing backup" in refused["error"]
    assert _sha256(env["db"]) == db_sha_after_import
    assert _backup_files(env) == backups_before
    assert _sha256(reuse_path) == env["db_sha_before"]
    assert _panel_count(env["db"]) == 50


def test_write_lock_held_exits_4_without_write_or_backup(
    importer: Any, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    from app.core.storage.update_lock import exclusive_update

    lock_file = env["db"].parent / ".value-dashboard.update.lock"
    with exclusive_update(env["db"]):
        assert lock_file.exists()
        code, payload = _run(
            importer,
            env,
            "--backup-dir",
            str(env["backup_dir"]),
            report_name="import-locked.json",
        )
    assert code == 4
    assert payload["status"] == "LOCKED"
    assert payload["exit_code"] == 4
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert "write lock is already active" in payload["error"]
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _panel_count(env["db"]) == 0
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
    assert _panel_count(env["db"]) == 0
    assert _panel_count(env["db"], "industry_panel_manifest") == 0


def test_invalid_artifact_missing_db_or_missing_artifact_exits_2_without_write(
    importer: Any, env: dict[str, Any]
) -> None:
    # 1) trust boundary violation (backtest_eligible claim)
    bad_trust = _make_artifact()
    bad_trust["trust"]["backtest_eligible"] = True
    _write_artifact(env["artifact"], bad_trust)
    code, payload = _import(importer, env, report_name="import-bad-trust.json")
    assert code == 2
    assert payload["status"] == "ARTIFACT_INVALID"
    assert payload["wrote_db"] is False
    assert payload["made_backup"] is False
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []
    assert _panel_count(env["db"]) == 0

    # 2) artifact passes validate_artifact but lacks generated_at (importer contract)
    no_generated = _make_artifact()
    del no_generated["generated_at"]
    _write_artifact(env["artifact"], no_generated)
    code, payload = _import(importer, env, report_name="import-no-generated.json")
    assert code == 2
    assert payload["status"] == "ARTIFACT_INVALID"
    assert "generated_at" in payload["error"]
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []

    # 3) missing artifact file
    code, payload = _run(
        importer,
        env,
        "--backup-dir",
        str(env["backup_dir"]),
        report_name="import-missing-artifact.json",
        artifact=env["tmp"] / "does-not-exist.json",
    )
    assert code == 2
    assert payload["status"] == "ARTIFACT_INVALID"
    assert "artifact 不存在" in payload["error"]
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []

    # 4) missing DB (never created by the importer)
    _write_artifact(env["artifact"], env["artifact_data"])
    missing_db = env["tmp"] / "missing.duckdb"
    report = env["tmp"] / "import-missing-db.json"
    code = importer.main(
        [
            "--db-path",
            str(missing_db),
            "--artifact",
            str(env["artifact"]),
            "--backup-dir",
            str(env["backup_dir"]),
            "--report",
            str(report),
        ]
    )
    assert code == 2
    assert not missing_db.exists()
    assert json.loads(report.read_text(encoding="utf-8"))["status"] == "FAIL"
    assert _backup_files(env) == []

    # 5) verify-only with missing DB / missing artifact -> 2
    code, payload = _run(
        importer,
        env,
        "--verify-only",
        report_name="verify-missing-artifact.json",
        artifact=env["tmp"] / "does-not-exist.json",
    )
    assert code == 2 and payload["status"] == "FAIL"
    code = importer.main(
        [
            "--db-path",
            str(missing_db),
            "--artifact",
            str(env["artifact"]),
            "--verify-only",
            "--report",
            str(env["tmp"] / "verify-missing-db.json"),
        ]
    )
    assert code == 2
    assert not missing_db.exists()
    assert _sha256(env["db"]) == env["db_sha_before"]


def test_import_creates_backtest_schema_when_baseline_absent(
    importer: Any, env: dict[str, Any]
) -> None:
    db2 = env["tmp"] / "no-backtest.duckdb"
    _make_db(db2, with_backtest=False)
    env2 = {
        **env,
        "db": db2,
        "backup_dir": env["tmp"] / "backups-empty",
        "db_sha_before": _sha256(db2),
        "db_size_before": db2.stat().st_size,
    }
    main_before = _main_snapshot(db2)
    # dry-run says import even when --replace is passed (nothing owned to drop)
    code, dry = _run(importer, env2, "--dry-run", "--replace", report_name="dry-empty.json")
    assert code == 0 and dry["action"] == "import"
    assert dry["existing_state"]["schema_exists"] is False
    code, payload = _import(importer, env2, "--replace", report_name="import-empty.json")
    assert code == 0, payload.get("error") or payload.get("failures")
    assert payload["status"] == "IMPORTED"
    assert payload["action"] == "import"
    assert payload["dropped_objects"] == []
    assert payload["post_verify"]["status"] == "PASS"
    assert _main_snapshot(db2) == main_before
    manifest = _manifest(db2)
    assert json.loads(manifest["legacy_backtest_objects_before_json"]) == {}
    assert _panel_count(db2) == 50
    code, verify = _verify(importer, env2, report_name="verify-empty.json")
    assert code == 0 and verify["status"] == "PASS"
    assert verify["legacy"]["current_present"] == []
    assert verify["extra_backtest_objects"] == []


def test_cli_mutually_exclusive_flags_exit_2(
    importer: Any, env: dict[str, Any]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        importer.main(
            [
                "--db-path",
                str(env["db"]),
                "--artifact",
                str(env["artifact"]),
                "--verify-only",
                "--replace",
            ]
        )
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        importer.main(
            [
                "--db-path",
                str(env["db"]),
                "--artifact",
                str(env["artifact"]),
                "--verify-only",
                "--dry-run",
            ]
        )
    assert excinfo.value.code == 2
    assert _sha256(env["db"]) == env["db_sha_before"]
    assert _backup_files(env) == []


def test_real_new_artifact_if_present_matches_25x7x19_contract(importer: Any) -> None:
    """Optional integration probe: skipped until the real 25-metric artifact exists."""
    artifact_path = importer.default_artifact_path()
    if not artifact_path.is_file():
        pytest.skip(
            "new 25-metric artifact not built yet at its planning path; "
            "skipping optional real-artifact contract probe"
        )
    from scripts import industry_screen

    artifact, artifact_sha = importer._load_artifact_with_sha(artifact_path)
    rows = importer._extract_expected_rows(artifact, artifact_sha)
    assert artifact["schema_version"] == industry_screen.SCHEMA_VERSION
    assert len(artifact["metrics_catalog"]) == 25
    assert len(artifact["years"]) == 7
    assert {len(year["industries"]) for year in artifact["years"].values()} == {19}
    assert len(rows) == 25 * 7 * 19
    assert len({importer._row_key(row) for row in rows}) == len(rows)
    metric_index = importer.HISTORY_VALUE_COLUMNS.index("metric")
    assert {row[metric_index] for row in rows} == set(artifact["metrics_catalog"])
