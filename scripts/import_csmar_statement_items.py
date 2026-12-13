"""导入 CSMAR 三表剩余科目 + 金融专用科目全量（v35，最后一格）。

背景与边界
----------
四个域：csmar_balance_items / csmar_income_items / csmar_cashflow_items 是三张报表
里本项目未映射的科目；csmar_financial_items 是金融专用科目全量（跨三张报表按
(股票, 报告期) 横向合并，只取各文件真实存在的列）。列名保留 CSMAR 代码。
域纪律：归档与专项研究用，不进筛选界面。

写库纪律（2026-12-13，reports/211 I3c）
------------------------------------
- 默认 dry-run 只读源文件与计划：不构造 DuckDBStore、不执行 init_duckdb_schema；
- --yes 才写库：exclusive_update 内做 schema 初始化与冷库视图护栏，然后交给
  ``app/core/storage/csmar_atomic.execute_atomic_write``（唯一实现）：备份
  （可读校验 + 行数 == 写前）与所有表的 DELETE/INSERT/fetch_batch 都在同一个
  duck.transaction() 里 —— 多表时后面的表失败，前面的表一起回滚；
- 写前后按事实校验 after_total == before_total - before_source + len(data)，
  fetch_batch 回读值必须等于实际写入；删除只删 source=csmar；
- 空表 / 空 report_date / 重复主键 / 目标表缺列 / 计划外表名一律在 DELETE 前拒绝。

用法:
    python scripts/import_csmar_statement_items.py            # dry-run
    python scripts/import_csmar_statement_items.py --yes
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd  # noqa: E402

from app.core.storage import csmar_atomic  # noqa: E402
from app.core.storage.cold_archive_guard import guard_writable_or_exit  # noqa: E402
from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    PathIsolationError,
    require_formal_maintenance_paths,
)
from app.core.storage.schema import init_duckdb_schema  # noqa: E402
from app.core.storage.update_lock import any_write_lock_active, exclusive_update  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger(__name__)

PACKAGE_DIR = PROJECT_ROOT / "额外资料" / "C17 a股上市公司财务数据合集（90-25年）" / "原始数据（dta格式）"
SOURCE = "csmar"
ADAPTER_VERSION = "csmar-c17-stmt-items"

# 表 → [(dta 文件名, 所在目录), ...]（多来源的表按 key 横向合并）
TABLE_SOURCES: dict[str, list[list[str]]] = {"csmar_balance_items": [["FS_Combas.dta", "资产负债表"]], "csmar_income_items": [["FS_Comins.dta", "利润表"]], "csmar_cashflow_items": [["FS_Comscfd.dta", "现金流量表(直接法)"]], "csmar_financial_items": [["FS_Combas.dta", "资产负债表"], ["FS_Comins.dta", "利润表"], ["FS_Comscfd.dta", "现金流量表(直接法)"]]}

# 表 → 目标列（CSMAR 代码）
TABLE_FIELDS: dict[str, list[str]] = {"csmar_balance_items": ["A001109000", "A001127000", "A001119000", "A001120000", "A001123101", "A001129000", "A001124000", "A001125000", "A001226000", "A001202000", "A001227000", "A001203000", "A001204000", "A001228000", "A001229000", "A001206000", "A001207000", "A001211000", "A001214000", "A001215000", "A001216000", "A001217000", "A001218201", "A001219000", "A001219101", "A001221000", "A001223000", "A002105000", "A002114000", "A002115000", "A002120000", "A002129000", "A002125000", "A002126000", "A002127000", "A002204000", "A002212000", "A002205000", "A002206000", "A002207000", "A002208000", "A002209000", "A002210000", "A003112000", "A003112101", "A003112201", "A003112301", "A003102101", "A003106000", "A003107000", "A003111000"], "csmar_income_items": ["Bbd1102000", "Bbd1102101", "Bbd1102203", "B001305000", "B001302101", "B001302201", "B001303000", "B001306000", "B001308000", "B001304000", "B001400101", "B001500101", "B001500201", "B002200000", "B002300000", "B002000401", "B002000501", "B002000301", "B005000000", "B005000101", "B005000102", "B006000000", "B006000101", "B006000103", "B006000102"], "csmar_cashflow_items": ["C002001000", "C002002000", "C002003000", "C002004000", "C002005000", "C002100000", "C002006000", "C002007000", "C002009000", "C002010000", "C002200000", "C003008000", "C003001000", "C003001101", "C003003000", "C003002000", "C003004000", "C003100000", "C003005000", "C003006000", "C003006101", "C003007000", "C003200000", "C007000000"], "csmar_financial_items": ["A0D2130000", "A0F1132000", "A0F1133000", "A0F1224000", "A0F1232000", "A0F1233000", "A0F2210000", "A0F3108000", "A0F3109000", "A0b1103000", "A0b1104000", "A0b1105000", "A0b1201000", "A0b2102000", "A0b2103000", "A0b2103101", "A0b2103201", "A0d1101101", "A0d1102000", "A0d1102101", "A0d1126000", "A0d1218101", "A0d2101101", "A0d2122000", "A0d2123000", "A0d2202000", "A0f1106000", "A0f1108000", "A0f1122000", "A0f1300000", "A0f2104000", "A0f2106000", "A0f2110000", "A0f2300000", "A0f3104000", "A0i1113000", "A0i1114000", "A0i1115000", "A0i1116000", "A0i1116101", "A0i1116201", "A0i1116301", "A0i1116401", "A0i1209000", "A0i1210000", "A0i1224000", "A0i1225000", "A0i2111000", "A0i2116000", "A0i2117000", "A0i2118000", "A0i2119000", "A0i2119101", "A0i2119201", "A0i2119301", "A0i2119401", "A0i2121000", "A0i2124000", "B0I1214000", "B0d1104000", "B0d1104101", "B0d1104201", "B0d1104301", "B0d1104401", "B0d1104501", "B0f1105000", "B0f1208000", "B0f1213000", "B0i1103000", "B0i1103101", "B0i1103111", "B0i1103203", "B0i1103303", "B0i1202000", "B0i1203000", "B0i1203101", "B0i1203203", "B0i1204000", "B0i1204101", "B0i1204203", "B0i1205000", "B0i1206000", "B0i1208103", "C0F1023000", "C0F1024000", "C0F1025000", "C0F1026000", "C0F1027000", "C0F1028000", "C0F1029000", "C0F1030000", "C0F1031000", "C0F1032000", "C0b1002000", "C0b1003000", "C0b1004000", "C0b1015000", "C0b1016000", "C0d1008000", "C0d1010000", "C0d1011000", "C0f1009000", "C0f1018000", "C0i1005000", "C0i1006000", "C0i1007000", "C0i1017000", "C0i1019000", "C0i2008000"]}


KNOWN_TABLES = frozenset(TABLE_SOURCES)


def _read(relative: str, folder: str, fields: list[str]) -> pd.DataFrame | None:
    path = PACKAGE_DIR / folder / relative
    if not path.exists():
        raise FileNotFoundError(f"找不到 CSMAR 源文件: {path}")
    # 只请求该文件**实际存在**的列（金融专用列横跨三张表，各自只有一部分）
    with pd.read_stata(path, chunksize=1, convert_categoricals=False) as reader:
        available = set(reader.variable_labels().keys())
    present = [f for f in fields if f in available]
    if not present:
        return None
    df = pd.read_stata(path, columns=["Stkcd", "Accper", *present], convert_categoricals=False)
    df["stock_code"] = df["Stkcd"].astype(str).str.strip().str.replace(r"[.]0$", "", regex=True).str.zfill(6)
    df["report_date"] = pd.to_datetime(df["Accper"], errors="coerce").dt.date
    df = df.dropna(subset=["report_date"])
    for col in present:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.drop_duplicates(subset=["stock_code", "report_date"], keep="last")


def _prepare(table: str) -> csmar_atomic.TablePlan:
    """读源文件 → 共享核心认的唯一计划形状（表名 / 字段 / 数据 / digest）。"""
    fields = TABLE_FIELDS[table]
    merged = None
    digest = hashlib.sha256()
    for relative, folder in TABLE_SOURCES[table]:
        digest.update((PACKAGE_DIR / folder / relative).read_bytes())
        part = _read(relative, folder, fields)
        if part is None:
            continue
        merged = part if merged is None else merged.merge(
            part, on=["stock_code", "report_date"], how="outer"
        )
    if merged is None:
        raise ValueError(f"{table}: 三张源文件都没有可读的目标列，拒绝导入空表")
    keep = [c for c in fields if c in merged.columns]
    merged = merged.dropna(subset=keep, how="all")
    logger.info("%s: %d 行 / %d 只 / %d 列 / %s ~ %s", table, len(merged),
                merged["stock_code"].nunique(), len(keep),
                merged["report_date"].min(), merged["report_date"].max())
    return csmar_atomic.TablePlan(
        table=table, fields=tuple(keep), frame=merged, digest=digest.hexdigest()
    )


def _dry_run(plans: list[csmar_atomic.TablePlan]) -> dict:
    planned = {}
    for plan in plans:
        entry = csmar_atomic.plan_preview(plan)
        planned[plan.table] = entry
        logger.info("[DRY RUN] %s 计划写入 %d 行 / %d 列 / %d 只", plan.table,
                    entry["rows"], entry["columns"], entry["stocks"])
    logger.info("[DRY RUN] 共 %d 张表；未连接数据库、未执行任何 DDL/DML", len(planned))
    return planned


def main() -> None:
    ap = argparse.ArgumentParser(description="导入 CSMAR 三表剩余科目与金融专用科目全量")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    prepared = [_prepare(table) for table in TABLE_SOURCES]
    if not args.yes:
        _dry_run(prepared)
        return

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        ap.error(str(error))
    if any_write_lock_active(paths.duckdb_path):
        logger.error("检测到写锁生效，拒绝并发写入。")
        raise SystemExit(3)

    duck = DuckDBStore(paths=paths)
    backup = PROJECT_ROOT / ".planning" / f"maintenance-backup-csmar-stmt-{datetime.now():%Y%m%d_%H%M%S}"
    fetched_at = datetime.now(UTC).replace(tzinfo=None)
    batch_id = uuid.uuid4().hex

    with exclusive_update(paths.duckdb_path):
        init_duckdb_schema(duck)
        guard_writable_or_exit(duck, [plan.table for plan in prepared], logger=logger)
        summary = csmar_atomic.execute_atomic_write(
            duck,
            prepared,
            known_tables=KNOWN_TABLES,
            backup_root=backup,
            fetched_at=fetched_at,
            batch_id=batch_id,
            adapter_version=ADAPTER_VERSION,
            log=logger,
        )

    evidence = {"task": "导入 CSMAR 三表剩余科目与金融专用科目全量",
                "executed_at": datetime.now(UTC).isoformat(),
                "tables": summary, "backup_dir": str(backup), "batch_id": batch_id}
    ev_dir = PROJECT_ROOT / ".planning" / "2026-09-17-datapackage-research" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_path = ev_dir / f"r14_csmar_stmt_{datetime.now():%Y%m%d_%H%M%S}.json"
    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8")
    logger.info("写库完成 %s；备份: %s；证据: %s", summary, backup, ev_path)


if __name__ == "__main__":
    main()
