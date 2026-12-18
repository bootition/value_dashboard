"""EM report-period debt/capex collector: pure helpers, resume, failure handling.

All fetches are mocked here (no network, no DB). The real run is a public-data
pull under .planning/; these tests guard determinism, append-only JSONL,
failure recording and resume/retry semantics.
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from scripts.collect_em_debt_capex import (
    BALANCE_FIELDS,
    CASHFLOW_FIELDS,
    code_to_symbol,
    collect_codes,
    select_records,
)


def test_code_to_symbol_maps_sse_szse_a_and_rejects_bse_b_share():
    assert code_to_symbol("600519") == "SH600519"
    assert code_to_symbol("688208") == "SH688208"
    assert code_to_symbol("689009") == "SH689009"
    assert code_to_symbol("000002") == "SZ000002"
    assert code_to_symbol("301160") == "SZ301160"
    for bad in ("920001", "830001", "200002", "900901", "ABC", "12345"):
        with pytest.raises(ValueError):
            code_to_symbol(bad)


def test_select_records_cleans_nan_dates_and_hashes_deterministically():
    df = pd.DataFrame([
        {"SECURITY_CODE": "600519", "REPORT_DATE": pd.Timestamp("2024-12-31"), "REPORT_TYPE": "年报",
         "NOTICE_DATE": pd.Timestamp("2024-04-03"), "UPDATE_DATE": pd.Timestamp("2025-04-17"),
         "SHORT_LOAN": float("nan"), "LONG_LOAN": None, "BOND_PAYABLE": 0.0,
         "NONCURRENT_LIAB_1YEAR": 111951112.2, "LEASE_LIAB": 313906415.76, "EXTRA_COL": 1},
    ])
    rec1, present, st1 = select_records(df, BALANCE_FIELDS)
    rec2, _, st2 = select_records(df, BALANCE_FIELDS)
    assert rec1 == rec2 and st1["selected_sha256"] == st2["selected_sha256"]
    assert "EXTRA_COL" not in rec1[0]
    assert rec1[0]["SECURITY_CODE"] == "600519"
    assert rec1[0]["REPORT_DATE"] == "2024-12-31"
    assert rec1[0]["NOTICE_DATE"] == "2024-04-03"
    assert rec1[0]["SHORT_LOAN"] is None and rec1[0]["LONG_LOAN"] is None
    assert rec1[0]["BOND_PAYABLE"] == 0.0 and rec1[0]["NONCURRENT_LIAB_1YEAR"] == 111951112.2
    assert st1["rows"] == 1 and st1["columns_total"] == 11
    assert len(st1["selected_sha256"]) == 64 and len(st1["columns_all_sha256"]) == 64


FAIL_CODES = {"600003", "600009"}


def _fake(code: str) -> dict:
    """Deterministic fake fetcher; codes in FAIL_CODES fail."""
    if code in FAIL_CODES:
        return {"stock_code": code, "symbol": code_to_symbol(code), "ok": False, "attempts": 3,
                "errors": [{"type": "balance", "error": "KeyError:'data'"},
                           {"type": "cashflow", "error": "KeyError:'data'"}],
                "fetched_at": "2026-12-18T19:00:00+08:00"}
    return {
        "stock_code": code, "symbol": code_to_symbol(code), "ok": True, "attempts": 2, "errors": [],
        "balance": {"records": [{"REPORT_DATE": "2024-12-31", "SHORT_LOAN": 1.0}],
                    "stats": {"rows": 1, "columns_total": 10, "columns_present": ["REPORT_DATE", "SHORT_LOAN"],
                              "selected_sha256": "a" * 64, "columns_all_sha256": "b" * 64}},
        "cashflow": {"records": [{"REPORT_DATE": "2024-12-31", "CONSTRUCT_LONG_ASSET": 2.0}],
                     "stats": {"rows": 1, "columns_total": 8, "columns_present": ["REPORT_DATE", "CONSTRUCT_LONG_ASSET"],
                               "selected_sha256": "c" * 64, "columns_all_sha256": "d" * 64}},
        "fetched_at": "2026-12-18T19:00:00+08:00",
    }


def _lines(p):
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_collect_resume_limit_failure_and_retry(tmp_path):
    codes = ["600001", "600002", "600003", "600004", "600009"]
    out = tmp_path / "out"
  # Pre-seed one already completed code (resume must skip it).
    out.mkdir()
    (out / "records.jsonl").write_text(json.dumps({"stock_code": "600001", "ok": True}) + "\n", encoding="utf-8")
    # First run: limit 2 NEW codes -> 600002 success, 600003 failure; 600001 skipped.
    run1 = collect_codes(codes, out, fetcher=_fake, workers=2, limit=2)
    assert run1["skipped_completed"] == 1
    assert run1["requested"] == 2
    assert run1["succeeded"] == 1 and run1["failed"] == 1
    assert [r["stock_code"] for r in _lines(out / "records.jsonl")] == ["600001", "600002"]
    fails = _lines(out / "failures.jsonl")
    assert [r["stock_code"] for r in fails] == ["600003"]
    assert len(fails[0]["errors"]) == 2 and fails[0]["attempts"] == 3
    # Finish without limit: 600003 already failed -> skipped; 600004 success; 600009 fails.
    run2 = collect_codes(codes, out, fetcher=_fake, workers=2)
    assert run2["requested"] == 2 and run2["succeeded"] == 1 and run2["failed"] == 1
    assert [r["stock_code"] for r in _lines(out / "records.jsonl")] == ["600001", "600002", "600004"]
    assert {r["stock_code"] for r in _lines(out / "failures.jsonl")} == {"600003", "600009"}
    meta = json.loads((out / "collection_meta.json").read_text(encoding="utf-8"))
    assert meta["completed_total"] == 3 and meta["failed_total"] == 2 and len(meta["batches"]) == 2
    assert meta["selected_fields"]["balance"] == BALANCE_FIELDS and meta["selected_fields"]["cashflow"] == CASHFLOW_FIELDS
    # Retry failures: 600003 now succeeds, 600009 still fails; existing successes skipped/no dup.
    FAIL_CODES.discard("600003")
    run3 = collect_codes(codes, out, fetcher=_fake, workers=1, retry_failed=True)
    assert run3["requested"] == 2 and run3["succeeded"] == 1 and run3["failed"] == 1
    assert [r["stock_code"] for r in _lines(out / "records.jsonl")] == ["600001", "600002", "600004", "600003"]
    assert [r["stock_code"] for r in _lines(out / "failures.jsonl")] == ["600009"]
    assert not list(out.glob("*.duckdb"))
