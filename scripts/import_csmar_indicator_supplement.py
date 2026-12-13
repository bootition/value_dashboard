"""导入 CSMAR 指标补充域（v33 起）—— 通用配置驱动。

背景
----
「榨干数据包」的收尾批次：把 CSMAR 里**还有价值、但此前未接入**的指标表导入独立域。
每个域在 SCHEMA 里预定义了可读列名；本脚本按 SPECS 配置逐一导入。

配置驱动：新增一张表只需在 SPECS 里加一条（表名 / .dta 相对路径 / 字段映射），
不需要改流程代码。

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

域纪律
------
这些域**不进筛选界面**：数据截止 2025-03-31，且部分字段与自算指标语义重叠
（同概念两套口径若同时出现在字段选择器里，会制造伪选择）。
定位是**交叉核验与专项研究**。

用法
----
    python scripts/import_csmar_indicator_supplement.py            # dry-run
    python scripts/import_csmar_indicator_supplement.py --yes
    python scripts/import_csmar_indicator_supplement.py --yes --only csmar_risk_factors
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
ADAPTER_VERSION = "csmar-c17-supplement"

# ─── 配置：新增表只需加一条 ────────────────────────────────────────
SPECS: list[dict] = [
    {
        "table": "csmar_disclosure_metrics",
        "file": "披露财务指标/FI_T2.dta",
        "map": {
            "F020101": "non_recurring_gain_loss",
            "F020103": "roe_weighted",
            "F020104": "roe_weighted_deducted",
            "F020105": "eps_deducted_basic",
            "F020106": "ocf_per_share_disclosed",
            "F020107": "bps_parent_disclosed",
            "F020108": "eps_basic",
            "F020109": "eps_diluted",
        },
    },
    {
        "table": "csmar_risk_factors",
        "file": "财务指标/BDT_FinIndex.dta",
        "map": {
            "FinancialLiability": "financial_liability",
            "OperatingLiability": "operating_liability",
            "BookToMarketRatio": "book_to_market_bdt",
            "ManagementExpenseRate": "admin_expense_rate",
            "TangibleAssetRatio": "tangible_asset_ratio",
            "WorkingCapitalTurnover": "working_capital_turnover",
            "CashEquivalentsTurnover": "cash_equivalents_turnover",
            "OperatingRevenueGrowth": "revenue_growth_bdt",
            "NonDebtTaxShield": "non_debt_tax_shield",
            "IncomeTaxTate": "effective_tax_rate",   # CSMAR 字段名拼写即 "Tate"
            "ProfitsVolatility": "profits_volatility_3y",
            "CashFlowVolatility": "cashflow_volatility_3y",
            "InterestCoverageRatio": "interest_coverage_ratio",
            "TaxBearing": "tax_bearing",
            "BankLoanRatio": "bank_loan_ratio",
            "ShortLoanDependence": "short_loan_dependence",
            "ShareholdersOccupy": "shareholders_occupy",
        },
    },
]

#: 只允许写这些计划内的表名（--only 也只能收窄到这里）。
KNOWN_TABLES = frozenset(spec["table"] for spec in SPECS)


def _load(spec: dict) -> tuple[pd.DataFrame, str]:
    path = PACKAGE_DIR / spec["file"]
    if not path.exists():
        raise FileNotFoundError(f"找不到 CSMAR 源文件: {path}")
    cols = ["Stkcd", "Accper", *spec["map"]]
    df = pd.read_stata(path, columns=cols, convert_categoricals=False)
    df["stock_code"] = df["Stkcd"].astype(str).str.strip().str.replace(r"[.]0$", "", regex=True).str.zfill(6)
    df["report_date"] = pd.to_datetime(df["Accper"], errors="coerce").dt.date
    df = df.dropna(subset=["report_date"])
    df = df.rename(columns=spec["map"])
    for col in spec["map"].values():
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=list(spec["map"].values()), how="all")
    df = df.drop_duplicates(subset=["stock_code", "report_date"], keep="last")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    logger.info("%s: %d 行 / %d 只 / %s ~ %s",
                spec["table"], len(df), df["stock_code"].nunique(),
                df["report_date"].min(), df["report_date"].max())
    return df, digest


def _prepare(spec: dict) -> csmar_atomic.TablePlan:
    """读源文件 → 共享核心认的唯一计划形状（表名 / 字段 / 数据 / digest）。"""
    df, digest = _load(spec)
    return csmar_atomic.TablePlan(
        table=spec["table"], fields=tuple(spec["map"].values()), frame=df, digest=digest
    )


def _dry_run(plans: list[csmar_atomic.TablePlan]) -> dict:
    planned = {}
    for plan in plans:
        entry = csmar_atomic.plan_preview(plan)
        coverage = {column: int(plan.frame[column].notna().sum()) for column in plan.fields}
        entry["non_null"] = coverage
        planned[plan.table] = entry
        logger.info("[DRY RUN] %s 计划写入 %d 行 / %d 列，各列非空: %s",
                    plan.table, entry["rows"], entry["columns"],
                    json.dumps(coverage, ensure_ascii=False))
    logger.info("[DRY RUN] 共 %d 张表；未连接数据库、未执行任何 DDL/DML", len(planned))
    return planned


def main() -> None:
    ap = argparse.ArgumentParser(description="导入 CSMAR 指标补充域")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--only", default="", help="只导入指定表名，逗号分隔")
    args = ap.parse_args()

    wanted = {t.strip() for t in args.only.split(",") if t.strip()} or None
    if wanted is not None:
        unknown = sorted(wanted - KNOWN_TABLES)
        if unknown:
            logger.error("--only 含计划外表名（拒绝执行）: %s", unknown)
            raise SystemExit(2)
    specs = [s for s in SPECS if wanted is None or s["table"] in wanted]
    if not specs:
        logger.error("没有匹配的配置：%s", args.only)
        raise SystemExit(2)

    prepared = [_prepare(spec) for spec in specs]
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
    backup = PROJECT_ROOT / ".planning" / f"maintenance-backup-csmar-ind-{datetime.now():%Y%m%d_%H%M%S}"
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
        "task": "导入 CSMAR 指标补充域",
        "executed_at": datetime.now(UTC).isoformat(),
        "tables": summary, "backup_dir": str(backup), "batch_id": batch_id,
    }
    ev_dir = PROJECT_ROOT / ".planning" / "2026-09-17-datapackage-research" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_path = ev_dir / f"r12_csmar_supplement_{datetime.now():%Y%m%d_%H%M%S}.json"
    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8")
    logger.info("写库完成 %s；备份: %s；证据: %s", summary, backup, ev_path)


if __name__ == "__main__":
    main()
