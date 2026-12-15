"""Repair NULL announcement_date in dividends by re-querying CNINFO via AKShare.

The previous supplement run fetched real ex_dates for 53,877 records across 5,074
stocks, but announcement_date was not captured because the AKShare adapter field
map and the supplement scripts column-handling logic did not match the actual
CNINFO API column name "实施公告日期".

This script re-queries only stocks that currently have dividends with missing
announcement_date and updates matching records by (stock_code, ex_date).

P1-3 fix: the dividend UPDATE, raw_response_archive, fetch_batch, and
source_audit writes share one DuckDB transaction per stock/source batch through
the canonical DataInitializer record helpers, so a partial failure cannot leave
half-written lineage.

Write protection (2026-12-15, task-188)
---------------------------------------
- Default (no --yes) and legacy --dry-run are read-only plans: SQL SELECTs plus
  the same CNINFO -> eastmoney -> THS source fetches; no init_duckdb_schema,
  backup, writer lock, transaction or database write runs.  The report keeps
  preview counters (planned/fetched) separate from actual applied rows.
- --yes is the only write switch (literal store_true, default False).
  --yes together with --dry-run is rejected by parser.error before any write.
- The write path requires canonical _maintenance_safety.confirm_destructive,
  then one exclusive_update(paths.duckdb_path) covering init_duckdb_schema,
  backup_tables(dividends + raw/source lineage tables), the per-stock/source
  transactions (UPDATE + fetch_batch + raw_response_archive + source_audit),
  pending snapshot registration and the final remaining-NULL read.  Backup runs
  before any target write.  Schema init may already have written schema state
  before the backup; that boundary is disclosed via schema_init_started/ran and
  is not claimed to roll the whole database back to its pre-schema state.
- Only planned candidate stock codes are processed inside the lock (current
  state is re-read; no new unplanned codes).  fetched_rows counts source
  matches, attempted_rows counts rows sent into a transaction, and updated /
  applied_rows counts the committed in-transaction before-minus-after NULL
  COUNT (never len(fetched rows) or driver rowcount).  Per-stock source errors
  and per-source write failures are isolated and counted as fetch_errors /
  write_errors; a partial commit is reported as "partial", not "completed".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import akshare as ak

from app.core.adapters.base import FetchResult, SourceMetadata
from app.core.init import DataInitializer
from app.core.storage.duckdb_store import (
    DuckDBReadLockedError,
    DuckDBStore,
    DuckDBWriteLockError,
)
from app.core.storage.path_policy import PathIsolationError, require_formal_maintenance_paths
from app.core.storage.schema import init_duckdb_schema
from app.core.storage.sqlite_store import SQLiteStore
from app.core.storage.update_lock import UpdateLockError, exclusive_update
from scripts._maintenance_safety import backup_tables, confirm_destructive

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

RATE_LIMIT = 0.5


def _parse_date(value: object) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw in ("nan", "NaT", "None") or len(raw) < 10:
        return None
    day = raw[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    return day


def _fetch_ths_dividends(stock_code: str, remaining: dict[str, float]) -> list[dict[str, str | float]]:
    """同花顺分红历史作为第三降级源；允许旧数据除权日 ±5 天对齐。"""
    try:
        df = ak.stock_fhps_detail_ths(symbol=stock_code)
    except Exception:
        return []
    if df is None or df.empty:
        return []
    matched: list[dict[str, str | float]] = []
    for target_ex in remaining:
        target_day = datetime.strptime(target_ex, "%Y-%m-%d").date()
        best: dict[str, str | float] | None = None
        best_gap = 9999
        for _, row in df.iterrows():
            ex = _parse_date(row.iloc[6] if len(row) > 6 else None)
            ann = _parse_date(row.iloc[3] if len(row) > 3 else None)
            if not ex or not ann:
                continue
            gap = abs((target_day - datetime.strptime(ex, "%Y-%m-%d").date()).days)
            if gap <= 5 and gap < best_gap:
                best = {
                    "stock_code": stock_code,
                    "ex_date": target_ex,
                    "announcement_date": ann,
                    "dividend_per_share": remaining[target_ex],
                    "source_ex_date": ex,
                    "match_gap_days": gap,
                }
                best_gap = gap
        if best is not None:
            matched.append(best)
    return matched


def _fetch_eastmoney_dividends(stock_code: str, remaining: dict[str, float]) -> list[dict[str, str | float]]:
    """东财 F10 分红历史作为 CNINFO 缺失公告日的降级数据源。"""
    try:
        df = ak.stock_fhps_detail_em(symbol=stock_code)
    except Exception:
        return []
    if df is None or df.empty:
        return []
    matched: list[dict[str, str | float]] = []
    for _, row in df.iterrows():
        ex_date = _parse_date(row.iloc[16] if len(row) > 16 else None)
        if not ex_date or ex_date not in remaining:
            continue
        announce_date = _parse_date(row.iloc[18] if len(row) > 18 else None)
        if announce_date is None:
            announce_date = _parse_date(row.iloc[1] if len(row) > 1 else None)
        if announce_date is None:
            continue
        matched.append({
            "stock_code": stock_code,
            "ex_date": ex_date,
            "announcement_date": announce_date,
            "dividend_per_share": remaining[ex_date],
        })
    return matched


def _strip_code(code: str) -> str:
    return code.strip().zfill(6)


# --------------------------------------------------------------------------- #
# 写路径使用的字面 SQL / 常量（保留旧 predicate、参数顺序、来源和 api_version）
# --------------------------------------------------------------------------- #
TARGET_STOCKS_SQL = """SELECT DISTINCT stock_code FROM dividends
           WHERE announcement_date IS NULL
             AND ex_date IS NOT NULL
           ORDER BY stock_code"""
EXISTING_NULL_SQL = (
    "SELECT ex_date, dividend_per_share FROM dividends "
    "WHERE stock_code = ? AND announcement_date IS NULL AND ex_date IS NOT NULL "
    "ORDER BY ex_date"
)
UPDATE_ANNOUNCEMENT_SQL = """UPDATE dividends SET announcement_date = ?
   WHERE stock_code = ? AND ex_date = ? AND announcement_date IS NULL"""
NULL_COUNT_SQL = (
    "SELECT COUNT(*) AS count FROM dividends "
    "WHERE stock_code = ? AND announcement_date IS NULL AND ex_date IS NOT NULL"
)
REMAINING_NULL_SQL = "SELECT COUNT(*) AS count FROM dividends WHERE announcement_date IS NULL AND ex_date IS NOT NULL"

SOURCE_CNINFO = "cninfo"
SOURCE_EASTMONEY = "eastmoney_f10"
SOURCE_THS = "ths"
CNINFO_API_VERSION = "cninfo-dividend-1"
EASTMONEY_API_VERSION = "eastmoney-dividend-history-1"
THS_API_VERSION = "ths-dividend-history-1"

#: 写路径会改动的表：目标 dividends + 血缘（fetch_batch / source_audit / raw archive）
#: + archive 分区登记/valid_hash；schema_migrations 等由 init_duckdb_schema 写，
#: 属于 schema_init_ran 的已知边界（备份发生在 init 之后，不回滚 schema 到旧版）。
BACKUP_TABLES = (
    "dividends",
    "raw_response_archive",
    "raw_response_archive_valid_hash",
    "raw_response_archive_partitions",
    "fetch_batch",
    "source_audit",
)
BACKUP_TAG = "repair-dividend-announcement-dates"


def _empty_counts() -> dict:
    return {
        "planned_stocks": 0,
        "preview_stocks": None,
        "stocks_processed": 0,
        "planned_updates": 0,
        "locked_candidates": None,
        "fetched_rows": 0,
        "fetched_by_source": {SOURCE_CNINFO: 0, SOURCE_EASTMONEY: 0, SOURCE_THS: 0},
        "attempted_rows": 0,
        "applied_rows": 0,
        "applied_by_source": {SOURCE_CNINFO: 0, SOURCE_EASTMONEY: 0, SOURCE_THS: 0},
        "updated": 0,
        "skipped_existing_rows": 0,
        "no_match_stocks": 0,
        "matched_stocks": 0,
        "vanished_stocks": 0,
        "errors": 0,
        "fetch_errors": 0,
        "write_errors": 0,
    }


def _base_report(mode: str) -> dict:
    result = {
        "mode": mode,
        "yes": mode == "write",
        "dry_run": mode != "write",
        "target": "dividends.announcement_date",
        "status": "planned",
        "reason": "",
        "schema_init_started": False,
        "schema_init_ran": False,
        "backup_started": False,
        "backup_completed": False,
        "backup_tables": list(BACKUP_TABLES),
        "backup_tag": BACKUP_TAG,
        "backup_dir": None,
        "remaining_null": None,
        "pending_snapshot_recompute": None,
    }
    result.update(_empty_counts())
    return result


def _collect_candidate_codes(duck: DuckDBStore, sample: int = 0) -> list[str]:
    stocks = duck.read_query(TARGET_STOCKS_SQL)
    stock_codes = [row["stock_code"] for row in stocks]
    if sample > 0:
        stock_codes = stock_codes[:sample]
    return stock_codes


def _match_cninfo_rows(df, plain_code: str, existing_by_date: dict) -> tuple[list[dict], bool]:
    """旧 CNINFO 行匹配逻辑（除权日/实施方案公告日期/只匹配当前 NULL 的 ex_date）。"""
    matched_rows: list[dict] = []
    fetched_any = False
    for _, row in df.iterrows():
        ex_date_raw = row.get("除权日") or row.get("除权除息日")
        if ex_date_raw is None or (hasattr(ex_date_raw, "__module__") and str(ex_date_raw) == "nan"):
            continue
        ex_date_str = str(ex_date_raw).strip()
        if not ex_date_str or ex_date_str in ("nan", "NaT") or len(ex_date_str) < 10:
            continue
        ex_date = ex_date_str[:10]

        try:
            datetime.strptime(ex_date, "%Y-%m-%d")
        except ValueError:
            continue

        if ex_date not in existing_by_date:
            continue

        announce_date_raw = row.get("实施方案公告日期")
        announce_date = None
        if announce_date_raw is not None:
            raw_str = str(announce_date_raw).strip()
            if raw_str and raw_str not in ("nan", "NaT", "None") and len(raw_str) >= 10:
                try:
                    announce_date = raw_str[:10]
                    datetime.strptime(announce_date, "%Y-%m-%d")
                except ValueError:
                    announce_date = None

        if announce_date is not None:
            fetched_any = True
            matched_rows.append({
                "stock_code": plain_code,
                "ex_date": ex_date,
                "announcement_date": announce_date,
                "dividend_per_share": existing_by_date[ex_date],
            })
    return matched_rows, fetched_any


def _write_source_rows(
    duck: DuckDBStore,
    init: DataInitializer,
    plain_code: str,
    source: str,
    api_version: str,
    matched_rows: list[dict],
    raw: str,
    counts: dict,
) -> None:
    """一次来源批次的单事务写入（UPDATE + 业务行 + raw/fetch_batch/source_audit）。

    事务边界与原脚本一致：每只股票/每个来源一个 duck.transaction()，绝不降为
    autocommit。调用方持有 exclusive_update 写锁。锁内重新读取当前 NULL 行，
    只写仍为 NULL 的 ex_date；applied 是事务内 before/after NULL COUNT 差值，
    不是 len(fetched_rows) 或驱动 rowcount。写失败整体回滚并计入 write_errors，
    不阻断其它股票/来源（per-code 隔离）。
    """
    try:
        with duck.transaction() as conn:
            current = conn.execute(EXISTING_NULL_SQL, [plain_code]).fetchall()
            current_dates = {str(row[0])[:10] for row in current}
            applicable = [row for row in matched_rows if row["ex_date"] in current_dates]
            counts["skipped_existing_rows"] += len(matched_rows) - len(applicable)
            if not applicable:
                return
            counts["attempted_rows"] += len(applicable)
            before_null = int(conn.execute(NULL_COUNT_SQL, [plain_code]).fetchone()[0])
            for row in applicable:
                conn.execute(
                    UPDATE_ANNOUNCEMENT_SQL,
                    [row["announcement_date"], plain_code, row["ex_date"]],
                )
            result = FetchResult(
                data=applicable,
                metadata=SourceMetadata(
                    source=source,
                    fetch_time=datetime.now(UTC),
                    raw_response_hash=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                    confidence="approximate",
                    api_version=api_version,
                    row_count=len(applicable),
                ),
                raw_response=raw.encode("utf-8"),
            )
            batch_id = init._record_batch_in_connection(conn, result, "dividends", len(applicable))
            init._record_field_audit_in_connection(
                conn, result, applicable, plain_code, "ex_date", batch_id,
            )
            after_null = int(conn.execute(NULL_COUNT_SQL, [plain_code]).fetchone()[0])
            applied = before_null - after_null
    except Exception as error:
        logger.error("  %s %s canonical write failed: %s", plain_code, source, error)
        counts["errors"] += 1
        counts["write_errors"] += 1
        return
    counts["applied_rows"] += applied
    counts["updated"] += applied
    counts["applied_by_source"][source] += applied


def _preview_repair(duck: DuckDBStore, sample: int = 0) -> dict:
    """默认/--dry-run 的只读 plan：只读库 + 拉源，不 init、不备份、不取锁、不写库。"""
    stock_codes = _collect_candidate_codes(duck, sample=sample)
    logger.info("候选股票: %d (总 NULL announcement_date 目标)", len(stock_codes))
    counts = _empty_counts()
    counts["planned_stocks"] = len(stock_codes)
    counts["preview_stocks"] = len(stock_codes)
    counts["stocks_processed"] = len(stock_codes)
    for i, plain_code in enumerate(stock_codes):
        try:
            time.sleep(RATE_LIMIT)
            existing = duck.read_query(EXISTING_NULL_SQL, [plain_code])
            if not existing:
                continue
            existing_by_date = {
                str(row["ex_date"])[:10]: row["dividend_per_share"] for row in existing
            }
            df = ak.stock_dividend_cninfo(symbol=plain_code)
            if df is None or len(df) == 0:
                logger.debug("  %s: CNINFO 无数据", plain_code)
                continue
            matched_rows, fetched_any = _match_cninfo_rows(df, plain_code, existing_by_date)
            if matched_rows:
                counts["fetched_rows"] += len(matched_rows)
                counts["fetched_by_source"][SOURCE_CNINFO] += len(matched_rows)
            cninfo_dates = {row["ex_date"] for row in matched_rows}
            remaining_by_date = {
                ex_date: dps for ex_date, dps in existing_by_date.items()
                if ex_date not in cninfo_dates
            }
            eastmoney_rows: list[dict] = []
            if remaining_by_date:
                eastmoney_rows = _fetch_eastmoney_dividends(plain_code, remaining_by_date)
                if eastmoney_rows:
                    fetched_any = True
                    counts["fetched_rows"] += len(eastmoney_rows)
                    counts["fetched_by_source"][SOURCE_EASTMONEY] += len(eastmoney_rows)
            eastmoney_dates = {row["ex_date"] for row in eastmoney_rows}
            ths_remaining = {
                ex_date: dps for ex_date, dps in existing_by_date.items()
                if ex_date not in cninfo_dates and ex_date not in eastmoney_dates
            }
            if ths_remaining:
                ths_rows = _fetch_ths_dividends(plain_code, ths_remaining)
                if ths_rows:
                    fetched_any = True
                    counts["fetched_rows"] += len(ths_rows)
                    counts["fetched_by_source"][SOURCE_THS] += len(ths_rows)
            if fetched_any:
                counts["matched_stocks"] += 1
            else:
                counts["no_match_stocks"] += 1
            if (i + 1) % 100 == 0:
                logger.info("进度: %d/%d, 计划更新 %d 条, 抓取错误 %d", i + 1, len(stock_codes), counts["fetched_rows"], counts["fetch_errors"])
        except Exception as e:
            counts["errors"] += 1
            counts["fetch_errors"] += 1
            if counts["errors"] <= 5:
                logger.warning("  %s 失败: %s", plain_code, e)
    counts["planned_updates"] = counts["fetched_rows"]
    return counts


def repair(duck: DuckDBStore, init: DataInitializer, planned_codes: list[str] | None = None) -> dict:
    """Re-fetch announcement dates and update only NULL records.

    Caller (main) holds exclusive_update(paths.duckdb_path); this function only
    ever runs inside that lock.  ``planned_codes`` is the preview candidate list;
    only stocks still present with NULL announcement_date inside the lock are
    processed (no new unplanned codes are added).  Per-stock source errors and
    per-source write failures are isolated and counted; applied rows are actual
    committed before/after NULL counts, never len(fetched rows).
    """
    counts = _empty_counts()
    if planned_codes is None:
        stock_codes = _collect_candidate_codes(duck)
    else:
        planned = list(planned_codes)
        current = set(_collect_candidate_codes(duck))
        stock_codes = [code for code in planned if code in current]
    counts["locked_candidates"] = len(stock_codes)
    counts["stocks_processed"] = len(stock_codes)
    logger.info("锁内候选股票: %d (预览 %s)", len(stock_codes), len(planned_codes) if planned_codes is not None else "-")

    for i, plain_code in enumerate(stock_codes):
        try:
            time.sleep(RATE_LIMIT)
            existing = duck.read_query(EXISTING_NULL_SQL, [plain_code])
            if not existing:
                counts["vanished_stocks"] += 1
                continue
            existing_by_date = {
                str(row["ex_date"])[:10]: row["dividend_per_share"] for row in existing
            }
            df = ak.stock_dividend_cninfo(symbol=plain_code)
            if df is None or len(df) == 0:
                logger.debug("  %s: CNINFO 无数据", plain_code)
                continue
            fetched_any = False
            matched_rows, cninfo_fetched_any = _match_cninfo_rows(df, plain_code, existing_by_date)
            fetched_any = fetched_any or cninfo_fetched_any
            if matched_rows:
                counts["fetched_rows"] += len(matched_rows)
                counts["fetched_by_source"][SOURCE_CNINFO] += len(matched_rows)
                raw = df.to_json(orient="records", date_format="iso", force_ascii=False)
                _write_source_rows(
                    duck, init, plain_code, SOURCE_CNINFO, CNINFO_API_VERSION,
                    matched_rows, raw, counts,
                )

            cninfo_dates = {row["ex_date"] for row in matched_rows}
            remaining_by_date = {
                ex_date: dps for ex_date, dps in existing_by_date.items()
                if ex_date not in cninfo_dates
            }
            eastmoney_rows: list[dict] = []
            if remaining_by_date:
                eastmoney_rows = _fetch_eastmoney_dividends(plain_code, remaining_by_date)
                if eastmoney_rows:
                    fetched_any = True
                    counts["fetched_rows"] += len(eastmoney_rows)
                    counts["fetched_by_source"][SOURCE_EASTMONEY] += len(eastmoney_rows)
                    raw = json.dumps(eastmoney_rows, ensure_ascii=False, default=str)
                    _write_source_rows(
                        duck, init, plain_code, SOURCE_EASTMONEY, EASTMONEY_API_VERSION,
                        eastmoney_rows, raw, counts,
                    )
            eastmoney_dates = {row["ex_date"] for row in eastmoney_rows}
            ths_remaining = {
                ex_date: dps for ex_date, dps in existing_by_date.items()
                if ex_date not in cninfo_dates and ex_date not in eastmoney_dates
            }
            if ths_remaining:
                ths_rows = _fetch_ths_dividends(plain_code, ths_remaining)
                if ths_rows:
                    fetched_any = True
                    counts["fetched_rows"] += len(ths_rows)
                    counts["fetched_by_source"][SOURCE_THS] += len(ths_rows)
                    raw = json.dumps(ths_rows, ensure_ascii=False, default=str)
                    _write_source_rows(
                        duck, init, plain_code, SOURCE_THS, THS_API_VERSION,
                        ths_rows, raw, counts,
                    )
            if fetched_any:
                counts["matched_stocks"] += 1
            else:
                counts["no_match_stocks"] += 1
            if (i + 1) % 100 == 0:
                logger.info(
                    "进度: %d/%d, 已提交 %d 条, 抓取错误 %d, 写错误 %d",
                    i + 1, len(stock_codes), counts["updated"], counts["fetch_errors"], counts["write_errors"],
                )
        except Exception as e:
            counts["errors"] += 1
            counts["fetch_errors"] += 1
            if counts["errors"] <= 5:
                logger.warning("  %s 失败: %s", plain_code, e)
    return counts


def _register_pending_recompute(sqlite_store: SQLiteStore, stock_codes: list[str], result: dict) -> None:
    """登记 snapshot_recompute_pending（写入在 exclusive_update 持有期间执行）。"""
    try:
        key = "snapshot_recompute_pending"
        existing_rows = sqlite_store.query("SELECT value FROM data_refresh_state WHERE key = ?", [key])
        existing = json.loads(existing_rows[0]["value"]) if existing_rows else []
        pending = sorted(set(str(code) for code in list(existing) + list(stock_codes)))
        sqlite_store.execute(
            "INSERT INTO data_refresh_state (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
            [key, json.dumps(pending, ensure_ascii=False)],
        )
        result["pending_snapshot_recompute"] = len(pending)
    except Exception as error:
        logger.warning("登记 snapshot_recompute_pending 失败: %s", error)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--yes", action="store_true", default=False,
        help="确认写库（缺省/--dry-run = 只读预览；写前 canonical confirm + exclusive_update）",
    )
    parser.add_argument("--dry-run", action="store_true", default=False, help="只读预览，不写库")
    parser.add_argument("--sample", type=int, default=0)
    args = parser.parse_args(argv)
    if args.yes and args.dry_run:
        parser.error("--yes 与 --dry-run 互斥：默认即为只读预览，写库只加 --yes")

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        parser.error(str(error))

    store = DuckDBStore(paths=paths)

    if not args.yes:
        logger.info("模式: DRY RUN 数据库: %s", paths.duckdb_path)
        result = _base_report("dry-run")
        counts = _preview_repair(store, sample=args.sample)
        result.update(counts)
        result["planned_updates"] = counts["fetched_rows"]
        if counts["planned_stocks"]:
            result["status"] = "dry_run_ready"
            result["reason"] = (
                "read-only preview (default/--dry-run): only read queries and source fetches ran; "
                "no schema init, backup, writer lock, transaction or database write; pass --yes to apply"
            )
        else:
            result["status"] = "dry_run_no_candidates"
            result["reason"] = "no dividends rows with NULL announcement_date and non-NULL ex_date; nothing to write"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    logger.info("模式: WRITE 数据库: %s", paths.duckdb_path)
    result = _base_report("write")
    try:
        planned_codes = _collect_candidate_codes(store, sample=args.sample)
    except (DuckDBReadLockedError, DuckDBWriteLockError) as error:
        result["status"] = "aborted_locked"
        result["reason"] = f"database file is busy before the writer lock; nothing written: {error}"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3
    result["preview_stocks"] = len(planned_codes)
    result["planned_stocks"] = len(planned_codes)
    if not planned_codes:
        result["status"] = "no_candidates"
        result["reason"] = (
            "no dividends rows with NULL announcement_date and non-NULL ex_date; "
            "no lock, schema init, backup or write ran"
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if not confirm_destructive(args.yes):
        result["status"] = "aborted_unconfirmed"
        result["reason"] = "destructive write not confirmed by operator; nothing written"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2

    sqlite_store = SQLiteStore(paths=paths)
    init = DataInitializer(duck=store, sqlite=sqlite_store)
    try:
        with exclusive_update(paths.duckdb_path):
            result["schema_init_started"] = True
            init_duckdb_schema(store)
            result["schema_init_ran"] = True
            result["backup_started"] = True
            backup_dir = backup_tables(store, list(BACKUP_TABLES), tag=BACKUP_TAG)
            result["backup_completed"] = True
            result["backup_dir"] = str(backup_dir)
            counts = repair(store, init, planned_codes=planned_codes)
            result.update(counts)
            result["preview_stocks"] = len(planned_codes)
            result["planned_stocks"] = len(planned_codes)
            if counts["updated"] > 0:
                _register_pending_recompute(sqlite_store, planned_codes, result)
            result["remaining_null"] = int(store.read_query(REMAINING_NULL_SQL)[0]["count"])
    except (UpdateLockError, DuckDBWriteLockError, DuckDBReadLockedError) as error:
        result["status"] = "aborted_locked"
        result["reason"] = (
            "another writer holds the database lock; target writes did not complete; "
            f"schema_init_started={result.get('schema_init_started')} schema_init_ran={result.get('schema_init_ran')} "
            f"backup_started={result.get('backup_started')} backup_completed={result.get('backup_completed')} "
            f"applied_rows={result.get('applied_rows')}: {error}"
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3
    except Exception as error:
        result["status"] = "failed"
        result["reason"] = (
            "write path failed before completing; writer lock was released and the exception is re-raised; "
            f"schema_init_started={result.get('schema_init_started')} schema_init_ran={result.get('schema_init_ran')} "
            f"backup_started={result.get('backup_started')} backup_completed={result.get('backup_completed')} "
            f"applied_rows={result.get('applied_rows')} errors={result.get('errors')}: {error}"
        )
        logger.error("写库失败，锁已释放并向上传播异常: %s", error)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise

    applied = result["applied_rows"]
    errors = result["errors"]
    if result["locked_candidates"] == 0:
        result["status"] = "no_candidates_at_lock"
        result["reason"] = (
            f"preview planned {result['planned_stocks']} candidate stock(s), but inside the writer lock "
            "0 still have NULL announcement_date; schema_init_ran=true (DDL may have changed schema) "
            "and backup completed, but no target UPDATE, source fetch or lineage write ran"
        )
    elif applied > 0 and errors == 0:
        result["status"] = "completed"
        result["reason"] = (
            "original per-stock/source UPDATE + lineage committed in one transaction per batch under "
            "exclusive_update after schema init and affected-table backup; updated/applied_rows are the "
            "in-transaction before-minus-after NULL count (never len(fetched rows)); fetched_rows counts source matches"
        )
    elif applied > 0:
        result["status"] = "partial"
        result["reason"] = (
            f"committed {applied} row(s) in per-stock/source transactions while {errors} fetch/write "
            "error(s) were isolated (no whole-batch rollback); only committed rows are counted as updated"
        )
    elif errors > 0:
        result["status"] = "failed"
        result["reason"] = (
            f"{errors} fetch/write error(s) and 0 committed target rows; per-stock isolation kept other "
            "stocks/sources eligible but nothing was applied; no completion is claimed"
        )
    else:
        result["status"] = "no_target_mutation"
        result["reason"] = (
            "no target row changed: either sources matched no current NULL row or fetched rows were "
            "already filled before their transaction; no completion is claimed"
        )
    logger.info(
        "完成: updated=%d, applied_rows=%d, fetched_rows=%d, attempted_rows=%d, "
        "no_match=%d, errors=%d (fetch=%d write=%d)",
        result["updated"], result["applied_rows"], result["fetched_rows"], result["attempted_rows"],
        result["no_match_stocks"], result["errors"], result["fetch_errors"], result["write_errors"],
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
