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
    fetch_code_ak,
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
    assert meta["completed_total"] == 3 and meta["failed_remaining_total"] == 2
    assert meta["failed_codes_journal_total"] == 2 and len(meta["batches"]) == 2
    assert meta["selected_fields"]["balance"] == BALANCE_FIELDS and meta["selected_fields"]["cashflow"] == CASHFLOW_FIELDS
    # Retry failures: 600003 now succeeds, 600009 still fails; existing successes skipped/no dup.
    FAIL_CODES.discard("600003")
    run3 = collect_codes(codes, out, fetcher=_fake, workers=1, retry_failed=True)
    assert run3["requested"] == 2 and run3["succeeded"] == 1 and run3["failed"] == 1
    assert [r["stock_code"] for r in _lines(out / "records.jsonl")] == ["600001", "600002", "600004", "600003"]
    # Failure journal is append-only history: old 600003 failure line stays,
    # while completed wins for remaining-failure counts.
    assert [r["stock_code"] for r in _lines(out / "failures.jsonl")] == ["600003", "600009", "600009"]
    meta3 = json.loads((out / "collection_meta.json").read_text(encoding="utf-8"))
    assert meta3["completed_total"] == 4 and meta3["failed_remaining_total"] == 1
    assert meta3["failed_codes_journal_total"] == 2  # distinct code keys in append-only journal
    assert not list(out.glob("*.duckdb"))


def test_single_table_success_is_partial_not_complete_and_retry_is_prioritized(tmp_path):
    codes = ["600001", "600002", "600003"]
    out = tmp_path / "out"

    def fake_partial(code: str) -> dict:
        if code == "600002":
            return {"stock_code": code, "symbol": "SZ600002", "ok": False, "partial": True,
                    "attempts": 3, "balance_ok": True, "cashflow_ok": False,
                    "errors": [{"type": "cashflow", "error": "KeyError:'data'"}],
                    "balance": {"records": [{"REPORT_DATE": "2024-12-31", "SHORT_LOAN": 1.0}],
                                "stats": {"rows": 1, "columns_total": 10, "columns_present": ["REPORT_DATE", "SHORT_LOAN"],
                                          "selected_sha256": "e" * 64, "columns_all_sha256": "f" * 64}},
                    "cashflow": None, "fetched_at": "2026-12-18T19:00:00+08:00"}
        return _fake(code)

    run1 = collect_codes(codes, out, fetcher=fake_partial, workers=2, limit=2)
    assert run1["requested"] == 2 and run1["succeeded"] == 1 and run1["partial"] == 1 and run1["failed"] == 0
    assert [r["stock_code"] for r in _lines(out / "records.jsonl")] == ["600001"]
    parts = _lines(out / "partial.jsonl")
    assert [r["stock_code"] for r in parts] == ["600002"]
    assert parts[0]["balance"]["records"][0]["SHORT_LOAN"] == 1.0 and parts[0]["cashflow"] is None
    assert (out / "failures.jsonl").read_text(encoding="utf-8") == ""
    meta1 = json.loads((out / "collection_meta.json").read_text(encoding="utf-8"))
    assert meta1["completed_total"] == 1 and meta1["failed_remaining_total"] == 1
    assert meta1["partial_codes_journal_total"] == 1
    # retry_failed + limit=1 must retry 600002 first, NOT pick unattempted 600003.
    def fake_retry_ok(code: str) -> dict:
        return {**_fake(code), "attempts": 2, "balance_ok": True, "cashflow_ok": True}

    run2 = collect_codes(codes, out, fetcher=fake_retry_ok, workers=1, limit=1, retry_failed=True)
    assert run2["requested"] == 1 and run2["retried_failed_or_partial"] == 1
    assert run2["succeeded"] == 1 and [r["stock_code"] for r in _lines(out / "records.jsonl")] == ["600001", "600002"]
    # Partial journal stays append-only history; completed wins for remaining.
    assert [r["stock_code"] for r in _lines(out / "partial.jsonl")] == ["600002"]
    meta2 = json.loads((out / "collection_meta.json").read_text(encoding="utf-8"))
    assert meta2["completed_total"] == 2 and meta2["failed_remaining_total"] == 0


def test_serial_worker_exception_recorded_not_aborting_batch(tmp_path):
    codes = ["600001", "600002"]
    out = tmp_path / "out"

    def flaky(code: str) -> dict:
        if code == "600001":
            raise RuntimeError("network exploded")
        return _fake(code)

    run = collect_codes(codes, out, fetcher=flaky, workers=1)
    assert run["requested"] == 2 and run["succeeded"] == 1 and run["failed"] == 1
    assert [r["stock_code"] for r in _lines(out / "records.jsonl")] == ["600002"]
    fails = _lines(out / "failures.jsonl")
    assert fails[0]["stock_code"] == "600001" and fails[0]["errors"][0]["type"] == "worker"


def _fake_ak_df(fields):
    return pd.DataFrame([
        {"SECURITY_CODE": "000004", "REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-30",
         "UPDATE_DATE": "2026-04-30", "SHORT_LOAN": 12.5, "CONSTRUCT_LONG_ASSET": 3.25},
    ])


def test_fetch_falls_back_to_delisted_endpoint_when_listed_endpoint_fails():
    class FakeAk:
        def stock_balance_sheet_by_report_em(self, symbol):
            raise KeyError("data")

        def stock_cash_flow_sheet_by_report_em(self, symbol):
            raise KeyError("data")

        def stock_balance_sheet_by_report_delisted_em(self, symbol):
            assert symbol == "SZ000004"
            return pd.DataFrame([{"SECURITY_CODE": "000004", "REPORT_DATE": "2024-12-31",
                                  "NOTICE_DATE": "2025-04-30", "UPDATE_DATE": "2026-04-30",
                                  "SHORT_LONG": 1.0, "SHORT_LOAN": 12.5}])

        def stock_cash_flow_sheet_by_report_delisted_em(self, symbol):
            assert symbol == "SZ000004"
            return pd.DataFrame([{"SECURITY_CODE": "000004", "REPORT_DATE": "2024-12-31",
                                  "NOTICE_DATE": "2025-04-30", "UPDATE_DATE": "2026-04-30",
                                  "CONSTRUCT_LONG_ASSET": 3.25}])

    out = fetch_code_ak("000004", attempts=2, retry_sleep=0.0, ak_module=FakeAk())
    assert out["ok"] is True and out["delisted_endpoint_used"] is True
    assert out["balance_endpoint"] == "delisted_em" and out["cashflow_endpoint"] == "delisted_em"
    assert out["balance"]["records"][0]["SHORT_LOAN"] == 12.5
    assert out["cashflow"]["records"][0]["CONSTRUCT_LONG_ASSET"] == 3.25
    assert out["attempts"] == 6  # (2 listed attempts + 1 delisted) x 2 statements
    assert {e["endpoint"] for e in out["errors"]} == {"listed_em"}
    assert len(out["errors"]) == 2


def test_fetch_records_both_endpoint_failures():
    class BadAk:
        def __getattr__(self, name):
            def _raise(symbol):
                raise KeyError("data")
            return _raise

    out = fetch_code_ak("000004", attempts=2, retry_sleep=0.0, ak_module=BadAk())
    assert out["ok"] is False and out["balance"] is None and out["cashflow"] is None
    assert out["attempts"] == 8  # 2 endpoints x 2 attempts x 2 statements
    assert len(out["errors"]) == 4 and {e["endpoint"] for e in out["errors"]} == {"listed_em", "delisted_em"}
