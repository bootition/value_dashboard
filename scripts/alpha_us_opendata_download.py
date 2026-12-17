"""Download AlphaPilot official opendata for the US market and build a manifest.

Data source: the user-authorized AlphaPilot official MCP server, tool
``data_urls`` (free opendata files).  Signed links live for 10 minutes, so this
script asks for links per batch and downloads immediately.  Downloads are
resumable: a dropped stream keeps the ``.part`` file and the next attempt asks
for the remaining byte range (curl ``-C -``; R2 supports Range); an expired link is renewed
with a fresh ``data_urls`` call for that one key.

Auth/helper files stay outside git in ``.planning/2026-12-17-global-market/``
(``alpha_mcp.py``, ``alpha-oauth-client.json``, ``alpha-oauth-token.json``).
Output goes to ``.planning/2026-12-17-global-market/us-opendata/``:

    files/<remote key>          parquet files mirroring the remote layout
    manifest.json               bytes, sha256, rows, columns, time ranges, ...
    summary.md                  human-readable aggregate + per-file tables
    download.log                append-only run log
    probe-sizes.json            optional expected sizes (Range probe)

Reproduce (run from the us-market-data worktree with any Python that has
requests + pyarrow, e.g. the audit worktree's venv):

    python scripts/alpha_us_opendata_download.py
    python scripts/alpha_us_opendata_download.py --skip-1h
    python scripts/alpha_us_opendata_download.py --manifest-only

Only US equity-market entries in the official index are selected; crypto /
futures / funding / OI / spot / perps are never requested.  US macro and
treasury series are downloaded but tagged ``context`` and kept separate from
the equity tables in the manifest and summary.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

DEFAULT_AUTH_DIR = ".planning/2026-12-17-global-market"
DEFAULT_INDEX = ".planning/2026-12-17-global-market/alpha-opendata-index.json"
DEFAULT_OUT = ".planning/2026-12-17-global-market/us-opendata"
MARKET = "us"
CONTEXT_PREFIXES = ("macro/", "treasury/")

# Groups the task explicitly asked for; any group that is absent from the
# official index is reported as an index gap instead of being silently skipped.
REQUIRED_GROUPS = {
    "us": [
        "kline/1d/us",
        "kline/1h/us",
        "financials/us",
        "fundamentals/1d/us",
        "events/1d/us",
        "index/1d/us",
        "index_members/us",
        "profile/us",
        "shares/us",
        "share_classes/us",
        "ciks/us",
        "dividends/us",
        "splits/us",
        "earnings/us",
        "metrics_ttm/us",
        "insider/us",
        "macro/1d/us",
        "treasury/1d/us",
    ],
}

VALUE_COUNT_COLUMNS = ("item", "unit", "form", "span", "code", "index", "class")
DISTINCT_COLUMNS = ("symbol", "coin", "cik", "index")
PRIMARY_TIME_ORDER = (
    "datetime",
    "date",
    "filing_date",
    "transaction_date",
    "available",
    "counted",
)
PERIOD_RE = re.compile(r"^\d{4}$|^\d{4}-\d{2}$")
CURL_MAX_TIME = 1200
API_RETRIES = 8
CALL_LOCK = threading.Lock()


class RunLog:
    """Print progress and append the same lines to ``download.log``."""

    def __init__(self, out_dir: Path) -> None:
        self.path = out_dir / "download.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text("", encoding="utf-8")

    def __call__(self, message: str) -> None:
        line = f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {message}"
        print(line, flush=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def load_alpha_helper(auth_dir: Path) -> Any:
    helper_path = auth_dir / "alpha_mcp.py"
    if not helper_path.is_file():
        raise SystemExit(f"missing AlphaPilot helper: {helper_path}")
    spec = importlib.util.spec_from_file_location("alpha_mcp_user_auth", helper_path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load AlphaPilot helper: {helper_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def group_of(key: str) -> str:
    parts = key.split("/")
    if parts[-1].endswith(".parquet"):
        parts[-1] = parts[-1][: -len(".parquet")]
    if len(parts) > 1 and PERIOD_RE.match(parts[-1]):
        parts = parts[:-1]
    return "/".join(parts)


def category_of(key: str) -> str:
    return "context" if key.startswith(CONTEXT_PREFIXES) else "equity"


def kind_of(group: str, series_groups: set[str]) -> str:
    return "series" if group in series_groups else "table"


def expected_keys(index: dict[str, Any], market: str) -> tuple[list[str], set[str]]:
    """Return all ``{path}/{period}.parquet`` keys for one market from the index."""
    keys: list[str] = []
    series_groups: set[str] = set()
    for path, meta in index.get("series", {}).items():
        if not path.endswith(f"/{market}"):
            continue
        series_groups.add(path)
        periods = meta.get("periods") or []
        for period in periods:
            keys.append(f"{path}/{period}.parquet")
    for path, meta in index.get("tables", {}).items():
        if not path.endswith(f"/{market}"):
            continue
        periods = meta.get("periods") or []
        if periods:
            for period in periods:
                keys.append(f"{path}/{period}.parquet")
        else:
            keys.append(f"{path}.parquet")
    return sorted(set(keys)), series_groups


def download_rank(key: str) -> int:
    group = group_of(key)
    if group == "kline/1h/us":
        return 3
    if group == "kline/1d/us":
        return 2
    return 1


def auto_batch_size(rank: int) -> int:
    return {1: 16, 2: 6, 3: 8}[rank]


def parquet_ok(path: Path) -> bool:
    try:
        pq.ParquetFile(path)
    except Exception:
        return False
    return True


def iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def call_data_urls(helper: Any, keys: list[str], log: RunLog | None = None) -> dict[str, str]:
    """Ask the MCP for signed links, retrying transient TLS/API blips.

    The token refresh inside ``alpha_mcp`` goes through the same flaky link, so a
    single SSL EOF must not abort a multi-GB run; each attempt re-enters the
    helper (which refreshes again when needed).
    """
    last_exc: Exception | None = None
    for attempt in range(1, API_RETRIES + 1):
        try:
            with CALL_LOCK:
                result = helper.call_tool("data_urls", {"keys": keys}, timeout=180)
            data = helper.result_json(result)
            urls = data.get("urls", {})
            missing = [k for k in keys if k not in urls]
            if missing:
                raise RuntimeError(f"data_urls returned no link for {missing[:5]}")
            return {k: urls[k] for k in keys}
        except Exception as exc:
            last_exc = exc
            detail = f"{type(exc).__name__}: {str(exc)[:140]}"
            if log is not None:
                log(f"API retry {attempt}/{API_RETRIES} data_urls({len(keys)} keys): {detail}")
            if attempt < API_RETRIES:
                time.sleep(min(1.5 * attempt, 8.0))
    raise RuntimeError(
        f"data_urls failed after {API_RETRIES} attempts: {type(last_exc).__name__}: {str(last_exc)[:200]}"
    )


class Downloader:
    """Range-resumable downloader for one output root (curl backend).

    ``requests``/urllib3 stalled on the large R2 parquet streams in this
    environment while ``curl.exe`` sustained multi-MB/s, so transfers shell
    out to curl.  curl's ``-C -`` resumes a partial file with a Range request;
    its exit code 0 plus the ``-w`` http code is what we validate.
    """

    def __init__(
        self,
        *,
        helper: Any,
        files_dir: Path,
        probe: dict[str, Any],
        log: RunLog,
        retries: int,
        workers: int,
        force: bool,
    ) -> None:
        self.helper = helper
        self.files_dir = files_dir
        self.probe = probe
        self.log = log
        self.retries = retries
        self.workers = workers
        self.force = force
        self.curl = shutil.which("curl.exe") or shutil.which("curl")
        if not self.curl:
            raise SystemExit("curl executable not found (Windows 10+ ships curl.exe)")

    def expected_size(self, key: str) -> int | None:
        item = self.probe.get(key)
        if isinstance(item, dict) and isinstance(item.get("size"), int) and item["size"] > 0:
            return item["size"]
        return None

    def refresh_url(self, key: str) -> str:
        return call_data_urls(self.helper, [key], self.log)[key]

    def probe_total(self, url: str) -> int | None:
        """Read the total object size from a 1-byte Range response."""
        proc = subprocess.run(
            [
                self.curl, "-sS", "-r", "0-0", "-D", "-", "-o", os.devnull,
                "--connect-timeout", "20", "--max-time", "60", url,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        match = re.search(r"(?im)^content-range:\s*bytes\s+\d+-\d+/(\d+)", proc.stdout or "")
        return int(match.group(1)) if match else None

    def download_one(self, key: str, url: str) -> dict[str, Any]:
        target = self.files_dir / key
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        expected = self.expected_size(key)
        if expected is None:
            expected = self.probe_total(url)
        if target.exists() and not self.force:
            size = target.stat().st_size
            # A live current-period object can grow after probe-sizes.json was
            # taken; the parquet footer, not the stale probe, is authoritative.
            if parquet_ok(target):
                if expected is not None and size != expected:
                    self.log(
                        f"PRESENT {key}: actual {size} bytes != probe {expected}; "
                        "accepted (parquet footer ok)"
                    )
                if tmp.exists():
                    tmp.unlink()
                return {"key": key, "status": "present", "bytes": size, "attempts": 0}
            self.log(f"INVALID existing {key} ({size} bytes, expected {expected}); re-downloading")
            target.unlink()
        if self.force and tmp.exists():
            tmp.unlink()

        attempts = 0
        last_error = "unknown"
        current_url = url
        while attempts < self.retries:
            attempts += 1
            size = tmp.stat().st_size if tmp.exists() else 0
            if size > 0 and parquet_ok(tmp):
                break
            cmd = [
                self.curl, "-sS", "-o", str(tmp),
                "--connect-timeout", "20", "--max-time", str(CURL_MAX_TIME),
                "--speed-limit", "10240", "--speed-time", "60",
                "-w", "%{http_code} %{size_download} %{time_total}",
            ]
            if size > 0:
                cmd += ["-C", "-"]
            cmd.append(current_url)
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=CURL_MAX_TIME + 60,
                )
            except subprocess.TimeoutExpired:
                last_error = "curl process timeout"
                continue
            stdout = (proc.stdout or "").strip()
            first = stdout.split(" ", 1)[0] if stdout else ""
            http = int(first) if first.isdigit() else 0
            if http in (401, 403, 410):
                last_error = f"HTTP {http} (link expired?)"
                try:
                    current_url = self.refresh_url(key)
                    self.log(f"RENEW {key}: {last_error}; fetched fresh link")
                except Exception as exc:
                    last_error = f"{last_error}; refresh failed {type(exc).__name__}: {str(exc)[:100]}"
                    time.sleep(min(1.5 * attempts, 6.0))
                continue
            if http == 416:
                last_error = "HTTP 416 Range Not Satisfiable"
                if tmp.exists() and parquet_ok(tmp):
                    break
                tmp.unlink(missing_ok=True)
                continue
            stderr = (proc.stderr or "").strip().replace("\n", " ")[:140]
            if http not in (200, 206):
                last_error = f"curl exit {proc.returncode}, HTTP {http}: {stderr}"
                time.sleep(min(0.4 + attempts * 0.2, 2.5))
                continue
            size = tmp.stat().st_size if tmp.exists() else 0
            if proc.returncode != 0:
                last_error = f"curl exit {proc.returncode} after {size} bytes: {stderr}"
                time.sleep(min(0.4 + attempts * 0.2, 2.5))
                continue
            if parquet_ok(tmp):
                break
            last_error = "parquet footer invalid after complete read"
            tmp.unlink(missing_ok=True)
            continue

        if tmp.exists():
            size = tmp.stat().st_size
            if parquet_ok(tmp):
                if expected is not None and size != expected:
                    self.log(
                        f"SIZE-CHANGED {key}: probe {expected} -> actual {size} bytes; "
                        "accepted (parquet footer ok)"
                    )
                tmp.replace(target)
                return {"key": key, "status": "downloaded", "bytes": size, "attempts": attempts}
            return {
                "key": key,
                "status": "failed",
                "bytes": size,
                "attempts": attempts,
                "error": last_error,
            }
        return {
            "key": key,
            "status": "failed",
            "bytes": 0,
            "attempts": attempts,
            "error": last_error,
        }

    def run_batch(self, keys: list[str], urls: dict[str, str]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {pool.submit(self.download_one, key, urls[key]): key for key in keys}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    item = future.result()
                except Exception as exc:  # keep the batch alive; report the key
                    item = {
                        "key": key,
                        "status": "failed",
                        "bytes": 0,
                        "attempts": 0,
                        "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                    }
                results.append(item)
                if item["status"] == "failed":
                    self.log(
                        f"FAIL  {key} ({item.get('bytes', 0)} bytes, "
                        f"{item.get('attempts', 0)} attempts): {item.get('error')}"
                    )
                elif item["status"] == "downloaded":
                    self.log(f"OK    {key} {item['bytes'] / 1e6:.2f} MB ({item['attempts']} attempts)")
        return results

    def download_all(self, keys: list[str], batch_size: int) -> tuple[list[str], list[dict[str, Any]]]:
        """Download keys in priority order; retry failures in later passes."""
        ordered = sorted(keys, key=lambda k: (download_rank(k), k))
        rank_order = [1, 2, 3]
        pending: list[str] = []
        done: list[str] = []
        failures: dict[str, dict[str, Any]] = {}
        for rank in rank_order:
            rank_keys = [k for k in ordered if download_rank(k) == rank and k not in done]
            size = batch_size or auto_batch_size(rank)
            for start in range(0, len(rank_keys), size):
                batch = rank_keys[start : start + size]
                self.log(f"BATCH rank={rank} {len(batch)} keys: {batch[0]} .. {batch[-1]}")
                try:
                    urls = call_data_urls(self.helper, batch, self.log)
                except Exception as exc:
                    self.log(f"BATCH URL FAIL {len(batch)} keys: {type(exc).__name__}: {str(exc)[:140]}")
                    for key in batch:
                        failures[key] = {
                            "key": key,
                            "status": "failed",
                            "bytes": 0,
                            "attempts": 0,
                            "error": f"data_urls failed: {type(exc).__name__}: {str(exc)[:140]}",
                        }
                    continue
                results = self.run_batch(batch, urls)
                for item in results:
                    if item["status"] in ("downloaded", "present"):
                        done.append(item["key"])
                        failures.pop(item["key"], None)
                    else:
                        failures[item["key"]] = item
                pending = [k for k in rank_keys if k in failures]
                if pending:
                    self.log(f"RETRY rank={rank}: {len(pending)} failed keys")
                    try:
                        urls = call_data_urls(self.helper, pending, self.log)
                    except Exception as exc:
                        self.log(f"RETRY URL FAIL {len(pending)} keys: {str(exc)[:140]}")
                        continue
                    results = self.run_batch(pending, urls)
                    for item in results:
                        if item["status"] in ("downloaded", "present"):
                            done.append(item["key"])
                            failures.pop(item["key"], None)
                        else:
                            failures[item["key"]] = item
        failed = [failures[k] for k in sorted(failures)]
        return done, failed


def temporal_range(values: list[Any]) -> list[str | None]:
    if not values:
        return [None, None]
    return [iso(min(values)), iso(max(values))]


def primary_range(
    temporal: dict[str, list[str | None]], names: set[str]
) -> list[str | None] | None:
    if "start" in temporal and "end" in temporal:
        return [temporal["start"][0], temporal["end"][1]]
    if "from" in temporal and "to" in temporal:
        return [temporal["from"][0], temporal["to"][1]]
    for name in PRIMARY_TIME_ORDER:
        if name in temporal and temporal[name][0] is not None and name in names:
            return temporal[name]
    for name, span in temporal.items():
        if name in names and span[0] is not None:
            return span
    return None


def inspect_parquet(path: Path) -> dict[str, Any]:
    """Read footer + the few analysis columns; never materialises wide tables."""
    pf = pq.ParquetFile(path)
    schema = pf.schema_arrow
    names = [field.name for field in schema]
    columns = [{"name": field.name, "type": str(field.type)} for field in schema]
    temporal_names = [
        field.name
        for field in schema
        if pa.types.is_timestamp(field.type)
        or pa.types.is_date(field.type)
        or pa.types.is_time(field.type)
    ]
    distinct_names = [name for name in DISTINCT_COLUMNS if name in names]
    vcat_names = [name for name in VALUE_COUNT_COLUMNS if name in names]
    read_columns = list(dict.fromkeys(temporal_names + distinct_names + vcat_names))
    temporal: dict[str, list[str | None]] = {}
    distinct: dict[str, int] = {}
    distinct_values: dict[str, list[Any]] = {}
    value_counts: dict[str, list[list[Any]]] = {}
    if read_columns:
        table = pq.read_table(path, columns=read_columns)
        for name in temporal_names:
            col = table.column(name)
            if col.null_count == col.length:
                temporal[name] = [None, None]
                continue
            mm = pc.min_max(col)
            temporal[name] = [iso(mm["min"].as_py()), iso(mm["max"].as_py())]
        for name in distinct_names:
            uniques = pc.unique(table.column(name).drop_null()).to_pylist()
            distinct[name] = len(uniques)
            distinct_values[name] = uniques
        for name in vcat_names:
            vc = pc.value_counts(table.column(name))
            pairs: list[list[Any]] = []
            for row in vc.to_pylist():
                if row["values"] is None:
                    continue
                pairs.append([row["values"], int(row["counts"])])
            pairs.sort(key=lambda pair: (-pair[1], str(pair[0])))
            value_counts[name] = pairs
    time_range = primary_range(temporal, set(names))
    return {
        "rows": pf.metadata.num_rows,
        "row_groups": pf.metadata.num_row_groups,
        "columns": columns,
        "temporal": temporal,
        "time_range": time_range,
        "distinct": distinct,
        "distinct_values": distinct_values,
        "value_counts": value_counts,
    }


def build_manifest(
    *,
    out_dir: Path,
    index_path: Path,
    index: dict[str, Any],
    keys: list[str],
    series_groups: set[str],
    failures: list[dict[str, Any]],
    log: RunLog,
) -> dict[str, Any]:
    files_dir = out_dir / "files"
    entries: list[dict[str, Any]] = []
    missing: list[str] = []
    group_sets: dict[str, dict[str, set[Any]]] = {}
    group_vcat: dict[str, dict[str, dict[Any, int]]] = {}
    group_vcat_total: dict[str, dict[str, int]] = {}
    group_temporal: dict[str, dict[str, list[Any]]] = {}
    for key in sorted(keys, key=lambda k: (group_of(k), k)):
        path = files_dir / key
        if not path.exists():
            missing.append(key)
            continue
        group = group_of(key)
        info = inspect_parquet(path)
        rel = path.relative_to(out_dir).as_posix()
        entry: dict[str, Any] = {
            "key": key,
            "path": rel,
            "group": group,
            "category": category_of(key),
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
            "rows": info["rows"],
            "row_groups": info["row_groups"],
            "columns": info["columns"],
            "time_columns": info["temporal"],
            "time_range": info["time_range"],
            "distinct": info["distinct"],
        }
        entries.append(entry)
        gsets = group_sets.setdefault(group, {})
        for name, values in info["distinct_values"].items():
            gsets.setdefault(name, set()).update(values)
        gt = group_temporal.setdefault(group, {})
        for name, span in info["temporal"].items():
            if span[0] is None:
                continue
            current = gt.get(name)
            if current is None:
                gt[name] = [span[0], span[1]]
            else:
                if span[0] < current[0]:
                    current[0] = span[0]
                if span[1] > current[1]:
                    current[1] = span[1]
        gv = group_vcat.setdefault(group, {})
        gtot = group_vcat_total.setdefault(group, {})
        for name, pairs in info["value_counts"].items():
            bucket = gv.setdefault(name, {})
            for value, count in pairs:
                bucket[value] = bucket.get(value, 0) + count
                gtot[name] = gtot.get(name, 0) + count

    groups: list[dict[str, Any]] = []
    for group in sorted(group_sets):
        group_entries = [e for e in entries if e["group"] == group]
        columns: list[dict[str, str]] = group_entries[0]["columns"] if group_entries else []
        temporal: dict[str, list[str | None]] = {}
        for name, span in sorted(group_temporal.get(group, {}).items()):
            temporal[name] = [iso(span[0]), iso(span[1])]
        names = {col["name"] for col in columns}
        gmeta: dict[str, Any] = {
            "group": group,
            "kind": kind_of(group, series_groups),
            "category": category_of(group_entries[0]["key"]) if group_entries else "equity",
            "files": len(group_entries),
            "rows": sum(e["rows"] for e in group_entries),
            "bytes": sum(e["bytes"] for e in group_entries),
            "columns": columns,
            "temporal_columns": temporal,
            "time_range": primary_range(temporal, names),
            "distinct": {name: len(values) for name, values in group_sets.get(group, {}).items()},
        }
        if group in group_vcat:
            categorical: dict[str, Any] = {}
            for name, bucket in group_vcat[group].items():
                top = sorted(bucket.items(), key=lambda pair: (-pair[1], str(pair[0])))
                categorical[name] = {
                    "total_rows": group_vcat_total[group].get(name, 0),
                    "distinct": len(bucket),
                    "top": [{"value": value, "count": count} for value, count in top[:100]],
                }
            gmeta["categorical"] = categorical
        groups.append(gmeta)

    present_groups = set(group_sets)
    required = REQUIRED_GROUPS.get(MARKET, [])
    index_missing = [g for g in required if g not in present_groups]
    exclusion_note = {
        "excluded_families": [
            "kline/*/crypto",
            "kline/*/hyperliquid",
            "kline/*/hyperliquid-spot",
            "kline/*/binance",
            "kline/*/xyz",
            "funding/*",
            "oi/*",
            "spot/*",
            "margin/*",
        ],
        "reason": "US equity-market task: crypto/futures/perp/funding/OI/spot are out of scope, "
        "never requested; US macro/treasury are context-only.",
        "context_groups": sorted(g for g in present_groups if g.startswith(CONTEXT_PREFIXES)),
    }
    index_bytes = index_path.read_bytes()
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "market": MARKET,
        "source": {
            "provider": "AlphaPilot official MCP",
            "tool": "data_urls",
            "index_file": index_path.name,
            "index_bytes": len(index_bytes),
            "index_sha256": sha256_bytes(index_bytes),
            "series_groups": sorted(series_groups),
            "tables_groups": sorted(
                g for g in present_groups if g not in series_groups
            ),
        },
        "output_root": "us-opendata",
        "files_dir": "files",
        "totals": {
            "files": len(entries),
            "bytes": sum(e["bytes"] for e in entries),
            "rows": sum(e["rows"] for e in entries),
            "expected_files": len(keys),
            "missing_files": len(missing),
        },
        "equity_totals": {
            "files": sum(1 for e in entries if e["category"] == "equity"),
            "bytes": sum(e["bytes"] for e in entries if e["category"] == "equity"),
            "rows": sum(e["rows"] for e in entries if e["category"] == "equity"),
        },
        "context_totals": {
            "files": sum(1 for e in entries if e["category"] == "context"),
            "bytes": sum(e["bytes"] for e in entries if e["category"] == "context"),
            "rows": sum(e["rows"] for e in entries if e["category"] == "context"),
        },
        "gaps": {
            "index_missing_required_groups": index_missing,
            "missing_files": missing,
            "failed_downloads": failures,
            "exclusions": exclusion_note,
        },
        "groups": groups,
        "entries": entries,
    }
    return manifest


def fmt_bytes(value: int) -> str:
    if value >= 1 << 30:
        return f"{value / (1 << 30):.2f} GiB"
    if value >= 1 << 20:
        return f"{value / (1 << 20):.2f} MiB"
    if value >= 1 << 10:
        return f"{value / (1 << 10):.2f} KiB"
    return f"{value} B"


def span_text(span: list[str | None] | None) -> str:
    if not span:
        return "-"
    return f"{span[0] or '?'} .. {span[1] or '?'}"


def render_summary(manifest: dict[str, Any]) -> str:
    totals = manifest["totals"]
    gaps = manifest["gaps"]
    lines: list[str] = []
    lines.append("# AlphaPilot US opendata 下载清单（task-23 / us-market-data）")
    lines.append("")
    lines.append(f"- 生成时间（UTC）：{manifest['generated_at']}")
    lines.append(
        "- 来源：AlphaPilot 官方 MCP `data_urls`（免费 opendata）；索引 "
        f"`{manifest['source']['index_file']}` "
        f"sha256 `{manifest['source']['index_sha256'][:16]}…`"
    )
    lines.append(
        "- 落盘：`.planning/2026-12-17-global-market/us-opendata/files/<远端 key>`；"
        "机器可读清单 `manifest.json`；本文件 `summary.md`"
    )
    lines.append(
        "- 范围：官方 index 中所有 `*/us` series 与 table；`macro/1d/us`、`treasury/1d/us` "
        "标为 `context`，其余为 `equity`。"
    )
    lines.append(
        "- 不抓：crypto / futures / funding / OI / spot / perps（非 US 股票，未发出任何请求）。"
    )
    lines.append(
        f"- **总计：{totals['files']}/{totals['expected_files']} 个文件，"
        f"{totals['bytes']:,} bytes（{fmt_bytes(totals['bytes'])}），"
        f"{totals['rows']:,} 行**"
    )
    lines.append(
        f"  - equity：{manifest['equity_totals']['files']} 文件 / "
        f"{manifest['equity_totals']['rows']:,} 行 / "
        f"{fmt_bytes(manifest['equity_totals']['bytes'])}"
    )
    lines.append(
        f"  - context：{manifest['context_totals']['files']} 文件 / "
        f"{manifest['context_totals']['rows']:,} 行 / "
        f"{fmt_bytes(manifest['context_totals']['bytes'])}"
    )
    lines.append("")
    lines.append("## 缺口与口径说明")
    lines.append("")
    index_missing = gaps["index_missing_required_groups"]
    if index_missing:
        lines.append(
            "- **官方 index 缺失（未抓，不伪造）**："
            + "、".join(f"`{g}`" for g in index_missing)
            + "。这些分组在 `alpha-opendata-index.json` 中没有条目，`data_urls` 无从领取；"
            "US 侧指数相关只有 `index_members/us` 表（见下）。"
        )
    else:
        lines.append("- 官方 index 覆盖了全部要求的 US 分组。")
    if gaps["missing_files"]:
        lines.append(
            f"- **应下未下文件（{len(gaps['missing_files'])}）**："
            + "、".join(f"`{k}`" for k in gaps["missing_files"][:30])
            + (" …" if len(gaps["missing_files"]) > 30 else "")
        )
    else:
        lines.append("- 应下的文件全部落盘，无缺失。")
    if gaps["failed_downloads"]:
        lines.append("- 失败记录：" + "; ".join(
            f"`{item['key']}` ({item.get('error')})" for item in gaps["failed_downloads"]
        ))
    lines.append(
        "- context 标记：" + "、".join(f"`{g}`" for g in gaps["exclusions"]["context_groups"])
        + "；不作为选股/基本面数据，仅作宏观上下文。"
    )
    lines.append(
        "- `time_range` 口径：`datetime`/`date` 等主日期列；`financials/us` 为 "
        "`min(start)..max(end)`；`ciks/us` 为 `min(from)..max(to)`；"
        "全部时间列各自 min/max 见 `manifest.json` 的 `entries[].time_columns` 与分组表。"
    )
    lines.append(
        "- 财务/事件表的日期为数据源原始口径（无时区的时间戳按原值序列化，不加时区解释）；"
        "行数/字节/sha256 均为落盘文件实测。"
    )
    lines.append("")
    lines.append("## 分组汇总")
    lines.append("")
    lines.append(
        "| 分组 | 类型 | 类别 | 文件 | 行数 | 字节 | 时间范围 | 去重主体 | 列 |"
    )
    lines.append("|---|---|---|---:|---:|---:|---|---|---|")
    for g in manifest["groups"]:
        distinct = ",".join(f"{k}={v}" for k, v in g["distinct"].items()) or "-"
        cols = ", ".join(c["name"] for c in g["columns"])
        lines.append(
            f"| `{g['group']}` | {g['kind']} | {g['category']} | {g['files']} | "
            f"{g['rows']:,} | {fmt_bytes(g['bytes'])} | {span_text(g['time_range'])} | "
            f"{distinct} | {cols} |"
        )
    lines.append("")
    lines.append("### 分组时间列（min .. max）")
    lines.append("")
    for g in manifest["groups"]:
        tc = g["temporal_columns"]
        if not tc:
            continue
        lines.append(f"- `{g['group']}`：" + "；".join(
            f"`{name}` {span_text(span)}" for name, span in tc.items()
        ))
    lines.append("")
    lines.append("## 分类值汇总（来自实测 value_counts，各列 top ≤100）")
    lines.append("")
    for g in manifest["groups"]:
        cat = g.get("categorical")
        if not cat:
            continue
        lines.append(f"### `{g['group']}`")
        lines.append("")
        for name, item in cat.items():
            top = item["top"]
            rendered = ", ".join(
                f"{entry['value']}×{entry['count']:,}" for entry in top
            )
            more = ""
            if item["distinct"] > len(top):
                more = f" …（另有 {item['distinct'] - len(top)} 个取值未展示）"
            lines.append(
                f"- `{name}`（去重 {item['distinct']}，非空行 {item['total_rows']:,}）："
                + rendered + more
            )
        lines.append("")
    lines.append("## 分文件明细")
    lines.append("")
    for g in manifest["groups"]:
        entries = [e for e in manifest["entries"] if e["group"] == g["group"]]
        if len(entries) <= 1:
            continue
        lines.append(f"### `{g['group']}`")
        lines.append("")
        lines.append("| key | 行数 | 字节 | 时间范围 |")
        lines.append("|---|---:|---:|---|")
        for e in entries:
            lines.append(
                f"| `{e['key']}` | {e['rows']:,} | {fmt_bytes(e['bytes'])} | "
                f"{span_text(e['time_range'])} |"
            )
        lines.append("")
    single = [e for e in manifest["entries"] if sum(
        1 for x in manifest["entries"] if x["group"] == e["group"]
    ) == 1]
    if single:
        lines.append("### 单文件表（完整行数/字节/时间范围）")
        lines.append("")
        lines.append("| key | 行数 | 字节 | 时间范围 |")
        lines.append("|---|---:|---:|---|")
        for e in single:
            lines.append(
                f"| `{e['key']}` | {e['rows']:,} | {fmt_bytes(e['bytes'])} | "
                f"{span_text(e['time_range'])} |"
            )
        lines.append("")
    lines.append("## 复现")
    lines.append("")
    lines.append("在 `us-market-data` worktree 下（用已有 venv Python，绝对路径亦可）：")
    lines.append("")
    lines.append("```powershell")
    lines.append(
        "& \"D:\\Mr.Q\\掌控经济\\value-dashboard\\.agents\\worktrees\\"
        "audit-backtest-data-readiness\\.venv\\Scripts\\python.exe\" "
        "scripts/alpha_us_opendata_download.py"
    )
    lines.append(
        "& \"...\\python.exe\" scripts/alpha_us_opendata_download.py --manifest-only"
    )
    lines.append("```")
    lines.append("")
    lines.append(
        "- 下载器：`scripts/alpha_us_opendata_download.py`（本分支提交；`.planning/` 下数据不入 git）。"
    )
    lines.append(
        "- 鉴权：`.planning/2026-12-17-global-market/alpha_mcp.py` + "
        "`alpha-oauth-client.json` + `alpha-oauth-token.json`（refresh_token 自动续期，不落库）。"
    )
    lines.append(
        "- 重新运行会跳过已完成且 parquet 校验通过的文件；`--force` 全量重下；"
        "`--skip-1h` 跳过 1h；`--manifest-only` 只重建清单。"
    )
    lines.append("")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--auth-dir", default=DEFAULT_AUTH_DIR)
    parser.add_argument("--index", default=DEFAULT_INDEX)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=0, help="0 = auto per rank")
    parser.add_argument("--retries", type=int, default=25, help="per-file resume attempts")
    parser.add_argument("--skip-1h", action="store_true", help="do not download kline/1h/us")
    parser.add_argument("--manifest-only", action="store_true", help="no downloads, rebuild manifest")
    parser.add_argument("--force", action="store_true", help="re-download even if present")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    auth_dir = Path(args.auth_dir).resolve()
    index_path = Path(args.index).resolve()
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    log = RunLog(out_dir)
    index = json.loads(index_path.read_text(encoding="utf-8"))
    keys, series_groups = expected_keys(index, MARKET)
    if args.skip_1h:
        keys = [k for k in keys if group_of(k) != "kline/1h/us"]
    log(f"index={index_path} market={MARKET} keys={len(keys)} out={out_dir}")
    probe_path = out_dir / "probe-sizes.json"
    probe = json.loads(probe_path.read_text(encoding="utf-8")) if probe_path.is_file() else {}

    failures: list[dict[str, Any]] = []
    if not args.manifest_only:
        helper = load_alpha_helper(auth_dir)
        downloader = Downloader(
            helper=helper,
            files_dir=out_dir / "files",
            probe=probe,
            log=log,
            retries=args.retries,
            workers=args.workers,
            force=args.force,
        )
        started = time.time()
        done, failures = downloader.download_all(keys, args.batch_size)
        elapsed = time.time() - started
        done_bytes = sum(
            (out_dir / "files" / key).stat().st_size for key in done if (out_dir / "files" / key).exists()
        )
        log(
            f"DOWNLOAD DONE in {elapsed:.1f}s: {len(done)}/{len(keys)} files ok, "
            f"{len(failures)} failed, {done_bytes / 1e9:.2f} GB"
        )
    else:
        log("MANIFEST-ONLY: skipping downloads")

    log("building manifest (sha256 + parquet stats) ...")
    manifest = build_manifest(
        out_dir=out_dir,
        index_path=index_path,
        index=index,
        keys=keys,
        series_groups=series_groups,
        failures=failures,
        log=log,
    )
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    summary = render_summary(manifest)
    (out_dir / "summary.md").write_text(summary, encoding="utf-8")
    totals = manifest["totals"]
    log(
        f"MANIFEST DONE: {totals['files']}/{totals['expected_files']} files, "
        f"{totals['bytes']:,} bytes, {totals['rows']:,} rows; "
        f"missing={len(manifest['gaps']['missing_files'])} "
        f"index_gaps={manifest['gaps']['index_missing_required_groups']}"
    )
    if manifest["gaps"]["missing_files"] or failures:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
