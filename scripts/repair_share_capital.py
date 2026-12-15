"""Repair total_shares / circ_shares for stocks currently at zero.

The AKShare adapter previously skipped share-capital columns for SSE stocks
(主板A股, 科创板). After the adapter fix, this script re-fetches listing info
for zero-share-capital stocks only, preserving existing metadata that is already
correct.

Write protection (2026-12-15, task-182)
--------------------------------------
- Default (no --yes) and --dry-run are read-only plan: read stock_meta targets,
  fetch the same listing data and report planned patches/written=0. No schema
  init, backup, writer lock, transaction or database write runs.
- --yes is the only write switch (literal store_true, default False).
  --yes together with --dry-run is an explicit conflict (argparse error, exit 2).
- The write path requires canonical confirm_destructive, then runs
  init_duckdb_schema, backup_tables(stock_meta) before the original UPDATE, all
  inside one exclusive_update(paths.duckdb_path) and one transaction.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import akshare as ak  # noqa: E402
import pandas as pd  # noqa: E402

from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    PathIsolationError,
    require_formal_maintenance_paths,
)
from app.core.storage.schema import init_duckdb_schema  # noqa: E402
from app.core.storage.update_lock import UpdateLockError, exclusive_update  # noqa: E402
from scripts._maintenance_safety import backup_tables, confirm_destructive  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

RATE_LIMIT = 0.5
TARGET_SQL = """SELECT stock_code, exchange, total_shares, circ_shares FROM stock_meta
           WHERE is_listed IS TRUE AND (total_shares IS NULL OR total_shares = 0 OR circ_shares IS NULL OR circ_shares = 0)
           ORDER BY stock_code"""
REMAINING_SQL = (
    "SELECT COUNT(*) AS count FROM stock_meta WHERE is_listed IS TRUE AND "
    "(total_shares IS NULL OR total_shares = 0 OR circ_shares IS NULL OR circ_shares = 0)"
)
PATCH_SQL = """UPDATE stock_meta SET
                   total_shares = COALESCE(NULLIF(share_patch.total_shares, NULL), stock_meta.total_shares),
                   circ_shares = COALESCE(NULLIF(share_patch.circ_shares, NULL), stock_meta.circ_shares)
                   FROM share_patch
                   WHERE stock_meta.stock_code = share_patch.stock_code
                     AND (stock_meta.total_shares IS NULL OR stock_meta.total_shares = 0
                       OR stock_meta.circ_shares IS NULL OR stock_meta.circ_shares = 0)"""


def _strip_code(code: str) -> str:
    return code.strip().zfill(6)


def _share_count(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if pd.isna(value):
            return None
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def _fetch_sse_shares() -> dict[str, dict[str, float | None]]:
    """SSE exchange lists do not include share capital via AKShare.

    stock_info_sh_name_code returns only 证券代码/简称/全称/上市日期
    for both 主板A股 and 科创板. Per-stock API calls would require 0.5s
    each for ~2,310 stocks and are deferred to a later targeted repair.
    """
    logger.warning("SSE 交易所清单不含总股本/流通股本，需逐股票 API 或授权批量源")
    return {}


def _fetch_szse_bse_shares() -> dict[str, dict[str, float | None]]:
    """SZSE and BSE stocks already have shares; re-fetch only if data is needed."""
    result: dict[str, dict[str, float | None]] = {}

    try:
        time.sleep(RATE_LIMIT)
        df = ak.stock_info_sz_name_code(symbol="A股列表")
        if df is not None and len(df) > 0:
            for _, row in df.iterrows():
                code = _strip_code(str(row.get("A股代码", "")).strip()).zfill(6)
                if not code:
                    continue
                result[code] = {
                    "total_shares": _share_count(row.get("A股总股本")),
                    "circ_shares": _share_count(row.get("A股流通股本")),
                }
    except Exception as error:
        logger.warning("SZSE share fetch failed: %s", error)

    try:
        time.sleep(RATE_LIMIT)
        df = ak.stock_info_bj_name_code()
        if df is not None and len(df) > 0:
            for _, row in df.iterrows():
                code = _strip_code(str(row.get("证券代码", "")).strip()).zfill(6)
                if not code:
                    continue
                existing = result.get(code, {})
                existing["total_shares"] = _share_count(row.get("总股本"))
                existing["circ_shares"] = _share_count(row.get("流通股本"))
                result[code] = existing
    except Exception as error:
        logger.warning("BSE share fetch failed: %s", error)

    return result


def _collect_targets(duck: DuckDBStore) -> list[dict]:
    return duck.read_query(TARGET_SQL)


def _fetch_patches(targets: list[dict]) -> tuple[list[tuple[str, float | None, float | None]], dict]:
    """Fetch listing share data and build the original (code,total,circ) patch list."""
    sse_shares = _fetch_sse_shares()
    logger.info("SSE 股本来源: %d stocks with share data", len(sse_shares))

    szse_bse_shares = _fetch_szse_bse_shares()
    logger.info("SZSE/BSE 股本来源: %d stocks with share data", len(szse_bse_shares))

    all_shares = {**szse_bse_shares, **sse_shares}

    patches = []
    for row in targets:
        code = row["stock_code"]
        shares = all_shares.get(code)
        if shares is None:
            continue
        total = shares.get("total_shares")
        circ = shares.get("circ_shares")
        if total is None and circ is None:
            continue
        if (total is not None and total > 0 and (row["total_shares"] is None or row["total_shares"] == 0)) or \
           (circ is not None and circ > 0 and (row["circ_shares"] is None or row["circ_shares"] == 0)):
            patches.append((code, total, circ))
    info = {
        "sse_source": len(sse_shares),
        "szse_bse_source": len(szse_bse_shares),
        "total_targets": len({row["stock_code"] for row in targets}),
    }
    return patches, info


def _apply_repairs(duck: DuckDBStore, patches: list[tuple[str, float | None, float | None]]) -> int:
    """Original single-transaction patch write (caller holds writer lock)."""
    with duck.transaction() as conn:
        conn.execute("CREATE TEMP TABLE share_patch (stock_code VARCHAR, total_shares DOUBLE, circ_shares DOUBLE)")
        conn.executemany("INSERT INTO share_patch VALUES (?, ?, ?)", patches)
        conn.execute(PATCH_SQL)
        conn.execute("DROP TABLE share_patch")
    return len(patches)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--yes", action="store_true", default=False, help="确认写库（缺省 = dry-run）")
    parser.add_argument("--dry-run", action="store_true", default=False, help="只读预览，不写库")
    args = parser.parse_args(argv)
    if args.yes and args.dry_run:
        parser.error("--yes 与 --dry-run 互斥：默认即为 dry-run，写库只加 --yes")

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        parser.error(str(error))

    store = DuckDBStore(paths=paths)
    targets = _collect_targets(store)
    logger.info("目标股票: %d (总股本或流通股本缺失/为零)", len({row["stock_code"] for row in targets}))
    if not targets:
        result = {
            "mode": "write" if args.yes else "dry-run",
            "yes": bool(args.yes),
            "planned": 0,
            "written": 0,
            "updated": 0,
            "total_targets": 0,
            "sse_source": 0,
            "szse_bse_source": 0,
            "status": "no_candidates",
            "message": "no zero-share-capital stocks found",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    patches, info = _fetch_patches(targets)
    planned = len(patches)
    if not args.yes:
        result = {
            "mode": "dry-run",
            "yes": False,
            "planned": planned,
            "written": 0,
            "updated": 0,
            **info,
            "status": "dry_run_ready" if planned else "dry_run_no_candidates",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        logger.info("完成: dry-run planned=%d, written=0", planned)
        return 0

    if not patches:
        result = {
            "mode": "write",
            "yes": True,
            "planned": 0,
            "written": 0,
            "updated": 0,
            **info,
            "status": "no_candidates",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        logger.info("完成: updated=0, 没有可应用补丁")
        return 0

    if not confirm_destructive(args.yes):
        result = {
            "mode": "write",
            "yes": True,
            "planned": planned,
            "written": 0,
            "updated": 0,
            **info,
            "status": "aborted_unconfirmed",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2

    try:
        with exclusive_update(paths.duckdb_path):
            init_duckdb_schema(store)
            backup_tables(store, ["stock_meta"], tag="repair-share-capital")
            updated = _apply_repairs(store, patches)
            remaining = store.read_query(REMAINING_SQL)[0]["count"]
    except UpdateLockError as error:
        logger.error("检测到其他写者持锁，拒绝并发写入: %s", error)
        return 3

    result = {
        "mode": "write",
        "yes": True,
        "planned": planned,
        "written": updated,
        "updated": updated,
        "remaining_zero": remaining,
        **info,
        "status": "completed",
    }
    logger.info("完成: updated=%d, remaining_zero=%d", updated, remaining)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())