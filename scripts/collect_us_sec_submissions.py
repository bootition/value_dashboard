#!/usr/bin/env python3
"""Collect SEC EDGAR submissions metadata for the US financial universe.

Purpose
-------
AlphaPilot's free ``financials/us`` parquet has ``cik, item, start, end, value,
unit, form, accn, available``.  We need an independent, primary-source proof
that ``available`` is the real public availability time (SEC acceptance
datetime), not a guessed period end or a data-vendor capture timestamp.

This collector fetches the *free* SEC EDGAR submissions JSON for every CIK that
appears in AlphaPilot's ``financials/us`` (2009-2026), plus the archived
submission pages that cover 2008+, and flattens them into
``<out>/sec_filings.parquet``.  Raw JSON is kept under ``<out>/sec_raw`` so the
match can be re-audited offline.

Notes
-----
* ``curl.exe`` is used instead of Python ``requests``: on this Windows host the
  Python TLS stack gets SSLEOF from data.sec.gov while curl succeeds (same
  public IP, declared User-Agent, no proxy).
* SEC fair-access policy: <= 10 requests/second.  Default is 4 workers with a
  small per-request pause (~4-6 req/s).
* Every fetch is checkpointed in ``sec_progress.json``; re-running resumes.

Usage
-----
    python scripts/collect_us_sec_submissions.py \
        --opendata-dir .planning/2026-12-17-global-market/us-opendata/files \
        --out-dir .planning/2026-12-17-global-market/us-normalized
    # only 20 CIKs, for a quick smoke test:
    python scripts/collect_us_sec_submissions.py --limit 20
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

USER_AGENT = "ValueDashboard Research us-market-normalize admin@value-dashboard.local"
SEC_SUBMISSIONS = "https://data.sec.gov/submissions/{name}"
MIN_ARCHIVE_FILING_TO = "2008-01-01"


def _curl_get(url: str, timeout: int = 45) -> tuple[int, bytes]:
    """GET through curl.exe.  Returns (http_status, body)."""
    cmd = [
        "curl.exe",
        "-sS",
        "--compressed",
        "-A",
        USER_AGENT,
        "-H",
        "Accept: application/json,text/plain,*/*",
        "--max-time",
        str(timeout),
        "-w",
        "\n__HTTP_STATUS__%{http_code}",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    if proc.returncode != 0:
        raise RuntimeError(f"curl exit {proc.returncode}: {proc.stderr.decode('utf-8', 'replace')[:200]}")
    raw = proc.stdout
    marker = b"\n__HTTP_STATUS__"
    idx = raw.rfind(marker)
    if idx < 0:
        raise RuntimeError("curl output missing HTTP status marker")
    status = int(raw[idx + len(marker) :].strip() or b"0")
    body = raw[:idx]
    return status, body


def _fetch_json(url: str, retries: int = 4) -> tuple[int, bytes | None, str]:
    """Fetch a JSON document with polite retry/backoff."""
    last = ""
    for attempt in range(retries):
        try:
            status, body = _curl_get(url)
            if status == 200:
                json.loads(body)  # validate JSON before accepting
                return status, body, ""
            if status in (403, 429, 500, 502, 503, 504):
                last = f"HTTP {status}"
                time.sleep(min(8.0, 0.8 * (2**attempt)))
                continue
            return status, None, f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001 - collector must record every failure
            last = f"{type(exc).__name__}: {exc}"
            time.sleep(min(8.0, 0.8 * (2**attempt)))
    return 0, None, last or "unknown"


def _atomic_write(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _load_progress(path: pathlib.Path) -> dict[str, Any]:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "done": [],
        "failed": {},
        "archive_done": [],
        "archive_failed": {},
        "not_found": [],
        "started_at": dt.datetime.now(dt.UTC).isoformat(),
    }


def _save_progress(path: pathlib.Path, progress: dict[str, Any]) -> None:
    progress["updated_at"] = dt.datetime.now(dt.UTC).isoformat()
    _atomic_write(path, json.dumps(progress, ensure_ascii=False, indent=1).encode("utf-8"))


def collect_ciks_from_financials(opendata_dir: pathlib.Path) -> list[str]:
    """Distinct CIKs across all AlphaPilot financials/us yearly files."""
    import duckdb

    files = sorted((opendata_dir / "financials" / "us").glob("*.parquet"))
    if not files:
        raise SystemExit(f"no financials/us parquet under {opendata_dir}")
    con = duckdb.connect()
    paths = ", ".join("'" + p.as_posix().replace("'", "''") + "'" for p in files)
    rows = con.execute(f"select distinct cik from read_parquet([{paths}]) order by cik").fetchall()
    con.close()
    return [str(r[0]).strip().zfill(10) for r in rows if r[0]]


def _fetch_one_cik(
    cik: str,
    raw_dir: pathlib.Path,
    archive_dir: pathlib.Path,
    existing_archives: set[str],
) -> dict[str, Any]:
    """Fetch one CIK's submissions + archive pages that overlap 2008-2026."""
    base_path = raw_dir / f"CIK{cik}.json"
    base_url = SEC_SUBMISSIONS.format(name=f"CIK{cik}.json")
    base_status = 200
    if base_path.exists():
        try:
            data = json.loads(base_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - corrupt cache is re-fetched
            base_path.unlink(missing_ok=True)
            data = None
    else:
        data = None
    if data is None:
        base_status, body, err = _fetch_json(base_url)
        if base_status == 404:
            return {"cik": cik, "status": "not_found", "detail": "HTTP 404", "archives": []}
        if body is None:
            return {"cik": cik, "status": "failed", "detail": err or f"HTTP {base_status}", "archives": []}
        _atomic_write(base_path, body)
        data = json.loads(body)

    filings = data.get("filings", {}) if isinstance(data, dict) else {}
    wanted: list[dict[str, str]] = []
    for f in filings.get("files", []) or []:
        frm = str(f.get("filingFrom") or "")
        to = str(f.get("filingTo") or "")
        name = str(f.get("name") or "")
        if name and to >= MIN_ARCHIVE_FILING_TO and frm <= "2026-12-31":
            wanted.append({"name": name, "filingFrom": frm, "filingTo": to})

    archive_results: list[dict[str, str]] = []
    for f in wanted:
        name = f["name"]
        dest = archive_dir / name
        if name in existing_archives and dest.exists():
            archive_results.append({"name": name, "status": "cached"})
            continue
        status, body, err = _fetch_json(SEC_SUBMISSIONS.format(name=name))
        if body is None:
            archive_results.append({"name": name, "status": "failed", "detail": err or f"HTTP {status}"})
            continue
        _atomic_write(dest, body)
        archive_results.append({"name": name, "status": "ok"})

    return {"cik": cik, "status": "ok", "archives": archive_results}


def flatten_filings(raw_dir: pathlib.Path, archive_dir: pathlib.Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Flatten recent + archived submission arrays into per-filing records."""
    records: list[dict[str, Any]] = []
    cik_files_ok = 0
    archive_files_ok = 0
    missing_acc_accept = 0
    for p in sorted(raw_dir.glob("CIK*.json")):
        cik = p.stem.replace("CIK", "")
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        cik_files_ok += 1
        recent = data.get("filings", {}).get("recent", {}) or {}
        sources = [("recent", recent)]
        for name in (data.get("filings", {}).get("files", []) or []):
            nm = str(name.get("name") or "")
            ap = archive_dir / nm
            if ap.exists():
                try:
                    arr = json.loads(ap.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(arr, dict):
                    archive_files_ok += 1
                    sources.append((f"archive:{nm}", arr))
        for source, arr in sources:
            if not isinstance(arr, dict):
                continue
            n = len(arr.get("accessionNumber", []) or [])
            for i in range(n):
                accn = arr["accessionNumber"][i]
                if not accn:
                    continue
                acceptance = _get(arr, "acceptanceDateTime", i)
                if not acceptance:
                    missing_acc_accept += 1
                records.append(
                    {
                        "cik": cik,
                        "accn": str(accn).strip(),
                        "form": _get(arr, "form", i),
                        "filing_date": _get(arr, "filingDate", i),
                        "acceptance_at": _parse_acceptance(acceptance),
                        "acceptance_raw": acceptance,
                        "report_date": _get(arr, "reportDate", i),
                        "primary_document": _get(arr, "primaryDocument", i),
                        "items": _get(arr, "items", i),
                        "is_xbrl": arr.get("isXBRL", [None] * n)[i],
                        "is_inline_xbrl": arr.get("isInlineXBRL", [None] * n)[i],
                        "source": source,
                    }
                )
    meta = {
        "cik_files": cik_files_ok,
        "archive_files": archive_files_ok,
        "filings_raw": len(records),
        "missing_acceptance_datetime": missing_acc_accept,
    }
    return records, meta


def _get(arr: dict[str, Any], key: str, i: int) -> Any:
    col = arr.get(key)
    if isinstance(col, list) and i < len(col):
        return col[i]
    return None


def _parse_acceptance(value: Any) -> str | None:
    """SEC acceptanceDateTime is ISO-8601 UTC with milliseconds, e.g. 2026-01-30T11:01:32.000Z."""
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def write_filings_parquet(records: list[dict[str, Any]], out_path: pathlib.Path) -> int:
    """Write flattened SEC filings as parquet (deduplicated by accn+cik)."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    # Keep the richest record for duplicate accession numbers: recent first,
    # then archive (archive rows occasionally lack acceptanceDateTime).
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for r in records:
        key = (r["cik"], r["accn"])
        prev = seen.get(key)
        if prev is None:
            seen[key] = r
            continue
        if prev.get("acceptance_at") is None and r.get("acceptance_at") is not None:
            seen[key] = r
    rows = list(seen.values())
    rows.sort(key=lambda r: (r["cik"], r["accn"]))
    schema = pa.schema(
        [
            ("cik", pa.string()),
            ("accn", pa.string()),
            ("form", pa.string()),
            ("filing_date", pa.string()),
            ("acceptance_at", pa.timestamp("s")),
            ("acceptance_raw", pa.string()),
            ("report_date", pa.string()),
            ("primary_document", pa.string()),
            ("items", pa.string()),
            ("is_xbrl", pa.int8()),
            ("is_inline_xbrl", pa.int8()),
            ("source", pa.string()),
        ]
    )
    cols: dict[str, list[Any]] = {name: [] for name in schema.names}
    for r in rows:
        for name in schema.names:
            v = r.get(name)
            if name in ("acceptance_at",):
                v = dt.datetime.strptime(v, "%Y-%m-%d %H:%M:%S") if v else None
            elif name in ("is_xbrl", "is_inline_xbrl"):
                v = int(v) if v in (0, 1, True, False) else None
            cols[name].append(v)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(cols, schema=schema), out_path, compression="zstd")
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--opendata-dir", default=".planning/2026-12-17-global-market/us-opendata/files")
    parser.add_argument("--out-dir", default=".planning/2026-12-17-global-market/us-normalized")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="only first N CIKs (smoke test)")
    parser.add_argument("--sleep", type=float, default=0.18, help="pause per request inside worker")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--no-archives", action="store_true", help="skip archive submission pages")
    args = parser.parse_args(argv)

    root = pathlib.Path.cwd()
    opendata_dir = (root / args.opendata_dir).resolve() if not pathlib.Path(args.opendata_dir).is_absolute() else pathlib.Path(args.opendata_dir)
    out_dir = (root / args.out_dir).resolve() if not pathlib.Path(args.out_dir).is_absolute() else pathlib.Path(args.out_dir)
    raw_dir = out_dir / "sec_raw"
    archive_dir = out_dir / "sec_raw" / "archives"
    raw_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    progress_path = out_dir / "sec_progress.json"
    progress = _load_progress(progress_path)
    done = set(progress.get("done", []))
    failed = dict(progress.get("failed", {}))
    not_found = set(progress.get("not_found", []))
    existing_archives = set(progress.get("archive_done", []))

    ciks = collect_ciks_from_financials(opendata_dir)
    if args.limit:
        ciks = ciks[: args.limit]
    todo = [c for c in ciks if c not in done and c not in not_found]
    if not args.retry_failed:
        todo = [c for c in todo if c not in failed]
    print(f"[us-sec] CIKs in financials/us: {len(ciks)}; already done: {len(done & set(ciks))}; todo: {len(todo)}", flush=True)

    started = time.time()
    last_flush = 0.0
    processed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        pending = {}
        it = iter(todo)

        def submit_next() -> bool:
            try:
                cik = next(it)
            except StopIteration:
                return False
            fut = pool.submit(_fetch_one_cik, cik, raw_dir, archive_dir, existing_archives)
            pending[fut] = cik
            return True

        while len(pending) < max(1, args.workers) * 2 and submit_next():
            pass
        while pending:
            finished, _ = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in finished:
                cik = pending.pop(fut)
                processed += 1
                try:
                    res = fut.result()
                except Exception as exc:  # noqa: BLE001
                    res = {"cik": cik, "status": "failed", "detail": f"{type(exc).__name__}: {exc}", "archives": []}
                if res["status"] == "ok":
                    done.add(cik)
                    failed.pop(cik, None)
                    for a in res.get("archives", []):
                        if a["status"] == "ok":
                            existing_archives.add(a["name"])
                            progress.setdefault("archive_done", []).append(a["name"])
                        elif a["status"] == "failed":
                            progress.setdefault("archive_failed", {})[a["name"]] = a.get("detail", "")
                elif res["status"] == "not_found":
                    not_found.add(cik)
                else:
                    failed[cik] = res.get("detail", "unknown")
                progress["done"] = sorted(done)
                progress["failed"] = failed
                progress["not_found"] = sorted(not_found)
                now = time.time()
                if processed % 50 == 0 or (now - last_flush) > 15 or not pending:
                    _save_progress(progress_path, progress)
                    last_flush = now
                    rate = processed / max(0.001, now - started)
                    print(
                        f"[us-sec] {processed}/{len(todo)} done={len(done)} failed={len(failed)} "
                        f"not_found={len(not_found)} archives={len(existing_archives)} ({rate:.1f} CIKs/s)",
                        flush=True,
                    )
                time.sleep(args.sleep)
                submit_next()
        _save_progress(progress_path, progress)

    print("[us-sec] flattening cached submissions ...", flush=True)
    records, meta = flatten_filings(raw_dir, archive_dir)
    n_rows = write_filings_parquet(records, out_dir / "sec_filings.parquet")
    summary = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "source": "SEC EDGAR submissions JSON (data.sec.gov/submissions); free, declared UA",
        "ciks_requested": len(ciks),
        "ciks_ok": len(done),
        "ciks_failed": len(failed),
        "ciks_not_found": len(not_found),
        "ciks_failed_sample": dict(list(sorted(failed.items()))[:20]),
        "archive_done": len(existing_archives),
        "archive_failed": progress.get("archive_failed", {}),
        **meta,
        "sec_filings_rows": n_rows,
    }
    _atomic_write(out_dir / "sec_fetch_summary.json", json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8"))
    print(json.dumps(summary, ensure_ascii=False, indent=2)[:1800], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
