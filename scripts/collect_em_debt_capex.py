"""Resumable public-data collector: Eastmoney report-period debt/capex line items.

Source (free public, via AkShare):
- ``stock_balance_sheet_by_report_em``  -> SHORT_LOAN, LONG_LOAN, BOND_PAYABLE,
  NONCURRENT_LIAB_1YEAR, LEASE_LIAB (+ totals, NOTICE_DATE, UPDATE_DATE)
- ``stock_cash_flow_sheet_by_report_em`` -> CONSTRUCT_LONG_ASSET etc.

Output (never touches DB/formal data): append-only JSONL under the given
directory:
- ``records.jsonl``: one line per successfully fetched stock with all selected
  report-period rows + sha256 of the selected payload + column/row counts
- ``failures.jsonl``: one line per stock where both statements failed (error record)
- ``partial.jsonl``: one line per stock where one statement succeeded and the
  other failed (successful payload retained, NOT counted complete; retry_failed
  re-attempts it first)
- ``collection_meta.json``: run/batch metadata, selected fields, counts
Resuming reads existing records/failures and skips them, continuing with the
next not-yet-seen codes (``--limit`` caps new stocks per run). Failure/partial
journals are append-only history (no pre-retry rewrite); a code in records is
completed even if an older failure/partial line remains.

IMPORTANT: rows are latest-updated one-per-period values (NOTICE_DATE original
notice, UPDATE_DATE later update/restatement). This collector is for candidate
source coverage / reconciliation / original-version follow-up; it does NOT
certify PIT or update any trusted ledger.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import math
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_OUT = ROOT / ".planning" / "2026-12-17-backtest-completion" / "em-debt-capex-full"
DEFAULT_CODES = ROOT / ".planning" / "2026-12-17-backtest-completion" / "status-only" / "known_codes_full.json"
BALANCE_FIELDS = [
    "SECURITY_CODE", "SECURITY_NAME_ABBR", "REPORT_DATE", "REPORT_TYPE", "REPORT_DATE_NAME",
    "NOTICE_DATE", "UPDATE_DATE", "CURRENCY",
    "SHORT_LOAN", "LONG_LOAN", "BOND_PAYABLE", "NONCURRENT_LIAB_1YEAR", "LEASE_LIAB",
    "TOTAL_CURRENT_LIAB", "TOTAL_NONCURRENT_LIAB", "TOTAL_LIABILITIES", "TOTAL_EQUITY",
]
CASHFLOW_FIELDS = [
    "SECURITY_CODE", "SECURITY_NAME_ABBR", "REPORT_DATE", "REPORT_TYPE", "REPORT_DATE_NAME",
    "NOTICE_DATE", "UPDATE_DATE", "CURRENCY",
    "CONSTRUCT_LONG_ASSET", "DISPOSAL_LONG_ASSET", "NETCASH_OPERATE",
]
SOURCE_FUNCTIONS = {
    "balance": "akshare.stock_balance_sheet_by_report_em",
    "cashflow": "akshare.stock_cash_flow_sheet_by_report_em",
    "balance_fallback": "akshare.stock_balance_sheet_by_report_delisted_em",
    "cashflow_fallback": "akshare.stock_cash_flow_sheet_by_report_delisted_em",
}
#: Per-statement source chain: primary listed-company endpoint, then the
#: delisted-company endpoint as fallback (same Eastmoney F10 report-period
#: shape/semantics; recent-listed API returns KeyError:'data' for delisted codes).
SOURCE_CHAINS: dict[str, tuple[tuple[str, str], ...]] = {
    "balance": (
        ("stock_balance_sheet_by_report_em", "listed_em"),
        ("stock_balance_sheet_by_report_delisted_em", "delisted_em"),
    ),
    "cashflow": (
        ("stock_cash_flow_sheet_by_report_em", "listed_em"),
        ("stock_cash_flow_sheet_by_report_delisted_em", "delisted_em"),
    ),
}


def code_to_symbol(code: str) -> str:
    """SSE/SZSE A-share prefix mapping used by the EM endpoint.

    6xxxxx (including 689 CDR on SSE STAR) -> SH; others (000/001/002/003/300/
    301/302) -> SZ. BSE (8/920) and B-shares (200/900) are explicitly rejected
    (not in the 5,481 SSE/SZSE A universe targeted here).
    """
    c = str(code).strip()
    if not c.isdigit() or len(c) != 6:
        raise ValueError(f"invalid A-share code {code!r}")
    if c.startswith(("920", "8")) or c.startswith(("200", "900")):
        raise ValueError(f"not an SSE/SZSE A-share code (BSE/B-share excluded): {code!r}")
    return ("SH" if c.startswith("6") else "SZ") + c


def clean_value(value: Any) -> Any:
    """pandas NaN/NaT -> None; dates -> ISO date strings; numpy scalars -> py."""
    if value is None:
        return None
    try:
        if isinstance(value, float) and math.isnan(value):
            return None
        if value != value:  # NaN-like
            return None
    except Exception:  # noqa: BLE001
        pass
    try:
        import pandas as pd

        if pd.isna(value):
            return None
    except Exception:  # noqa: BLE001
        pass
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:  # noqa: BLE001
            pass
    return value


def select_records(df: Any, fields: list[str]) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Select wanted columns/rows from a DataFrame-like object deterministically.

    Returns (records, columns_present, stats) where stats includes row count and
    sha256 over canonical selected records; extra columns in the source are
    counted but not stored (all-columns list lives in collection metadata).
    """
    cols = list(df.columns) if hasattr(df, "columns") else []
    present = [c for c in fields if c in cols]
    records: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        rec = {k: clean_value(row.get(k)) for k in present}
        records.append(rec)
    payload = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    stats = {
        "rows": len(records),
        "columns_total": len(cols),
        "columns_present": present,
        "columns_all_sha256": hashlib.sha256(
            json.dumps(cols, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "selected_sha256": hashlib.sha256(payload).hexdigest(),
    }
    return records, present, stats


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def fetch_code_ak(
    code: str, *, attempts: int = 3, retry_sleep: float = 1.0, ak_module: Any | None = None
) -> dict[str, Any]:
    """Fetch both statements with retries, falling back to delisted endpoints.

    Never raises; per-statement errors and the endpoint actually used are
    recorded. Values remain latest-updated report-period rows (NOTICE_DATE /
    UPDATE_DATE), so this is candidate data only, not PIT-certified.
    """
    if ak_module is None:
        import akshare as ak_module  # imported lazily; tests may inject a fake module
    ak = ak_module
    fields_by_type = {"balance": BALANCE_FIELDS, "cashflow": CASHFLOW_FIELDS}
    symbol = code_to_symbol(code)
    out: dict[str, Any] = {
        "stock_code": code, "symbol": symbol, "ok": False, "attempts": 0,
        "balance_ok": False, "cashflow_ok": False,
        "balance_endpoint": None, "cashflow_endpoint": None,
        "delisted_endpoint_used": False,
        "errors": [], "balance": None, "cashflow": None, "fetched_at": _now_iso(),
    }
    all_ok = True
    for typ, chain in SOURCE_CHAINS.items():
        fields = fields_by_type[typ]
        df = None
        used_endpoint = None
        for fname, endpoint in chain:
            last_err = None
            for attempt in range(1, attempts + 1):
                out["attempts"] += 1
                try:
                    df = getattr(ak, fname)(symbol=symbol)
                    if df is None or not hasattr(df, "columns"):
                        raise ValueError("empty/non-DataFrame response")
                    last_err = None
                    used_endpoint = endpoint
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{type(exc).__name__}:{str(exc)[:160]}"
                    if attempt < attempts:
                        time.sleep(retry_sleep)
            if last_err is None and df is not None:
                break
            out["errors"].append({"type": typ, "endpoint": endpoint, "error": last_err or "no_response"})
        if used_endpoint is None or df is None:
            out[f"{typ}_error"] = last_err
            all_ok = False
            continue
        records, present, stats = select_records(df, fields)
        out[typ] = {"records": records, "stats": stats}
        out[f"{typ}_ok"] = True
        out[f"{typ}_endpoint"] = used_endpoint
        if used_endpoint == "delisted_em":
            out["delisted_endpoint_used"] = True
    out["ok"] = all_ok
    return out


def _read_jsonl_keys(path: Path, key: str) -> set[str]:
    seen: set[str] = set()
    if not path.is_file():
        return seen
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        value = rec.get(key)
        if value is not None:
            seen.add(str(value))
    return seen


def collect_codes(
    codes: list[str],
    out_dir: str | Path,
    *,
    fetcher: Callable[[str], dict[str, Any]] | None = None,
    workers: int = 4,
    limit: int | None = None,
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Resumable collection. Appends records/failures JSONL; returns run metadata.

    ``limit`` caps the number of NEW codes attempted in this invocation after
    skipping already-completed/already-failed codes. Deterministic code order
    is preserved for the todo slice; completion order may vary with workers.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    records_path = out / "records.jsonl"
    failures_path = out / "failures.jsonl"
    partial_path = out / "partial.jsonl"
    done = _read_jsonl_keys(records_path, "stock_code")
    failed = _read_jsonl_keys(failures_path, "stock_code")
    partial = _read_jsonl_keys(partial_path, "stock_code")
    retry_set = (failed | partial) - done if retry_failed else set()
    new_codes = [
        c for c in codes
        if c not in done and c not in retry_set
        and (retry_failed or (c not in failed and c not in partial))
    ]
    if retry_failed:
        # Failed/partial retries are attempted first so --limit covers them before new codes.
        retry_order = [c for c in codes if c in retry_set]
        todo = retry_order + new_codes
    else:
        todo = new_codes
    if limit is not None:
        todo = todo[:max(0, int(limit))]
    started = _now_iso()
    f = fetcher or fetch_code_ak
    run = {"started_at": started, "requested": len(todo), "workers": workers,
           "skipped_completed": len(done),
           "skipped_failed": 0 if retry_failed else len(failed | partial),
           "retried_failed_or_partial": len(retry_set),
           "succeeded": 0, "failed": 0, "partial": 0, "attempts_sum": 0}
    if todo:
        with open(records_path, "a", encoding="utf-8") as rf, open(failures_path, "a", encoding="utf-8") as ff, \
                open(partial_path, "a", encoding="utf-8") as pf:
            if workers <= 1:
                for code in todo:
                    try:
                        result = f(code)
                    except Exception as exc:  # noqa: BLE001 - serial worker crash becomes recorded failure
                        result = {"stock_code": code, "symbol": code_to_symbol(code), "ok": False,
                                  "attempts": 0, "errors": [{"type": "worker", "error": f"{type(exc).__name__}:{str(exc)[:160]}"}],
                                  "fetched_at": _now_iso()}
                    _write_result(code, result, rf, ff, pf, run)
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
                    future_map = {pool.submit(f, code): code for code in todo}
                    for fut in concurrent.futures.as_completed(future_map):
                        code = future_map[fut]
                        try:
                            result = fut.result()
                        except Exception as exc:  # noqa: BLE001 - worker crash becomes recorded failure
                            result = {"stock_code": code, "symbol": code_to_symbol(code), "ok": False,
                                      "attempts": 0, "errors": [{"type": "worker", "error": f"{type(exc).__name__}:{str(exc)[:160]}"}],
                                      "fetched_at": _now_iso()}
                        _write_result(code, result, rf, ff, pf, run)
    run["finished_at"] = _now_iso()
    meta_path = out / "collection_meta.json"
    prior: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            prior = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            prior = {}
    batches = list(prior.get("batches") or [])
    batches.append(run)
    meta = {
        "purpose": "EM report-period debt/capex candidate line-item collection (NOT PIT-certified; latest-updated rows; no DB writes)",
        "source_functions": SOURCE_FUNCTIONS,
        "selected_fields": {"balance": BALANCE_FIELDS, "cashflow": CASHFLOW_FIELDS},
        "codes_total": len(codes),
        "batches": batches,
        "updated_at": run["finished_at"],
    }
    done_after = _read_jsonl_keys(records_path, "stock_code")
    failed_after = _read_jsonl_keys(failures_path, "stock_code")
    partial_after = _read_jsonl_keys(partial_path, "stock_code")
    # Failure/partial journals are append-only history; a code that later
    # succeeded via retry_failed is counted completed, not failed-remaining.
    meta["completed_total"] = len(done_after)
    meta["failed_remaining_total"] = len((failed_after | partial_after) - done_after)
    meta["failed_codes_journal_total"] = len(failed_after)
    meta["partial_codes_journal_total"] = len(partial_after)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run["completed_total_after"] = meta["completed_total"]
    run["failed_total_after"] = meta["failed_remaining_total"]
    run["partial_total_after"] = len((partial_after - failed_after) - done_after)
    return run


def _write_result(
    code: str, result: dict[str, Any], rf: Any, ff: Any, pf: Any, run: dict[str, Any]
) -> None:
    if result.get("ok"):
        result = {**result, "stock_code": code}
        rf.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
        rf.flush()
        run["succeeded"] += 1
    elif result.get("balance") is not None or result.get("cashflow") is not None:
        # Single-statement success: keep the successful payload for later merge,
        # but do NOT count the code complete and do NOT write it as pure failure.
        partial = {**result, "stock_code": code, "partial": True}
        pf.write(json.dumps(partial, ensure_ascii=False, separators=(",", ":")) + "\n")
        pf.flush()
        run["partial"] += 1
    else:
        failed = {**result, "stock_code": code}
        ff.write(json.dumps(failed, ensure_ascii=False, separators=(",", ":")) + "\n")
        ff.flush()
        run["failed"] += 1
    run["attempts_sum"] += int(result.get("attempts") or 0)


def main() -> int:
    ap = argparse.ArgumentParser(description="Resumable public EM report-period debt/capex collector (no DB writes)")
    ap.add_argument("--codes-file", default=str(DEFAULT_CODES))
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    ap.add_argument("--limit", type=int, default=0, help="max NEW codes this run (0 = all remaining)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--retry-failed", action="store_true")
    args = ap.parse_args()
    codes = json.loads(Path(args.codes_file).read_text(encoding="utf-8"))
    if not isinstance(codes, list) or not all(isinstance(x, str) for x in codes):
        raise SystemExit("codes file must be a JSON list of stock codes")
    fetcher = lambda code: fetch_code_ak(code, attempts=args.attempts)  # noqa: E731
    run = collect_codes(
        codes, args.out_dir, fetcher=fetcher, workers=args.workers,
        limit=(args.limit if args.limit > 0 else None), retry_failed=args.retry_failed,
    )
    print(json.dumps(run, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
