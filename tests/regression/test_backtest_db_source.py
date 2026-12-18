"""D2: read-only DuckDB ``backtest`` schema → StagingData / runner / CLI.

2026-12-18 backtest delivery (PLAN §5 DB contract).  Everything here runs on a
temporary demo-derived fixture DB + matching staging parquet; no test touches
the formal ``data/valuedashboard.duckdb``.  Covers:

- equivalence of ``from_backtest_db`` with ``from_backtest_staging`` for the
  same data/filters (snapshot hash + manifest + public readers + annual
  supplement, including the DATE-only vs timestamp isoformat trap);
- DB source-manifest provenance (layout/db_path/tables/hash from import-time
  verification, overlay/terminal audit preserved for ``event_study`` audit);
- runner envelope equivalence (``run_definition_from_db`` vs staging) and CLI
  ``--source db`` end-to-end / default staging compatibility;
- CLI mutual-exclusion + default-DB-path validation, exit codes;
- missing DB/schema/manifest/table/column, malformed or unverified manifest;
- read-only behavior (read_only connection requested; DB bytes/WAL untouched).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import pytest
from typer.testing import CliRunner

from app.core.backtest import build_demo_market, demo_definition, run_backtest
from app.core.backtest.contracts import BacktestError, DataContractError
from app.core.backtest.db_source import from_backtest_db
from app.core.backtest.runner import run_definition_from_db, run_definition_from_staging
from app.core.backtest.staging import from_backtest_staging
from app.core.backtest.synthetic import DEMO_CODES

TABLES: tuple[str, ...] = (
    "prices", "securities", "actions", "terminals", "financial", "industry",
    "shares", "benchmark", "benchmark_price", "benchmark_proxy", "annual_metric_supplement",
)
EMPTY_COLUMNS: dict[str, list[str]] = {
    "benchmark_price": ["index_code", "trade_date", "open", "close", "source", "is_total_return", "name"],
    "benchmark_proxy": [
        "index_code", "trade_date", "open", "high", "low", "close", "is_total_return",
        "is_proxy", "source", "proxy_symbol", "name", "official_tr_code", "notes", "quality",
    ],
}
SUPP_COLS: list[str] = [
    "stock_code", "target_year", "report_date", "pub_date", "available_at", "roe",
    "ocf_to_net_profit", "debt_ratio", "net_margin", "parent_np_est", "ocf_est",
    "ocf_method", "revenue_est", "net_profit_total", "eps_ttm", "total_share", "mb_revenue",
    "cfo_to_np", "cfo_to_or", "liability_to_asset", "source", "derivation_version", "derivation",
]


# ── fixture builders (demo market → staging-shaped frames → parquet → DuckDB) ──


def _demo_frames() -> dict[str, pd.DataFrame]:
    data = build_demo_market()
    frames: dict[str, pd.DataFrame] = {}

    frames["securities"] = pd.DataFrame([{
        "stock_code": s.stock_code, "name": s.name, "exchange": s.exchange,
        "listing_date": s.listing_date, "ipo_date": s.listing_date,
        "out_date": s.delisting_date, "bs_name": s.name,
    } for s in data.securities()])

    price_rows = []
    for code in DEMO_CODES:
        for b in data.price_bars(code):
            price_rows.append({
                "stock_code": code, "date": b.trade_date, "open": b.open, "high": b.high,
                "low": b.low, "close": b.close, "preclose": b.pre_close, "volume": b.volume,
                "amount": None, "adjustflag": "raw", "tradestatus": int(b.tradestatus),
                "is_st": 1 if b.is_st else 0, "status_known": True,
                "status_source": "fixture_status",
            })
    frames["prices"] = pd.DataFrame(price_rows)

    frames["actions"] = pd.DataFrame([{
        "stock_code": e.stock_code, "event_date": e.event_date,
        "cash_per_share": e.cash_per_share, "bonus_per_share": e.bonus_per_share,
        "transfer_per_share": e.transfer_per_share, "rights_ratio": e.rights_ratio,
        "rights_price": e.rights_price, "share_event_class": e.share_event_class,
        "status": e.status, "flags": ";".join(e.flags), "xdxr_fenhong": e.xdxr_fenhong,
        "xdxr_songzhuangu": e.xdxr_songzhuangu, "announcement_date": e.announcement_date,
    } for e in data.corporate_actions()])

    term_rows = []
    for code in DEMO_CODES:
        t = data.terminal(code)
        if t is None:
            continue
        term_rows.append({
            "stock_code": t.stock_code, "settlement_status": t.settlement_status,
            "settlement_type": t.settlement_type, "offer_price": t.offer_price,
            "swap_ratio": t.swap_ratio, "successor_price": t.successor_price,
            "cash_per_old_share": t.cash_per_old_share, "successor_code": t.successor_code,
        })
    frames["terminals"] = pd.DataFrame(term_rows)

    frames["industry"] = pd.DataFrame([{
        "stock_code": o.stock_code, "report_date": o.report_date, "taxonomy": o.taxonomy,
        "level1_code": o.level1_code, "level1_name": o.level1_name,
        "level2_code": o.level2_code, "level2_name": o.level2_name,
        "available_at": o.available_at, "availability_basis": o.availability_basis,
        "source": o.source, "disclosure_source": o.disclosure_source,
        "certified": o.certified, "statutory_deadline": o.statutory_deadline,
        "actual_announcement_at": o.actual_announcement_at,
        "announcement_evidence_ref": o.announcement_evidence_ref,
    } for o in data.industry])

    share_rows = []
    for code in DEMO_CODES:
        for year in range(2014, 2025):
            share_rows.append({
                "stock_code": code, "effective_date": dt.date(year, 1, 2),
                "total_shares": 1_000_000_000.0,
                "available_at": dt.datetime(year, 1, 2, 8, 0), "source": "synthetic_demo",
            })
    frames["shares"] = pd.DataFrame(share_rows)

    frames["financial"] = pd.DataFrame([{
        "stock_code": o.stock_code, "statement": o.statement, "report_date": o.report_date,
        "field_name": o.field_name, "value": o.value, "available_at": o.available_at,
        "version_key": o.version_key, "announcement_id": o.announcement_id,
        "revision_kind": o.revision_kind, "certified": o.certified, "unit": o.unit,
        "version_order": o.version_order, "period_end": o.period_end,
        "observation_kind": o.observation_kind, "usable_pit_candidate": True,
        "period_report_flag": "official_periodic_report",
        "first_disclosure_status": "original_confirmed",
        "review_status": "usable_pit_candidate", "ambiguous_same_day": False,
        "quarantine_reason": "", "cninfo_report_period_mismatch": False,
    } for o in data.financial])

    frames["benchmark"] = pd.DataFrame([{
        "index_code": p.benchmark_id, "trade_date": p.trade_date, "open": p.open,
        "close": p.close, "is_total_return": p.is_total_return, "source": p.source,
        "name": p.name,
    } for p in data.benchmark_points("DEMO300")])

    for name in ("benchmark_price", "benchmark_proxy"):
        frames[name] = pd.DataFrame(columns=EMPTY_COLUMNS[name])

    base_supp = {
        "roe": 0.05, "ocf_to_net_profit": 1.0, "debt_ratio": 0.3, "net_margin": 0.1,
        "parent_np_est": 1e8, "ocf_est": 1e8, "ocf_method": "CFOToNP*netProfit",
        "revenue_est": 1e9, "net_profit_total": 1.2e8, "eps_ttm": 0.1,
        "total_share": 1e9, "mb_revenue": 1e9, "cfo_to_np": 1.0, "cfo_to_or": 0.1,
        "liability_to_asset": 0.3, "source": "baostock_original_derived_v1",
        "derivation_version": "baostock_original_derived_v1", "derivation": "fixture derived",
    }
    supp_rows = []
    for code, year, avail in (
        ("600007", 2019, dt.datetime(2020, 4, 25)),
        ("600007", 2020, dt.datetime(2021, 4, 25)),
        ("600009", 2022, dt.datetime(2023, 4, 25)),  # not in selected demo codes
    ):
        row: dict[str, Any] = {
            "stock_code": code, "target_year": year,
            "report_date": dt.date(year, 12, 31), "pub_date": dt.date(year + 1, 4, 20),
            "available_at": avail, **base_supp,
        }
        if code == "600007" and year == 2019:
            row["debt_ratio"] = float("nan")  # NaN → None parity trap
        supp_rows.append(row)
    frames["annual_metric_supplement"] = pd.DataFrame(supp_rows, columns=SUPP_COLS)
    return frames


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_staging(staging: Path, frames: dict[str, pd.DataFrame]) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    for name, frame in frames.items():
        frame.to_parquet(staging / f"{name}.parquet", index=False)
    actions_sha = _sha256(staging / "actions.parquet")
    (staging / "actions_official_overlay_manifest.json").write_text(json.dumps({
        "present": True, "provider_kind": "fixture", "source": "fixture_overlay",
        "rule": "fixture_rule", "overrides": 0, "same": 0, "override": 0,
        "official_sha256": None, "fetched_codes": 0, "official_rows": 0,
        "holder_skips": 0, "sources": ["fixture_overlay"], "cninfo": {"rows": 0},
        "sina": {"rows": 0}, "holder_class_dividends": {}, "placeholder_dedup": {},
        "staging_actions_sha256": actions_sha,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    terms = pd.read_parquet(staging / "terminals.parquet")
    status = terms["settlement_status"].astype(str)
    types = terms["settlement_type"].astype(str)
    settled = [
        {"stock_code": str(row["stock_code"]), "settlement_type": str(row["settlement_type"])}
        for _, row in terms[status == "settled"].iterrows()
    ]
    (staging / "terminal_settlements_manifest.json").write_text(json.dumps({
        "present": True, "terminals_sha256": _sha256(staging / "terminals.parquet"),
        "policy": "fixture_policy", "n_total": int(len(terms)),
        "n_settled_override": int((status == "settled").sum()),
        "n_swap": int(((status == "settled") & (types == "swap_merger")).sum()),
        "n_cash_offer": int(((status == "settled") & (types == "cash_offer")).sum()),
        "n_left_missing": int((status != "settled").sum()),
        "settled": settled, "sources": ["fixture_terminal"],
        "suspended_through_delisting": {"suspended_through_delisting": 0},
        "alternate_sensitivity": {},
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _manifest_for(staging: Path, frames: dict[str, pd.DataFrame]) -> dict[str, str]:
    """Build the frozen ``backtest.dataset_manifest`` contract for the fixture."""
    shas = {t: _sha256(staging / f"{t}.parquet") for t in TABLES}
    counts = {t: int(len(frames[t])) for t in TABLES}
    om = json.loads(
        (staging / "actions_official_overlay_manifest.json").read_text(encoding="utf-8")
    )
    tm = json.loads(
        (staging / "terminal_settlements_manifest.json").read_text(encoding="utf-8")
    )
    terms = frames["terminals"]
    status = terms["settlement_status"].astype(str)
    types = terms["settlement_type"].astype(str)
    source_manifest = {
        "staging_root": str(staging),
        "layout": "backtest-staging",
        "annual_metric_supplement_file": {
            "path": "annual_metric_supplement.parquet",
            "sha256": shas["annual_metric_supplement"],
        },
        "actions_official_overlay": {
            "file": "actions_official_overlay_manifest.json",
            "manifest_sha256": _sha256(staging / "actions_official_overlay_manifest.json"),
            "actions_sha256": shas["actions"],
            "hash_verified": True,
            "source": om.get("source"), "rule": om.get("rule"),
            "overrides": om.get("overrides"), "same": om.get("same"),
            "override": om.get("override"), "official_sha256": om.get("official_sha256"),
            "fetched_codes": om.get("fetched_codes"), "official_rows": om.get("official_rows"),
            "holder_skips": om.get("holder_skips"), "sources": om.get("sources"),
            "cninfo": om.get("cninfo"), "sina": om.get("sina"),
            "holder_class_dividends": om.get("holder_class_dividends"),
            "placeholder_dedup": om.get("placeholder_dedup"),
        },
        "terminal_settlements": {
            "file": "terminal_settlements_manifest.json",
            "manifest_sha256": _sha256(staging / "terminal_settlements_manifest.json"),
            "terminals_sha256": shas["terminals"],
            "hash_verified": True, "counts_verified": True,
            "policy": tm.get("policy"), "n_total": int(len(terms)),
            "n_settled_override": int((status == "settled").sum()),
            "n_swap": int(((status == "settled") & (types == "swap_merger")).sum()),
            "n_cash_offer": int(((status == "settled") & (types == "cash_offer")).sum()),
            "n_left_missing": int((status != "settled").sum()),
            "settled": tm.get("settled"),
            "sources": tm.get("sources"),
        },
    }
    per_table = {
        t: {
            "parquet_rows": counts[t], "db_rows": counts[t], "match": True,
            "schema_match": True, "row_count_match": True, "parquet_sha256": shas[t],
        }
        for t in TABLES
    }
    verification = {
        "verified_at": "2026-12-18T00:00:01+00:00",
        "hash_verified": True, "source_sha256_match": True, "row_count_match": True,
        "schema_match": True, "old_tables_unchanged": True,
        "actions_overlay_hash_verified": True,
        "terminal_settlements_counts_verified": True, "per_table": per_table,
    }
    return {
        "schema_version": "backtest-schema-v1",
        "builder": "scripts/import_backtest_db.py",
        "imported_at": "2026-12-18T00:00:02+00:00",
        "source_staging_dir": str(staging),
        "source_staging_name": staging.name,
        "source_table_sha256_json": json.dumps(shas),
        "row_counts_json": json.dumps(counts),
        "source_manifest_json": json.dumps(source_manifest),
        "source_build_summary_json": "{}",
        "old_tables_fingerprint_json": json.dumps({
            "schema": "main", "catalog": "fixture", "captured_at": "2026-12-18T00:00:00+00:00",
            "object_count": 0, "base_table_count": 0, "view_count": 0, "objects": [],
            "fingerprint_sha256": "0" * 64,
        }),
        "table_schemas_json": json.dumps({
            t: [[c, str(dtype)] for c, dtype in frames[t].dtypes.items()] for t in TABLES
        }),
        "db_table_fingerprint_json": json.dumps({
            t: {"rows": counts[t], "hash_sum": "0", "hash_xor": "0",
                "fingerprint_sha256": "0" * 64} for t in TABLES
        }),
        "import_verification_json": json.dumps(verification),
    }


def _write_db(db_path: Path, staging: Path, manifest: dict[str, str] | None) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE SCHEMA IF NOT EXISTS backtest")
        for table in TABLES:
            con.execute(
                f'CREATE TABLE backtest."{table}" AS SELECT * FROM read_parquet(?)',
                [str(staging / f"{table}.parquet")],
            )
        if manifest is not None:
            con.execute("CREATE TABLE backtest.dataset_manifest (key VARCHAR, value VARCHAR)")
            con.executemany(
                "INSERT INTO backtest.dataset_manifest (key, value) VALUES (?, ?)",
                list(manifest.items()),
            )
    finally:
        con.close()


def _build_fixture(root: Path) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    staging = root / "staging"
    frames = _demo_frames()
    _write_staging(staging, frames)
    manifest = _manifest_for(staging, frames)
    db = root / "fixture.duckdb"
    _write_db(db, staging, manifest)
    return {"root": root, "staging": staging, "frames": frames, "manifest": manifest, "db": db}


def _replace_manifest(db: Path, rows: dict[str, str]) -> None:
    con = duckdb.connect(str(db))
    try:
        con.execute("DELETE FROM backtest.dataset_manifest")
        con.executemany(
            "INSERT INTO backtest.dataset_manifest (key, value) VALUES (?, ?)",
            list(rows.items()),
        )
    finally:
        con.close()


def _write_definition(path: Path, mode: str = "portfolio") -> Path:
    path.write_text(json.dumps(demo_definition(mode), ensure_ascii=False), encoding="utf-8")
    return path


def _write_codes(path: Path, codes: list[str] | None = None) -> Path:
    path.write_text(json.dumps(list(codes or DEMO_CODES)), encoding="utf-8")
    return path


def _select_kwargs() -> dict[str, Any]:
    return {
        "stock_codes": list(DEMO_CODES),
        "date_from": "2019-01-01",
        "date_to": "2022-12-31",
        "benchmark_id": "DEMO300",
    }


def _fake_envelope(db_path: Path) -> dict[str, Any]:
    """Minimal runner envelope for CLI argument-plumbing tests (no DB read)."""
    return {
        "result": {
            "definition": {"name": "fake"}, "run_id": "run-fake", "config_hash": "cfg",
            "snapshot_hash": "snap", "result_hash": "res", "verdict": "PARTIAL",
            "reason_codes": [],
            "payload": {"cohorts": [], "audit": {}, "overall_verdict": "PARTIAL",
                        "selection_verified": False},
        },
        "price_window": {"date_from": None, "date_to": None, "inferred": True,
                         "price_override_only": False},
        "staging_warnings": [],
        "staging_manifest": {
            "kind": "backtest_duckdb",
            "sources": {
                "layout": "backtest-duckdb", "db_path": str(db_path), "schema": "backtest",
                "schema_version": "backtest-schema-v1",
                "imported_at": "2026-12-18T00:00:02+00:00",
                "source_staging_name": "fixture",
                "hash_verified": True, "hash_verification_stage": "import",
            },
            "snapshot": {},
        },
    }


def _invoke_cli(args: list[str]) -> Any:
    from app.cli.main import app

    return CliRunner().invoke(app, args)


# ── equivalence ─────────────────────────────────────────────────────────────


def test_db_reader_equivalent_to_staging_parquet(tmp_path: Path):
    fx = _build_fixture(tmp_path)
    kw = _select_kwargs()
    db_data = from_backtest_db(fx["db"], **kw)
    st_data = from_backtest_staging(
        fx["staging"], financial_path=fx["staging"] / "financial.parquet", **kw
    )

    assert db_data.snapshot_hash() == st_data.snapshot_hash()
    assert db_data.snapshot_manifest() == st_data.snapshot_manifest()
    assert db_data.staging_warnings == st_data.staging_warnings
    counts = db_data.snapshot_manifest()["counts"]
    assert counts["prices"] == 8352 and counts["financial_observations"] == 1325
    assert counts["annual_metric_supplement"] == 2  # 600009 filtered out
    assert db_data.securities() == st_data.securities()
    assert db_data.corporate_actions() == st_data.corporate_actions()
    assert db_data.terminal("600008") == st_data.terminal("600008")
    assert db_data.industry == st_data.industry
    assert db_data.financial == st_data.financial
    assert db_data.benchmark_points("DEMO300") == st_data.benchmark_points("DEMO300")
    assert db_data.price_bars("600001", dt.date(2020, 1, 1), dt.date(2020, 12, 31)) == (
        st_data.price_bars("600001", dt.date(2020, 1, 1), dt.date(2020, 12, 31))
    )

    # annual supplement: NaN → None and DATE-only isoformat must match parquet path
    cutoff = dt.datetime(2020, 5, 1)
    supp_db = db_data.annual_metric_supplement_for("600007", 2019, cutoff)
    supp_st = st_data.annual_metric_supplement_for("600007", 2019, cutoff)
    assert supp_db == supp_st and len(supp_db) == 1
    assert supp_db[0]["debt_ratio"] is None and supp_db[0]["report_date"] == "2019-12-31"
    assert supp_db[0]["pub_date"] == "2020-04-20"
    assert supp_db[0]["available_at"] == "2020-04-25T00:00:00"
    assert db_data.annual_metric_supplement_for("600009", 2022, dt.datetime(2024, 1, 1)) == []
    assert db_data.annual_metric_supplement_manifest() == st_data.annual_metric_supplement_manifest()

    # staging audit blocks are identical (only layout/db metadata differ)
    for key in ("staging_root", "annual_metric_supplement_file", "actions_official_overlay",
                "terminal_settlements"):
        assert db_data.staging_sources[key] == st_data.staging_sources[key]


def test_full_run_record_equivalent_except_timestamp(tmp_path: Path):
    fx = _build_fixture(tmp_path)
    db_data = from_backtest_db(fx["db"], **_select_kwargs())
    st_data = from_backtest_staging(
        fx["staging"], financial_path=fx["staging"] / "financial.parquet", **_select_kwargs()
    )
    definition = demo_definition("research_ab")
    run_db = run_backtest(definition, db_data)
    run_st = run_backtest(definition, st_data)
    assert run_db["snapshot_hash"] == run_st["snapshot_hash"]
    assert run_db["result_hash"] == run_st["result_hash"]
    assert run_db["payload"] == run_st["payload"]
    assert run_db["snapshot_manifest"] == run_st["snapshot_manifest"]
    diff_keys = {k for k in run_db if run_db.get(k) != run_st.get(k)}
    assert diff_keys <= {"generated_at"}, diff_keys


def test_default_benchmark_id_is_000300_and_filters_benchmark(tmp_path: Path):
    fx = _build_fixture(tmp_path)
    kw = dict(stock_codes=list(DEMO_CODES), date_from="2019-01-01", date_to="2022-12-31")
    db_data = from_backtest_db(fx["db"], **kw)  # default benchmark_id="000300"
    st_data = from_backtest_staging(
        fx["staging"], financial_path=fx["staging"] / "financial.parquet",
        benchmark_id="000300", **kw,
    )
    assert db_data.benchmark_points("DEMO300") == []
    assert db_data.benchmark_points("000300") == []
    assert db_data.snapshot_hash() == st_data.snapshot_hash()
    assert db_data.snapshot_manifest()["counts"]["benchmark_points"] == 0
    assert db_data.snapshot_manifest()["counts"]["prices"] == (
        st_data.snapshot_manifest()["counts"]["prices"]
    )


def test_code_and_date_filters_match_staging(tmp_path: Path):
    fx = _build_fixture(tmp_path)
    kw = dict(stock_codes=["600001", "600002"], date_from="2020-03-01", date_to="2020-06-30",
              benchmark_id="DEMO300")
    # stock_codes is documented as Iterable: pass a one-shot generator to make
    # sure the reader materialises it before reusing it for the StagingData filter.
    db_data = from_backtest_db(fx["db"], **{**kw, "stock_codes": iter(["600001", "600002"])})
    st_data = from_backtest_staging(
        fx["staging"], financial_path=fx["staging"] / "financial.parquet", **kw
    )
    assert db_data.snapshot_hash() == st_data.snapshot_hash()
    assert db_data.staging_warnings == st_data.staging_warnings
    assert {s.stock_code for s in db_data.securities()} == {"600001", "600002"}
    bars = db_data.price_bars("600001")
    assert bars and all(
        dt.date(2020, 3, 1) <= b.trade_date <= dt.date(2020, 6, 30) for b in bars
    )
    assert db_data.price_bar("600001", dt.date(2020, 2, 28)) is None
    actions = db_data.corporate_actions()
    assert [(a.stock_code, a.event_date) for a in actions] == [("600001", dt.date(2020, 6, 15))]
    assert db_data.terminal("600008") is None
    assert {o.stock_code for o in db_data.industry} <= {"600001", "600002"}
    assert {o.stock_code for o in db_data.financial} <= {"600001", "600002"}
    bench = db_data.benchmark_points("DEMO300")
    assert bench and bench[0].trade_date >= dt.date(2020, 2, 20)
    assert bench[-1].trade_date <= dt.date(2020, 6, 30)
    assert db_data.annual_metric_supplement_manifest() == {"present": False, "n_rows": 0}


# ── source manifest / audit provenance ─────────────────────────────────────


def test_source_manifest_provenance_and_event_study_audit(tmp_path: Path):
    fx = _build_fixture(tmp_path)
    data = from_backtest_db(fx["db"], **_select_kwargs())
    manifest = data.staging_manifest()
    assert manifest["kind"] == "backtest_duckdb"
    src = manifest["sources"]
    raw = fx["manifest"]
    counts = json.loads(raw["row_counts_json"])
    shas = json.loads(raw["source_table_sha256_json"])
    verification = json.loads(raw["import_verification_json"])
    rows = json.loads(raw["source_manifest_json"])

    assert src["layout"] == "backtest-duckdb"
    assert src["staging_source_layout"] == "backtest-staging"
    assert src["staging_root"] == rows["staging_root"]
    assert src["db_path"] == str(fx["db"].resolve())
    assert src["schema"] == "backtest"
    assert src["schema_version"] == "backtest-schema-v1"
    assert src["builder"] == "scripts/import_backtest_db.py"
    assert src["imported_at"] == "2026-12-18T00:00:02+00:00"
    assert src["source_staging_dir"] == str(fx["staging"])
    assert src["source_staging_name"] == "staging"
    assert src["tables"] == {
        t: {"row_count": counts[t], "source_parquet_sha256": shas[t]} for t in TABLES
    }

    # hash_verified is copied from actual import-time verification evidence
    assert src["hash_verified"] is True
    assert src["hash_verification_stage"] == "import"
    assert src["hash_verified_at"] == verification["verified_at"]
    assert src["import_verification"] == verification
    assert src["import_verification"]["per_table"]["prices"]["match"] is True
    # live checks performed by the reader are recorded separately and truthful
    live = src["read_time_verification"]
    assert live["manifest_row_counts_match_db"] is True
    assert live["required_columns_present"] is True
    assert live["table_hashes_recomputed_at_read"] is False
    assert live["schema_present"] is True and live["tables_present"] is True
    assert src["old_tables_fingerprint"]["fingerprint_sha256"] == "0" * 64
    assert src["old_tables_fingerprint"]["unchanged_at_import"] is True
    assert src["annual_metric_supplement_file"] == {
        "path": "annual_metric_supplement.parquet",
        "sha256": shas["annual_metric_supplement"],
    }

    # overlay + terminal audit blocks preserved verbatim
    overlay = src["actions_official_overlay"]
    assert overlay == rows["actions_official_overlay"]
    assert overlay["hash_verified"] is True
    assert overlay["actions_sha256"] == shas["actions"]
    assert overlay["manifest_sha256"] == _sha256(
        fx["staging"] / "actions_official_overlay_manifest.json"
    )
    assert overlay["source"] == "fixture_overlay" and overlay["sources"] == ["fixture_overlay"]
    term = src["terminal_settlements"]
    assert term == rows["terminal_settlements"]
    assert term["hash_verified"] is True and term["counts_verified"] is True
    assert (term["n_total"], term["n_settled_override"], term["n_cash_offer"],
            term["n_swap"], term["n_left_missing"]) == (1, 1, 1, 0, 0)
    assert term["settled"] == [{"stock_code": "600008", "settlement_type": "cash_offer"}]

    # annual supplement provenance: staging-compatible in audit, DB table in full block
    annual = data.annual_metric_supplement_manifest()
    assert annual["present"] is True and annual["n_rows"] == 2
    assert annual["file"] == "annual_metric_supplement.parquet"
    assert annual["sha256"] == shas["annual_metric_supplement"]
    assert annual["sources"] == ["baostock_original_derived_v1"]
    full_supp = manifest["annual_metric_supplement"]
    assert full_supp["db_table"] == "backtest.annual_metric_supplement"
    assert full_supp["origin"] == "backtest-duckdb"
    assert full_supp["sha256_basis"].startswith("import-time sha256")

    # event_study audit consumes overlay/terminal/annual blocks from staging_sources
    run = run_backtest(demo_definition("research_ab"), data)
    payload = run["payload"]
    audit = payload["audit"]
    warnings = payload["warnings"]
    assert audit["actions_official_overlay"] == overlay
    assert audit["terminal_settlements"] == term
    assert audit["annual_metric_supplement"] == annual
    assert "OFFICIAL_CNINFO_DIVIDEND_ACTION_OVERLAY" in warnings
    assert "TERMINAL_SETTLEMENT_OVERLAY" in warnings
    assert "ANNUAL_METRIC_SUPPLEMENT_DERIVED_BAOSTOCK" in warnings


# ── runner / CLI ───────────────────────────────────────────────────────────


def test_run_definition_from_db_matches_staging_envelope(tmp_path: Path):
    fx = _build_fixture(tmp_path)
    def_file = _write_definition(tmp_path / "research_ab.json", "research_ab")
    codes_file = _write_codes(tmp_path / "codes.json")
    out_db = tmp_path / "run-db.json"
    out_st = tmp_path / "run-st.json"

    env_db = run_definition_from_db(
        def_file, fx["db"], stock_codes_path=codes_file,
        date_from="2019-01-01", date_to="2021-12-31", out_path=out_db,
    )
    env_st = run_definition_from_staging(
        def_file, fx["staging"], stock_codes_path=codes_file,
        date_from="2019-01-01", date_to="2021-12-31", out_path=out_st,
    )
    assert set(env_db) == set(env_st) == {
        "result", "price_window", "staging_warnings", "staging_manifest"
    }
    assert env_db["price_window"] == env_st["price_window"]
    assert env_db["price_window"]["date_from"] == "2019-01-01"
    assert env_db["price_window"]["date_to"] == "2021-12-31"
    assert env_db["staging_warnings"] == env_st["staging_warnings"]
    assert env_db["staging_manifest"]["kind"] == "backtest_duckdb"
    assert env_st["staging_manifest"]["kind"] == "staging_parquet"
    assert env_db["staging_manifest"]["snapshot"] == env_st["staging_manifest"]["snapshot"]
    assert env_db["staging_manifest"]["sources"]["layout"] == "backtest-duckdb"

    saved_db = json.loads(out_db.read_text(encoding="utf-8"))
    saved_st = json.loads(out_st.read_text(encoding="utf-8"))
    assert saved_db["snapshot_hash"] == saved_st["snapshot_hash"]
    assert saved_db["result_hash"] == saved_st["result_hash"]
    assert saved_db["payload"] == saved_st["payload"]
    diff_keys = {k for k in saved_db if saved_db.get(k) != saved_st.get(k)}
    assert diff_keys <= {"generated_at"}, diff_keys
    # CLI/runner date override applied to formation dates (2022-05-02 filtered out)
    assert saved_db["definition"]["formation"]["dates"] == ["2019-05-01", "2020-05-01"]


def test_run_definition_from_db_missing_db_raises_backtest_error(tmp_path: Path):
    def_file = _write_definition(tmp_path / "portfolio.json", "portfolio")
    with pytest.raises(BacktestError, match="backtest DB not found"):
        run_definition_from_db(def_file, tmp_path / "absent.duckdb")


def test_cli_source_db_end_to_end_and_default_staging(tmp_path: Path):
    fx = _build_fixture(tmp_path)
    def_file = _write_definition(tmp_path / "portfolio.json", "portfolio")
    out_db = tmp_path / "cli-db-run.json"
    result = _invoke_cli([
        "backtest", "run", "--source", "db", "--db-path", str(fx["db"]),
        "--definition", str(def_file), "--output", str(out_db),
    ])
    assert result.exit_code == 0, result.output
    saved_db = json.loads(out_db.read_text(encoding="utf-8"))
    assert saved_db["verdict"] == "CERTIFIED"
    assert saved_db["payload"]["audit"]["lookahead_guard"] is True
    # stdout summary carries compact DB provenance without dumping the full manifest
    output = result.output
    marker = "\n完整 run 已写入:"
    assert marker in output
    summary = json.loads(output[: output.index(marker)])
    assert summary["data_source"]["kind"] == "backtest_duckdb"
    assert summary["data_source"]["layout"] == "backtest-duckdb"
    assert summary["data_source"]["db_path"] == str(fx["db"].resolve())
    assert summary["data_source"]["schema_version"] == "backtest-schema-v1"
    assert summary["data_source"]["hash_verified"] is True
    assert summary["data_source"]["hash_verification_stage"] == "import"
    assert summary["snapshot_hash"] == saved_db["snapshot_hash"]

    # default --source staging stays backward compatible (only --staging-dir)
    out_st = tmp_path / "cli-st-run.json"
    result_st = _invoke_cli([
        "backtest", "run", "--staging-dir", str(fx["staging"]),
        "--definition", str(def_file), "--output", str(out_st), "--quiet",
    ])
    assert result_st.exit_code == 0, result_st.output
    saved_st = json.loads(out_st.read_text(encoding="utf-8"))
    assert saved_st["verdict"] == "CERTIFIED"
    assert saved_st["snapshot_hash"] == saved_db["snapshot_hash"]
    assert saved_st["result_hash"] == saved_db["result_hash"]
    assert "CERTIFIED" in result_st.output


def test_cli_source_validation_and_db_path_defaults(tmp_path: Path, monkeypatch):
    fx = _build_fixture(tmp_path)
    def_file = _write_definition(tmp_path / "portfolio.json", "portfolio")
    staging = fx["staging"]
    db = fx["db"]

    # invalid --source
    bad_source = _invoke_cli([
        "backtest", "run", "--source", "duckdb", "--definition", str(def_file),
        "--staging-dir", str(staging),
    ])
    assert bad_source.exit_code == 2
    assert "--source 只能是 staging 或 db" in bad_source.output

    # --source db + --staging-dir mutually exclusive
    both = _invoke_cli([
        "backtest", "run", "--source", "db", "--staging-dir", str(staging),
        "--definition", str(def_file),
    ])
    assert both.exit_code == 2
    assert "互斥" in both.output and "--staging-dir" in both.output

    # default staging (no --source) requires --staging-dir
    missing = _invoke_cli(["backtest", "run", "--definition", str(def_file)])
    assert missing.exit_code == 2
    assert "必须提供 --staging-dir" in missing.output

    # --source staging + --db-path mutually exclusive
    staging_db = _invoke_cli([
        "backtest", "run", "--source", "staging", "--staging-dir", str(staging),
        "--db-path", str(db), "--definition", str(def_file),
    ])
    assert staging_db.exit_code == 2
    assert "互斥" in staging_db.output and "--db-path" in staging_db.output

    # nonexistent staging directory is a clear usage error (exit 2)
    no_dir = _invoke_cli([
        "backtest", "run", "--staging-dir", str(tmp_path / "no-such-staging"),
        "--definition", str(def_file),
    ])
    assert no_dir.exit_code == 2
    assert "staging 目录不存在" in no_dir.output

    # --source db without --db-path defaults to <repo root>/data/valuedashboard.duckdb
    captured: dict[str, Any] = {}

    def fake_run_db(definition, db_path, **kwargs):
        captured.update(definition=definition, db_path=db_path, **kwargs)
        return _fake_envelope(db_path)

    monkeypatch.setattr("app.cli.backtest.run_definition_from_db", fake_run_db)
    default_run = _invoke_cli([
        "backtest", "run", "--source", "db", "--definition", str(def_file),
    ])
    assert default_run.exit_code == 0, default_run.output
    expected_default = Path(__file__).resolve().parents[2] / "data" / "valuedashboard.duckdb"
    assert captured["db_path"] == expected_default
    assert str(captured["db_path"]).replace("\\", "/").endswith("data/valuedashboard.duckdb")
    assert captured["out_path"] is None
    default_summary = json.loads(default_run.output)
    assert default_summary["data_source"]["db_path"] == str(expected_default)
    assert default_summary["data_source"]["layout"] == "backtest-duckdb"

    # explicit --db-path is forwarded as given
    captured.clear()
    explicit_db = tmp_path / "explicit.duckdb"
    explicit_run = _invoke_cli([
        "backtest", "run", "--source", "db", "--db-path", str(explicit_db),
        "--definition", str(def_file), "--quiet",
    ])
    assert explicit_run.exit_code == 0, explicit_run.output
    assert captured["db_path"] == explicit_db
    quiet = json.loads(explicit_run.output)
    assert quiet["verdict"] == "PARTIAL"


# ── error paths ────────────────────────────────────────────────────────────


def test_missing_db_schema_and_manifest_raise_backtest_errors(tmp_path: Path):
    with pytest.raises(BacktestError, match="backtest DB not found"):
        from_backtest_db(tmp_path / "absent.duckdb")

    empty = tmp_path / "empty.duckdb"
    con = duckdb.connect(str(empty))
    try:
        con.execute("CREATE TABLE main.other (x INTEGER)")
        con.execute("INSERT INTO main.other VALUES (1)")
    finally:
        con.close()
    with pytest.raises(DataContractError, match="backtest schema not found"):
        from_backtest_db(empty)

    no_manifest = tmp_path / "no_manifest.duckdb"
    con = duckdb.connect(str(no_manifest))
    try:
        con.execute("CREATE SCHEMA backtest")
        con.execute("CREATE TABLE backtest.prices (stock_code VARCHAR)")
    finally:
        con.close()
    with pytest.raises(DataContractError, match="dataset_manifest not found"):
        from_backtest_db(no_manifest)

    empty_manifest = tmp_path / "empty_manifest.duckdb"
    con = duckdb.connect(str(empty_manifest))
    try:
        con.execute("CREATE SCHEMA backtest")
        con.execute("CREATE TABLE backtest.dataset_manifest (key VARCHAR, value VARCHAR)")
    finally:
        con.close()
    with pytest.raises(DataContractError, match="dataset_manifest is empty"):
        from_backtest_db(empty_manifest)


def test_missing_table_and_required_column_errors(tmp_path: Path):
    root_missing = tmp_path / "missing_table"
    fx = _build_fixture(root_missing)
    con = duckdb.connect(str(fx["db"]))
    try:
        con.execute('DROP TABLE backtest."terminals"')
    finally:
        con.close()
    with pytest.raises(DataContractError, match=re.escape("missing tables ['terminals']")):
        from_backtest_db(fx["db"], **_select_kwargs())

    root_col = tmp_path / "missing_column"
    fx2 = _build_fixture(root_col)
    con = duckdb.connect(str(fx2["db"]))
    try:
        con.execute('ALTER TABLE backtest."prices" DROP COLUMN "close"')
    finally:
        con.close()
    with pytest.raises(DataContractError, match=re.escape("lacks required columns ['close']")):
        from_backtest_db(fx2["db"], **_select_kwargs())


def test_bad_manifest_variants_raise_contract_error(tmp_path: Path):
    fx = _build_fixture(tmp_path / "bad_manifest")
    db = fx["db"]
    base_rows = dict(fx["manifest"])
    kw = _select_kwargs()

    def expect(rows: dict[str, str], pattern: str) -> None:
        _replace_manifest(db, rows)
        with pytest.raises(DataContractError, match=re.escape(pattern)):
            from_backtest_db(db, **kw)

    # required key missing
    rows = dict(base_rows)
    rows.pop("row_counts_json")
    expect(rows, "missing required keys ['row_counts_json']")

    # malformed JSON / wrong JSON type
    rows = dict(base_rows)
    rows["row_counts_json"] = "{not json"
    expect(rows, "is not valid JSON")
    rows = dict(base_rows)
    rows["row_counts_json"] = "[]"
    expect(rows, "must be a JSON object")

    # unsupported schema version
    rows = dict(base_rows)
    rows["schema_version"] = "backtest-schema-v0"
    expect(rows, "unsupported backtest schema_version")

    # import verification did not confirm hash
    verification = json.loads(base_rows["import_verification_json"])
    verification["hash_verified"] = False
    rows = dict(base_rows)
    rows["import_verification_json"] = json.dumps(verification)
    expect(rows, "does not confirm ['hash_verified']")

    # overlay audit block missing / not verified
    sm_missing = json.loads(base_rows["source_manifest_json"])
    sm_missing.pop("actions_official_overlay")
    rows = dict(base_rows)
    rows["source_manifest_json"] = json.dumps(sm_missing)
    expect(rows, "missing staging audit block 'actions_official_overlay'")

    sm_unverified = json.loads(base_rows["source_manifest_json"])
    sm_unverified["actions_official_overlay"]["hash_verified"] = False
    rows = dict(base_rows)
    rows["source_manifest_json"] = json.dumps(sm_unverified)
    expect(rows, "actions_official_overlay.hash_verified is not true")

    sm_term = json.loads(base_rows["source_manifest_json"])
    sm_term["terminal_settlements"]["counts_verified"] = False
    rows = dict(base_rows)
    rows["source_manifest_json"] = json.dumps(sm_term)
    expect(rows, "terminal_settlements is not verified")

    sm_annual = json.loads(base_rows["source_manifest_json"])
    sm_annual["annual_metric_supplement_file"]["sha256"] = "f" * 64
    rows = dict(base_rows)
    rows["source_manifest_json"] = json.dumps(sm_annual)
    expect(rows, "annual_metric_supplement_file.sha256")

    # malformed source manifest JSON itself
    rows = dict(base_rows)
    rows["source_manifest_json"] = "[bad"
    expect(rows, "is not valid JSON")


def test_row_count_mismatch_raises_contract_error(tmp_path: Path):
    fx = _build_fixture(tmp_path / "row_mismatch")
    rows = dict(fx["manifest"])
    counts = json.loads(rows["row_counts_json"])
    counts["prices"] += 1
    rows["row_counts_json"] = json.dumps(counts)
    verification = json.loads(rows["import_verification_json"])
    verification["per_table"]["prices"]["parquet_rows"] = counts["prices"]
    verification["per_table"]["prices"]["db_rows"] = counts["prices"]
    rows["import_verification_json"] = json.dumps(verification)
    _replace_manifest(fx["db"], rows)
    with pytest.raises(DataContractError, match="manifest row_counts_json says"):
        from_backtest_db(fx["db"], **_select_kwargs())


def test_reader_opens_read_only_and_does_not_touch_db(tmp_path: Path, monkeypatch):
    fx = _build_fixture(tmp_path)
    db = fx["db"]
    before_sha = _sha256(db)
    before_mtime = db.stat().st_mtime_ns
    before_files = sorted(p.name for p in db.parent.iterdir())

    real_connect = duckdb.connect
    connect_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def spy_connect(*args, **kwargs):
        connect_calls.append((args, dict(kwargs)))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("app.core.backtest.db_source.duckdb.connect", spy_connect)
    data = from_backtest_db(db, **_select_kwargs())
    assert data.snapshot_hash()
    assert len(connect_calls) == 1
    assert connect_calls[0][1].get("read_only") is True
    assert Path(connect_calls[0][0][0]) == db.resolve()

    assert _sha256(db) == before_sha
    assert db.stat().st_mtime_ns == before_mtime
    assert sorted(p.name for p in db.parent.iterdir()) == before_files
    assert not (db.parent / (db.name + ".wal")).exists()
