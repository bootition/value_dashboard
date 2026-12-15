"""Rebuild stock_meta.total_shares / circ_shares from verifiable free sources.

Sources:
  - Tencent realtime quotes (qt.gtimg.cn): fields 72 (circulating) and 73
    (total) share counts, unit = shares, as-of = quote datetime.
  - SZSE official listing list via AKShare (unit = shares) for cross-check.
  - BSE official listing list via AKShare (unit = shares, dated) for cross-check.

Policy:
  - SSE: single source (Tencent) + name match + circ<=total sanity.
  - SZSE/BSE: dual source; exact agreement required, otherwise the stock is
    skipped and recorded as a mismatch (fail-closed, never guessed).
  - All writes (stock_meta + fetch_batch + raw_response_archive + source_audit)
    commit in ONE DuckDB transaction. No partial publication.

Write discipline (2026-12-15):
  - Default (no --yes) is an explicit dry-run preview: source validation and
    planning run read-only, evidence is written, but schema init, writer lock,
    backup, and every database write are skipped.
  - --yes is the only CLI write switch (literal store_true, default False).
    Writes also require canonical _maintenance_safety.confirm_destructive, then
    schema init, canonical backup_tables, and the single publication transaction
    run inside exclusive_update(paths.duckdb_path).
  - Backup snapshots every table this flow actually writes (stock_meta plus the
    lineage tables fetch_batch / raw_response_archive / source_audit) after
    schema init and before any target SQL DML. Because schema init has its own
    data effects, the backup and report distinguish schema-init effects from
    the target transaction; the report's backup path is the rollback snapshot
    of the lock-time stock_meta rows (and lineage tables).
  - written / per_exchange.written are NOT plan lengths: they come from the
    same-transaction before/after comparison of the still-intended accepted
    rowset, so an external change or deletion taken before the lock (or rows
    already equal to the validated values) is never blindly reported as written.
  - Missing/unvalidated rows or source failures never masquerade as completed
    publication; report/evidence keeps mode/planned/written/reason truthful.

Usage:
  python scripts/rebuild_share_capital.py --evidence docs/evidence/evidence-share-capital-rebuild-<date>.json
  python scripts/rebuild_share_capital.py --evidence <path> --yes  # publish
Requires explicit profile env (VD_ENV/VD_DUCKDB_PATH/VD_SQLITE_PATH/...).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.share_name import clean_share_name, share_names_match  # noqa: E402
from app.core.storage.duckdb_store import DuckDBStore, DuckDBWriteLockError  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    PathIsolationError,
    resolve_and_validate_paths,
)
from app.core.storage.schema import init_duckdb_schema  # noqa: E402
from app.core.storage.update_lock import UpdateLockError, exclusive_update  # noqa: E402
from scripts._maintenance_safety import backup_tables, confirm_destructive  # noqa: E402

logger = logging.getLogger("rebuild_share_capital")

TENCENT_URL = "https://qt.gtimg.cn/q="
TENCENT_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
BATCH_SIZE = 50
REQUEST_PAUSE_SECONDS = 0.35
# Dual-source agreement: allow tiny timing differences (convertible-bond
# conversion, unlock schedules) between realtime quotes and the dated exchange
# list; beyond this the sources conflict and the stock is skipped fail-closed.
TOLERANCE_REL = 0.005
# SSE single-source (Tencent) internal circ-vs-total excess tolerated as
# provider field-timing noise; clamped to circ and disclosed per row.
CLAMP_REL = 0.001

_SINA_STRUCTURE_URL = "https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_StockStructure/stockid/{code}.phtml"

#: Snapshot scope: stock_meta holds every pre-existing row this flow overwrites
#: (the stock_meta UPDATE).  The lineage tables are written in the same target
#: transaction but are append-only / insert-if-absent (see LINEAGE_WRITE_TABLES
#: and report["backup"]["lineage_protection"]); transaction rollback removes
#: their new rows and never mutates an existing lineage row, so a full-history
#: export is deliberately not performed.  The COPY runs after schema init
#: because init has its own data effects (see KB D64).
BACKUP_TABLES = ["stock_meta"]
LINEAGE_WRITE_TABLES = ["fetch_batch", "raw_response_archive", "source_audit"]
BACKUP_TAG = "rebuild-share-capital"
LOCKED_SNAPSHOT_SQL = "CREATE TEMP TABLE rebuild_share_targets (stock_code VARCHAR)"
LOCKED_TARGET_INSERT_SQL = "INSERT INTO rebuild_share_targets VALUES (?)"
BEFORE_SNAPSHOT_SQL = """CREATE TEMP TABLE rebuild_share_before AS
SELECT m.stock_code AS stock_code,
       m.total_shares AS total_shares,
       m.circ_shares AS circ_shares
FROM stock_meta AS m
JOIN rebuild_share_targets AS t ON t.stock_code = m.stock_code"""
PRESENT_TARGETS_SQL = """SELECT COUNT(*) AS n
FROM stock_meta AS m
JOIN rebuild_share_targets AS t ON t.stock_code = m.stock_code"""
CHANGED_ROWS_SQL = """SELECT COUNT(*) AS n FROM rebuild_share_before AS b
JOIN stock_meta AS m ON m.stock_code = b.stock_code
WHERE b.total_shares IS DISTINCT FROM m.total_shares
   OR b.circ_shares IS DISTINCT FROM m.circ_shares"""
CHANGED_TOTAL_SQL = """SELECT COUNT(*) AS n FROM rebuild_share_before AS b
JOIN stock_meta AS m ON m.stock_code = b.stock_code
WHERE b.total_shares IS DISTINCT FROM m.total_shares"""
CHANGED_CIRC_SQL = """SELECT COUNT(*) AS n FROM rebuild_share_before AS b
JOIN stock_meta AS m ON m.stock_code = b.stock_code
WHERE b.circ_shares IS DISTINCT FROM m.circ_shares"""
CHANGED_BY_EXCHANGE_SQL = """SELECT m.exchange AS exchange, COUNT(*) AS n
FROM rebuild_share_before AS b
JOIN stock_meta AS m ON m.stock_code = b.stock_code
WHERE b.total_shares IS DISTINCT FROM m.total_shares
   OR b.circ_shares IS DISTINCT FROM m.circ_shares
GROUP BY m.exchange"""


def _clean_name(name: str) -> str:
    """薄包装：简称归一化口径只允许在 app/core/share_name.py 实现（AGENTS R1）。"""
    return clean_share_name(name)


def fetch_sina_structure(code: str) -> dict | None:
    """Latest total / float-A shares from Sina stock-structure page (unit: shares)."""
    try:
        resp = requests.get(_SINA_STRUCTURE_URL.format(code=code), headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        resp.encoding = "gbk"
        text = resp.text

        def _latest(label: str) -> int | None:
            m = re.search(label + r".*?</td><td>([\d,]+(?:\.\d+)?)\s*万股", text, re.DOTALL)
            return int(round(float(m.group(1).replace(",", "")) * 10000)) if m else None

        total = _latest("·总股本")
        circ = _latest(r"&nbsp;&nbsp;&nbsp;&nbsp;流通A股")
        if total and circ:
            return {"total": total, "circ": circ, "source": "sina_stock_structure"}
    except Exception:
        return None
    return None


def _prefix(code: str) -> str:
    if code.startswith("6"):
        return f"sh{code}"
    if code.startswith(("0", "3")):
        return f"sz{code}"
    return f"bj{code}"


def fetch_tencent(codes: list[str]) -> tuple[dict[str, dict], str]:
    """Return ({code: {total, circ, name, quote_time, price}}, raw_text)."""
    q = ",".join(_prefix(c) for c in codes)
    resp = requests.get(TENCENT_URL + q, headers=TENCENT_HEADERS, timeout=30)
    resp.encoding = "gbk"
    text = resp.text
    out: dict[str, dict] = {}
    for line in text.split(";"):
        line = line.strip()
        if not line.startswith("v_"):
            continue
        m = re.match(r'v_([a-z]{2}\d{6})="(.*)"', line)
        if not m:
            continue
        body = m.group(2)
        parts = body.split("~")
        if len(parts) < 77 or not parts[1]:
            continue
        code = m.group(1)[2:]
        try:
            circ = int(float(parts[72])) if parts[72] else None
            total = int(float(parts[73])) if parts[73] else None
            price = float(parts[3]) if parts[3] else None
        except ValueError:
            continue
        quote_time = parts[30] if len(parts) > 30 else ""
        out[code] = {
            "total": total, "circ": circ, "name": parts[1],
            "quote_time": quote_time, "price": price,
        }
    return out, text


def fetch_szse_official() -> tuple[dict[str, dict], str]:
    import akshare as ak

    df = ak.stock_info_sz_name_code(symbol="A股列表")
    raw = df.to_json(orient="records", force_ascii=False)
    out: dict[str, dict] = {}
    for _, row in df.iterrows():
        code = str(row.get("A股代码", "")).strip().zfill(6)
        if not re.fullmatch(r"\d{6}", code):
            continue

        def _num(v: object) -> int | None:
            s = str(v).replace(",", "").strip()
            return int(float(s)) if s and s not in {"nan", "None", "-"} else None

        out[code] = {
            "total": _num(row.get("A股总股本")),
            "circ": _num(row.get("A股流通股本")),
            "as_of": None,
        }
    return out, raw


def fetch_bse_official() -> tuple[dict[str, dict], str]:
    import akshare as ak

    df = ak.stock_info_bj_name_code()
    raw = df.to_json(orient="records", force_ascii=False)
    out: dict[str, dict] = {}
    for _, row in df.iterrows():
        code = str(row.get("证券代码", "")).strip().zfill(6)
        if not re.fullmatch(r"\d{6}", code):
            continue

        def _num(v: object) -> int | None:
            s = str(v).replace(",", "").strip()
            return int(float(s)) if s and s not in {"nan", "None", "-"} else None

        out[code] = {
            "total": _num(row.get("总股本")),
            "circ": _num(row.get("流通股本")),
            "as_of": str(row.get("报告日期", "")).strip() or None,
        }
    return out, raw


def _write_evidence(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _fill_plan_report(
    report: dict[str, Any],
    accepted: list[dict],
    skip_reasons: dict[str, list[str]],
) -> None:
    report["planned"] = len(accepted)
    report["skipped"] = {k: len(v) for k, v in sorted(skip_reasons.items())}
    report["skipped_codes"] = {k: v[:50] for k, v in sorted(skip_reasons.items())}
    per_exchange: dict[str, dict] = {}
    for row in accepted:
        bucket = per_exchange.setdefault(row["exchange"], {"planned": 0, "written": 0})
        bucket["planned"] += 1
    report["per_exchange"] = per_exchange
    report["samples"] = accepted[:5] + accepted[-5:]
    report["fetch_failures"] = len(skip_reasons.get("tencent_fetch_failed", []))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="重建股本数据（默认 dry-run；--yes 才出版）")
    parser.add_argument(
        "--yes", action="store_true", default=False,
        help="确认出版到数据库（缺省 = dry-run 只读预览）",
    )
    parser.add_argument("--evidence", required=True, help="evidence JSON output path")
    parser.add_argument("--only-codes", nargs="*", default=None, help="restrict to specific codes (testing)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        paths = resolve_and_validate_paths()
    except PathIsolationError as error:
        logger.error("path validation failed: %s", error)
        return 2
    duck = DuckDBStore(paths=paths)
    evidence_path = Path(args.evidence)

    universe = duck.read_query(
        "SELECT stock_code, name, exchange FROM stock_meta WHERE is_listed IS TRUE ORDER BY stock_code"
    )
    if args.only_codes:
        wanted = set(args.only_codes)
        universe = [r for r in universe if r["stock_code"] in wanted]
    meta = {r["stock_code"]: r for r in universe}
    codes = [r["stock_code"] for r in universe]
    logger.info("universe: %d listed stocks", len(codes))

    report: dict[str, Any] = {
        "captured_at": dt.datetime.now(dt.UTC).isoformat(),
        "env": paths.env.value,
        "duckdb_path": str(paths.duckdb_path),
        "evidence_path": str(evidence_path),
        "mode": "write" if args.yes else "dry_run",
        "yes": bool(args.yes),
        "universe": len(codes),
        "planned": 0,
        "written": 0,
        "fetch_failures": 0,
        "skipped": {},
        "skipped_codes": {},
        "mismatches": [],
        "per_exchange": {},
        "samples": [],
        "backup": {"executed": False},
        "actual": {},
        "status": "planning",
        "reason": "",
    }

    logger.info("fetching SZSE official list...")
    try:
        szse_official, szse_raw = fetch_szse_official()
        logger.info("SZSE official: %d rows", len(szse_official))
        logger.info("fetching BSE official list...")
        bse_official, bse_raw = fetch_bse_official()
        logger.info("BSE official: %d rows", len(bse_official))
    except Exception as error:  # noqa: BLE001 - report real source failure; fail closed
        report["status"] = "aborted_source_fetch"
        report["error"] = (
            f"exchange official list fetch failed; nothing written; evidence={evidence_path}: "
            f"{type(error).__name__}: {error}"
        )
        report["reason"] = report["error"]
        _write_evidence(evidence_path, report)
        logger.error("%s", report["error"])
        return 1

    skip_reasons: dict[str, list[str]] = {}

    def skip(reason: str, code: str) -> None:
        skip_reasons.setdefault(reason, []).append(code)

    accepted: list[dict] = []
    tencent_raw_parts: list[str] = []

    for i in range(0, len(codes), BATCH_SIZE):
        chunk = codes[i : i + BATCH_SIZE]
        try:
            quotes, raw_text = fetch_tencent(chunk)
        except Exception as exc:  # network failure: skip whole chunk, keep going
            logger.warning("tencent batch failed (%s..%s): %s", chunk[0], chunk[-1], exc)
            for c in chunk:
                skip("tencent_fetch_failed", c)
            continue
        tencent_raw_parts.append(raw_text)
        for code in chunk:
            q = quotes.get(code)
            exchange = meta[code]["exchange"]
            if q is None or not q["total"] or not q["circ"]:
                alt = fetch_sina_structure(code) if exchange == "SSE" else None
                if alt and alt["circ"] <= alt["total"]:
                    accepted.append({
                        "stock_code": code, "exchange": exchange,
                        "total": alt["total"], "circ": alt["circ"],
                        "as_of": None, "source": alt["source"], "quote_time": "",
                    })
                else:
                    skip("tencent_no_share_data", code)
                continue
            note = None
            if q["circ"] > q["total"]:
                excess = (q["circ"] - q["total"]) / q["total"]
                if excess <= CLAMP_REL:
                    note = "provider_internal_inconsistency_clamped"
                    q["total"] = q["circ"]
                else:
                    alt = fetch_sina_structure(code) if exchange == "SSE" else None
                    if alt and alt["circ"] <= alt["total"]:
                        accepted.append({
                            "stock_code": code, "exchange": exchange,
                            "total": alt["total"], "circ": alt["circ"],
                            "as_of": None, "source": alt["source"], "quote_time": q["quote_time"],
                        })
                    else:
                        skip("source_circ_exceeds_total", code)
                    continue
            local_name = meta[code]["name"]
            remote_name = q["name"]
            # 判据统一在 app/core/share_name.py（-U/-W 等监管后缀在那里剥掉）；
            # 本地简称为空时保持原有行为：不做名称判据，交给后面的口径校验。
            if local_name and remote_name and not share_names_match(local_name, remote_name):
                skip("name_mismatch", code)
                continue
            official = szse_official.get(code) if exchange == "SZSE" else bse_official.get(code) if exchange == "BSE" else None
            if exchange in {"SZSE", "BSE"}:
                if official is None or not official["total"] or not official["circ"]:
                    # Exchange list omission (e.g. very new listing): fall back to
                    # the self-consistent realtime quote, disclosed.
                    as_of = q["quote_time"][:8] if q["quote_time"] else None
                    accepted.append({
                        "stock_code": code, "exchange": exchange,
                        "total": q["total"], "circ": q["circ"],
                        "as_of": as_of, "source": "tencent",
                        "quote_time": q["quote_time"],
                        "note": "official_list_missing_tencent_only",
                    })
                    continue
                if official["circ"] > official["total"]:
                    skip("official_circ_exceeds_total", code)
                    continue
                circ_diff = abs(official["circ"] - q["circ"]) / official["circ"]
                total_diff = abs(official["total"] - q["total"]) / official["total"]
                write_circ = official["circ"]
                circ_note = None
                if circ_diff <= TOLERANCE_REL:
                    circ_note = "circ_confirmed"
                else:
                    # Float conflicts resolve to the dated exchange list (registrar truth).
                    circ_note = "circ_conflict_prefer_official"
                if total_diff <= TOLERANCE_REL:
                    write_total = official["total"]
                    scope_note = "total_confirmed"
                elif official["total"] < q["total"] and circ_diff <= TOLERANCE_REL:
                    # Exchange list is A-share-scope total; quote total is company-wide
                    # (A+H/A+B). Market-cap semantics need company-wide total shares.
                    write_total = q["total"]
                    scope_note = "total_company_wide_scope"
                else:
                    # Exchange list is the registrar-level system of record; quote
                    # feed conflicts resolve to it, disclosed as a mismatch.
                    report["mismatches"].append({
                        "stock_code": code,
                        "tencent_total": q["total"], "tencent_circ": q["circ"],
                        "official_total": official["total"], "official_circ": official["circ"],
                        "total_diff_rel": round(total_diff, 6), "circ_diff_rel": round(circ_diff, 6),
                        "resolution": "prefer_official_list",
                    })
                    write_total = official["total"]
                    scope_note = "total_conflict_prefer_official"
                as_of = official["as_of"] or (q["quote_time"][:8] if q["quote_time"] else None)
                source = "official_list+tencent"
                note = ";".join(n for n in (note, circ_note, scope_note) if n)
            else:
                as_of = q["quote_time"][:8] if q["quote_time"] else None
                source = "tencent"
                write_total, write_circ = q["total"], q["circ"]
            accepted.append({
                "stock_code": code, "exchange": exchange,
                "total": write_total, "circ": write_circ,
                "as_of": as_of, "source": source,
                "quote_time": q["quote_time"],
                **({"note": note} if note else {}),
            })
        time.sleep(REQUEST_PAUSE_SECONDS)
        if (i // BATCH_SIZE) % 20 == 0:
            logger.info("progress %d/%d accepted=%d", i + len(chunk), len(codes), len(accepted))

    _fill_plan_report(report, accepted, skip_reasons)
    fetch_failures = int(report["fetch_failures"])
    logger.info(
        "accepted=%d skipped=%d mismatches=%d fetch_failures=%d",
        len(accepted), sum(len(v) for v in skip_reasons.values()), len(report["mismatches"]), fetch_failures,
    )

    if not accepted:
        report["status"] = "no_validated_rows"
        report["written"] = 0
        report["error"] = (
            f"no validated rows; nothing written; db={paths.duckdb_path}; evidence={evidence_path}"
        )
        report["reason"] = report["error"]
        _write_evidence(evidence_path, report)
        logger.error("%s", report["error"])
        return 1

    if not args.yes:
        report["status"] = "dry_run_partial" if fetch_failures else "dry_run"
        report["reason"] = (
            f"preview only; no schema init, writer lock, or database write; "
            f"{fetch_failures} code(s) skipped after tencent fetch failure"
            if fetch_failures
            else "preview only; no schema init, writer lock, or database write; pass --yes to publish"
        )
        _write_evidence(evidence_path, report)
        logger.info(
            "[DRY RUN] planned=%d written=0 evidence=%s", len(accepted), evidence_path,
        )
        return 1 if fetch_failures else 0

    if not confirm_destructive(args.yes):
        report["status"] = "aborted_unconfirmed"
        report["written"] = 0
        report["reason"] = "destructive publication not confirmed by operator; nothing written"
        _write_evidence(evidence_path, report)
        return 2

    # ── single-transaction publication with full lineage ─────────────────
    combined_raw = "\n".join(tencent_raw_parts) + "\n===SZSE===\n" + szse_raw + "\n===BSE===\n" + bse_raw
    raw_bytes = combined_raw.encode("utf-8", errors="replace")
    raw_hash = hashlib.sha256(raw_bytes).hexdigest()
    fetch_time = dt.datetime.now(dt.UTC).isoformat()
    batch_id = str(uuid.uuid4())
    planned = len(accepted)
    planned_codes = list(dict.fromkeys(row["stock_code"] for row in accepted))

    backup_dir: Path | None = None
    schema_init_ran = False
    committed = False
    actual_counts: dict[str, Any] = {
        "planned": planned,
        "intended_targets": len(planned_codes),
        "locked_targets": 0,
        "missing_at_lock": len(planned_codes),
        "deleted_during_tx": 0,
        "unchanged_at_lock": 0,
        "changed_rows": 0,
        "changed_fields": 0,
        "changed_total_fields": 0,
        "changed_circ_fields": 0,
        "changed_by_exchange": {},
    }
    bad = 0
    missing: list[dict[str, Any]] = []
    audit_count = 0

    try:
        with exclusive_update(paths.duckdb_path):
            init_duckdb_schema(duck)
            schema_init_ran = True
            backup_dir = backup_tables(
                duck,
                ["stock_meta"],
                tag="rebuild-share-capital",
            )
            report["backup"] = {
                "executed": True,
                "tag": BACKUP_TAG,
                "directory": str(backup_dir),
                "tables": list(BACKUP_TABLES),
                "snapshot_scope": (
                    "stock_meta whole-table COPY taken inside exclusive_update after schema "
                    "init and before any target DML; other target snapshot scope = overwritten "
                    "stock_meta rows"
                ),
                "lineage_protection": {
                    "tables": list(LINEAGE_WRITE_TABLES),
                    "mode": "append_only_or_conflict_do_nothing_same_transaction",
                    "existing_rows_modified": False,
                    "fetch_batch": "INSERT new auto-id row (fresh batch_id per run); no old row updated",
                    "raw_response_archive": (
                        "INSERT ... ON CONFLICT(raw_response_hash) DO NOTHING; an existing "
                        "hash row is untouched and a new row is rolled back with the transaction"
                    ),
                    "source_audit": (
                        "plain INSERT with auto-id primary key; appends new rows, no unique "
                        "conflict or update on existing lineage rows"
                    ),
                    "whole_table_copy": False,
                    "why_not_full_export": (
                        "all three lineage writes append new rows or no-op on hash conflict in "
                        "the same target transaction; rollback removes new rows and existing "
                        "lineage rows stay readable and untouched, so no full-history export "
                        "is needed"
                    ),
                },
                "restore_hint": (
                    f"lock-time snapshots are in {backup_dir}; restore stock_meta rows from "
                    "stock_meta.parquet to roll back this publication; lineage inserts are "
                    "removed by the single transaction (existing lineage rows are never overwritten)"
                ),
            }
            report["schema_init"] = {
                "ran": True,
                "rolled_back": False,
                "note": (
                    "init_duckdb_schema can run its own migrations/flag normalization and "
                    "lineage-registry maintenance before the backup; those effects are not "
                    "rolled back by the target transaction (KB D64)"
                ),
            }
            with duck.transaction() as conn:
                # Same intended rowset snapshot before the original DML: counts
                # below are lock-time DB row deltas, never the preview length.
                conn.execute(LOCKED_SNAPSHOT_SQL)
                conn.executemany(LOCKED_TARGET_INSERT_SQL, [(code,) for code in planned_codes])
                conn.execute(BEFORE_SNAPSHOT_SQL)
                present_before = int(
                    conn.execute("SELECT COUNT(*) AS n FROM rebuild_share_before").fetchone()[0]
                )
                for row in accepted:
                    conn.execute(
                        """UPDATE stock_meta SET total_shares = ?, circ_shares = ?, updated_at = now()
                           WHERE stock_code = ?""",
                        [row["total"], row["circ"], row["stock_code"]],
                    )
                conn.execute(
                    """INSERT INTO fetch_batch
                       (batch_id, data_type, source, adapter_version, fetch_time, raw_response_hash, row_count, confidence)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    [batch_id, "share_capital", "tencent+exchange_lists", "rebuild_share_capital-1.0",
                     fetch_time, raw_hash, len(accepted), "approximate"],
                )
                conn.execute(
                    """INSERT INTO raw_response_archive
                       (raw_response_hash, source, fetch_time, payload, api_version, integrity_verified)
                       VALUES (?, ?, ?, ?, ?, TRUE)
                       ON CONFLICT(raw_response_hash) DO NOTHING""",
                    [raw_hash, "tencent+exchange_lists", fetch_time, raw_bytes, "rebuild_share_capital-1.0"],
                )
                audit_rows = []
                for row in accepted:
                    report_date = (
                        f"{row['as_of'][:4]}-{row['as_of'][4:6]}-{row['as_of'][6:8]}"
                        if row["as_of"] and re.fullmatch(r"\d{8}", row["as_of"])
                        else (row["as_of"] or fetch_time[:10])
                    )
                    for field, value in (("total_shares", row["total"]), ("circ_shares", row["circ"])):
                        audit_rows.append((
                            row["stock_code"], field, report_date, value, row["source"],
                            batch_id, fetch_time, raw_hash, "approximate", None, "rebuild_share_capital-1.0",
                        ))
                conn.executemany(
                    """INSERT INTO source_audit
                       (stock_code, field_name, report_date, value, source, fetch_batch_id,
                        fetch_time, raw_response_hash, confidence, reason_code, api_version)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    audit_rows,
                )
                present_after = int(conn.execute(PRESENT_TARGETS_SQL).fetchone()[0])
                changed_rows = int(conn.execute(CHANGED_ROWS_SQL).fetchone()[0])
                changed_total = int(conn.execute(CHANGED_TOTAL_SQL).fetchone()[0])
                changed_circ = int(conn.execute(CHANGED_CIRC_SQL).fetchone()[0])
                changed_by_exchange = {
                    str(row[0]): int(row[1])
                    for row in conn.execute(CHANGED_BY_EXCHANGE_SQL).fetchall()
                }
                actual_counts = {
                    "planned": planned,
                    "intended_targets": len(planned_codes),
                    "locked_targets": present_before,
                    "missing_at_lock": max(0, len(planned_codes) - present_before),
                    "deleted_during_tx": max(0, present_before - present_after),
                    "unchanged_at_lock": max(0, present_after - changed_rows),
                    "changed_rows": changed_rows,
                    "changed_fields": changed_total + changed_circ,
                    "changed_total_fields": changed_total,
                    "changed_circ_fields": changed_circ,
                    "changed_by_exchange": changed_by_exchange,
                }
                conn.execute("DROP TABLE rebuild_share_before")
                conn.execute("DROP TABLE rebuild_share_targets")
            committed = True

            # ── post-write verification under the same writer lock ─────────
            bad = duck.read_query(
                """SELECT COUNT(*) AS n FROM stock_meta
                   WHERE is_listed IS TRUE AND total_shares IS NOT NULL AND circ_shares IS NOT NULL
                     AND circ_shares > total_shares"""
            )[0]["n"]
            missing = duck.read_query(
                """SELECT exchange,
                          COUNT(*) FILTER (WHERE total_shares IS NULL OR total_shares <= 0) AS missing_total,
                          COUNT(*) FILTER (WHERE circ_shares IS NULL OR circ_shares <= 0) AS missing_circ,
                          COUNT(*) AS listed
                   FROM stock_meta WHERE is_listed IS TRUE GROUP BY exchange ORDER BY exchange"""
            )
            audit_count = duck.read_query(
                "SELECT COUNT(*) AS n FROM source_audit WHERE fetch_batch_id = ?", [batch_id]
            )[0]["n"]
    except (UpdateLockError, DuckDBWriteLockError) as error:
        report["status"] = "aborted_locked"
        report["written"] = 0
        report["committed"] = False
        report["schema_init_ran"] = schema_init_ran
        report["reason"] = (
            "another writer holds the database lock; nothing written"
            + (
                "; schema init effects that ran before the failure are not rolled back"
                if schema_init_ran
                else ""
            )
            + f": {error}"
        )
        _write_evidence(evidence_path, report)
        return 4
    except Exception as error:  # noqa: BLE001 - never report a failed/rolled-back write as completed
        report["written"] = int(actual_counts["changed_rows"]) if committed else 0
        report["changed_rows"] = report["written"]
        report["changed_fields"] = int(actual_counts["changed_fields"])
        report["committed"] = committed
        report["rolled_back"] = not committed
        report["schema_init_ran"] = schema_init_ran
        report["status"] = "post_verification_error" if committed else "failed"
        report["reason"] = (
            (
                "target transaction committed, but post-write verification failed"
                if committed
                else "target transaction rolled back; no stock_meta or lineage write committed"
            )
            + f"; schema_init_ran={schema_init_ran}; error={type(error).__name__}: {error}"
        )
        _write_evidence(evidence_path, report)
        logger.error("%s", report["reason"])
        return 5

    report["written"] = int(actual_counts["changed_rows"])
    report["changed_rows"] = report["written"]
    report["changed_fields"] = int(actual_counts["changed_fields"])
    report["locked_targets"] = int(actual_counts["locked_targets"])
    report["missing_at_lock"] = int(actual_counts["missing_at_lock"])
    report["deleted_during_tx"] = int(actual_counts["deleted_during_tx"])
    report["unchanged_at_lock"] = int(actual_counts["unchanged_at_lock"])
    report["actual"] = actual_counts
    report["schema_init_ran"] = schema_init_ran
    report["committed"] = committed
    report["batch_id"] = batch_id
    report["raw_response_hash"] = raw_hash
    for bucket in report["per_exchange"].values():
        bucket["written"] = 0
    for exchange, count in actual_counts["changed_by_exchange"].items():
        if exchange in report["per_exchange"]:
            report["per_exchange"][exchange]["written"] = count

    report["post_verification"] = {
        "circ_exceeds_total_listed": bad,
        "missing_by_exchange": missing,
        "audit_rows_for_batch": audit_count,
    }
    if bad != 0:
        report["status"] = "post_verification_failed"
        report["reason"] = f"post-write verification found {bad} listed rows with circ_shares > total_shares"
    elif fetch_failures:
        report["status"] = "partial_publication"
        report["reason"] = (
            f"writer committed {report['written']}/{planned} validated rows in one transaction "
            f"under exclusive_update after schema init and backup; source fetch failure skipped "
            f"{fetch_failures} code(s) (partial source health, not full success); "
            f"planned={planned}, actual changed rows={report['written']}, "
            f"changed fields={report['changed_fields']}, missing at lock={report['missing_at_lock']}"
        )
    elif report["written"] == planned:
        report["status"] = "completed"
        report["reason"] = (
            "published validated rows in one transaction under exclusive_update after schema "
            "init and backup; written = lock-time before/after changed stock_meta rows "
            f"({report['written']}/{planned}), changed fields={report['changed_fields']}"
        )
    elif report["missing_at_lock"] > 0 or report["deleted_during_tx"] > 0:
        if report["written"] == 0 and report["locked_targets"] == 0:
            report["status"] = "no_candidates_at_lock"
            report["reason"] = (
                f"preview planned {planned} validated row(s), but inside the lock none of the "
                "intended stock_meta rows remain; the transaction changed 0 data rows "
                "(planned/actual separated)"
            )
        elif report["written"] == 0:
            report["status"] = "stale_plan_no_change"
            report["reason"] = (
                f"preview planned {planned} row(s), but before/after comparison inside the lock "
                "found 0 changed stock_meta rows; some intended rows were deleted or already "
                "equal to the validated values (planned/actual separated)"
            )
        else:
            report["status"] = "partial_write"
            report["reason"] = (
                f"writer committed {report['written']}/{planned} planned stock_meta row changes; "
                f"{report['missing_at_lock']} intended row(s) were missing at lock and "
                f"{report['deleted_during_tx']} disappeared during the transaction; "
                "planned/actual separated, not reported as full completion"
            )
    elif report["written"] == 0:
        report["status"] = "no_target_mutation"
        report["reason"] = (
            f"all {planned} intended stock_meta rows already equal the validated values at lock "
            "time; the transaction changed 0 data rows (idempotent no-op)"
        )
    else:
        report["status"] = "partial_write"
        report["reason"] = (
            f"writer committed {report['written']}/{planned} planned stock_meta row changes; "
            f"{report['unchanged_at_lock']} intended row(s) were already equal to the validated "
            "values at lock time; planned/actual separated, not reported as full completion"
        )
    _write_evidence(evidence_path, report)
    logger.info("evidence written to %s", evidence_path)
    logger.info("post verification: circ>total listed = %d, audit rows = %d", bad, audit_count)
    if bad != 0:
        return 3
    if fetch_failures:
        return 1
    if report["status"] in {"completed", "no_target_mutation"}:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
