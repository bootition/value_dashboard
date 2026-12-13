"""全量导入 CSMAR 剩余指标表（v34）。

「榨干数据包」的完整性收口：把 ``TABLE_FILES`` 登记的 CSMAR 指标表**整表导入**。
计划范围与 ``--only`` 白名单都只从这一张 map 派生，不写死表数/字段数 ——
表会随 schema 裁决增删（如杠杆表 csmar_fi_t7 已随 DDL 删除），硬数字必然过期。
列名保留 CSMAR 原始代码，中文名见数据包内的字段字典。

设计：**从 .dta 文件的实际列推导字段**（减去维度列），不维护字段清单 ——
避免「代码里的清单」与「真实文件」漂移。

域纪律：不进筛选界面（数据截止 2025Q1，且与自算指标大量重叠）。

写库纪律（2026-12-13，reports/211 I3c）
------------------------------------
- 默认 dry-run 只读源文件与计划：不构造 DuckDBStore、不执行 init_duckdb_schema，
  dry-run 永远不产生任何 DDL/DML；
- --yes 才写库：exclusive_update 内先做 schema 初始化与冷库视图护栏，然后交给
  ``app/core/storage/csmar_atomic.execute_atomic_write``（唯一实现）：备份
  （可读校验 + 行数 == 写前）与所有表的 DELETE/INSERT/fetch_batch 都在同一个
  duck.transaction() 里 —— 多表时后面的表失败，前面的表一起回滚；
- 写入前后按事实校验：after_total == before_total - before_source + len(data)，
  fetch_batch 回读的 row_count/source 必须等于实际写入值；
- 删除只删 source='csmar'，其他来源行必须原样保留；
- 空表 / 空 report_date / 重复主键 / 目标表缺列 / 计划外表名一律在 DELETE 前拒绝。

用法:
    python scripts/import_csmar_tables_full.py            # dry-run
    python scripts/import_csmar_tables_full.py --yes
    python scripts/import_csmar_tables_full.py --yes --only csmar_fi_t9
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
ADAPTER_VERSION = "csmar-c17-full"
DIM_COLUMNS = {
    "Stkcd", "ShortName", "Accper", "Typrep", "IfCorrect", "DeclareDate", "Source",
    "Indcd", "Indnme", "Indcd1", "Indnme1", "StateType", "IndustryCode", "IndustryName",
    "IndustryCode1", "IndustryName1", "Annodt", "Symbol", "EndDate",
}

# 表名 → .dta 相对路径。新增登记前必须校验当前目标表及源字段口径。
TABLE_FILES: dict[str, str] = {
    "csmar_fi_t1": "偿债能力/FI_T1.dta",
    "csmar_fi_t8": "发展能力/FI_T8.dta",
    "csmar_fi_t9": "每股指标/FI_T9.dta",
    "csmar_fi_t3": "比率结构/FI_T3.dta",
    "csmar_fi_t6": "现金流分析/FI_T6.dta",
    "csmar_fi_t5": "盈利能力/FI_T5.dta",
    "csmar_fi_t10": "相对价值指标/FI_T10.dta",
    "csmar_fi_t4": "经营能力/FI_T4.dta",
    "csmar_fi_t11": "股利分配/FI_T11.dta",
    "csmar_far_finidx": "财务指标文件(年度)/FAR_Finidx.dta",
}

# 注：csmar_fi_t7（风险水平/杠杆）已连同 DDL 从 schema 删除（杠杆本项目自算），
# 不得再登记 —— 它已不在 current schema 里，默认全量计划会因此必然失败。

#: 只允许写这些计划内的表名（--only 也只能收窄到这里）。
KNOWN_TABLES = frozenset(TABLE_FILES)


def _load(table: str, relative: str) -> tuple[pd.DataFrame, list[str], str]:
    path = PACKAGE_DIR / relative
    if not path.exists():
        raise FileNotFoundError(f"找不到 CSMAR 源文件: {path}")
    df = pd.read_stata(path, convert_categoricals=False)
    fields = [c for c in df.columns if c not in DIM_COLUMNS]
    df["stock_code"] = df["Stkcd"].astype(str).str.strip().str.replace(r"[.]0$", "", regex=True).str.zfill(6)
    df["report_date"] = pd.to_datetime(df["Accper"], errors="coerce").dt.date
    df = df.dropna(subset=["report_date"])
    for col in fields:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.drop_duplicates(subset=["stock_code", "report_date"], keep="last")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    logger.info("%s: %d 行 / %d 只 / %d 列 / %s ~ %s", table, len(df),
                df["stock_code"].nunique(), len(fields),
                df["report_date"].min(), df["report_date"].max())
    return df, fields, digest


def _prepare(table: str) -> csmar_atomic.TablePlan:
    """读源文件 → 共享核心认的唯一计划形状（表名 / 字段 / 数据 / digest）。"""
    df, fields, digest = _load(table, TABLE_FILES[table])
    return csmar_atomic.TablePlan(
        table=table, fields=tuple(fields), frame=df, digest=digest
    )


def _dry_run(plans: list[csmar_atomic.TablePlan]) -> dict:
    planned = {}
    for plan in plans:
        entry = csmar_atomic.plan_preview(plan)
        planned[plan.table] = entry
        logger.info("[DRY RUN] %s 计划写入 %d 行 / %d 列 / %d 只", plan.table,
                    entry["rows"], entry["columns"], entry["stocks"])
    logger.info("[DRY RUN] 共 %d 张表 / %d 列；未连接数据库、未执行任何 DDL/DML",
                len(planned), sum(len(plan.fields) for plan in plans))
    return planned


def main() -> None:
    ap = argparse.ArgumentParser(description="全量导入 CSMAR 剩余指标表")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--only", default="", help="只导入指定表名，逗号分隔")
    args = ap.parse_args()

    wanted = {t.strip() for t in args.only.split(",") if t.strip()} or None
    if wanted is not None:
        unknown = sorted(wanted - KNOWN_TABLES)
        if unknown:
            logger.error("--only 含计划外表名（拒绝执行）: %s", unknown)
            raise SystemExit(2)
    items = [(t, f) for t, f in TABLE_FILES.items() if wanted is None or t in wanted]
    if not items:
        logger.error("没有匹配的表：%s", args.only)
        raise SystemExit(2)

    prepared = [_prepare(table) for table, _ in items]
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
    backup = PROJECT_ROOT / ".planning" / f"maintenance-backup-csmar-full-{datetime.now():%Y%m%d_%H%M%S}"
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

    evidence = {
        "task": "全量导入 CSMAR 剩余指标表",
        "executed_at": datetime.now(UTC).isoformat(),
        "tables": summary,
        "total_columns": sum(item["columns"] for item in summary.values()),
        "backup_dir": str(backup), "batch_id": batch_id,
    }
    ev_dir = PROJECT_ROOT / ".planning" / "2026-09-17-datapackage-research" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_path = ev_dir / f"r13_csmar_full_{datetime.now():%Y%m%d_%H%M%S}.json"
    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8")
    logger.info("写库完成 %d 张表；备份: %s；证据: %s", len(summary), backup, ev_path)


if __name__ == "__main__":
    main()
