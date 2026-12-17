"""把 announcement_registry 的 2026Q3 正期报告公告日回填进 financial_report_dates。

背景
----
`financial_report_dates` 只到 2026-06-30（csmar 2024 年报存档 + eastmoney_f10
全期 369,648 行，2026-09-20 导入）；2026-09-30 三张主表已有 5,580 只，但该表
0 行 → `point_in_time.latest_visible_period` 看不到最新一季。详见
`app/core/financial_report_dates.py` 模块文档的口径。

本脚本做什么
------------
1. 只读 `announcement_registry`（SQLite）的公告标题与 UTC `announcement_time`；
2. 只认「第三季度报告 / 三季度报告」正文：排除摘要、更正、修订、英文、H股/
   港股公告/境外/同步披露、业绩预告/说明、预约/预计、取消、补充、提示、更新版；
3. 按北京时间自然日归日（CNINFO 的 16:00:00+00:00 = 北京次日 00:00——**不能**
   用 UTC 日期）；同一股票取最早一天；同日重复取 announcement_id 最小；
   多个**不同**日期 → ambiguous 不回填；带他家公司全称的报告剔掉；
4. 只回填三表（income/balance/cash）在 report_date 齐全的股票池；
5. 新 source=`cninfo_announcement_registry`，不覆盖 csmar / eastmoney_f10；
6. 默认 **dry-run**；`--yes` 才做 备份 → 持锁 → 单事务 upsert → 写后读数。

用法
----
    # 先看计划（只读，不写库）——默认 --report-date 2026-09-30
    uv run --locked python scripts/backfill_financial_report_dates.py

    # 写库（必须先设置 formal profile；见 docs/runbooks 的维护命令约定）
    uv run --locked python scripts/backfill_financial_report_dates.py --yes

    # 把完整摘要 + 逐行计划写 JSON（供审计）
    uv run --locked python scripts/backfill_financial_report_dates.py --json-out ...
    uv run --locked python scripts/backfill_financial_report_dates.py --yes --json-out ...

需要环境变量（与 scripts/backfill_insurance_contract_liability.py 相同）：
``VD_ENV=formal``、``VD_FORMAL_ACK=confirmed``、``VD_DUCKDB_PATH``、``VD_SQLITE_PATH``。
脚本不调用 update / flow / schema，不抓网络，不读预计披露日或 fetched_at。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.financial_report_dates import (  # noqa: E402
    BACKFILL_SOURCE,
    DEFAULT_REPORT_DATE,
    ReportDatePlan,
    apply_report_date_plan,
    plan_report_date_backfill,
    report_date_coverage,
    summarize_plan,
)
from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    PathIsolationError,
    require_formal_maintenance_paths,
)
from app.core.storage.sqlite_store import SQLiteStore  # noqa: E402
from app.core.storage.update_lock import (  # noqa: E402
    UpdateLockError,
    exclusive_update,
)
from scripts._maintenance_safety import backup_tables, confirm_destructive  # noqa: E402

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"
)
logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "从 announcement_registry 回填 financial_report_dates 的定期报告首次公告日 "
            "（默认 dry-run；--yes 才写库）"
        )
    )
    parser.add_argument(
        "--report-date",
        default=DEFAULT_REPORT_DATE.isoformat(),
        help="报告期（季末），默认 2026-09-30",
    )
    parser.add_argument(
        "--source",
        default=BACKFILL_SOURCE,
        help=f"financial_report_dates.source 标签，默认 {BACKFILL_SOURCE}",
    )
    parser.add_argument("--yes", action="store_true", help="确认写库（默认 dry-run）")
    parser.add_argument("--no-backup", action="store_true", help="写前不备份（不推荐）")
    parser.add_argument("--json-out", default="", help="把计划/结果摘要写入这个 JSON 文件")
    return parser


def _print_plan(plan: ReportDatePlan) -> None:
    s = summarize_plan(plan)
    reg = s["registry"]
    logger.info("==== 公告日回填计划 report_date=%s source=%s ====", s["report_date"], s["source"])
    logger.info(
        "registry 全表 %d 行 → 报告期标题候选 %d 行 → 标题规则排除 %d → 他家公司报告剔除 %d → "
        "合格 %d 行 / %d 只",
        reg["total_rows"],
        reg["period_title_rows"],
        sum(reg["excluded_by_token"].values()) + reg["skipped_no_time"] + reg["skipped_outside_window"],
        reg["dropped_other_company"],
        reg["eligible_rows"],
        reg["eligible_stocks"],
    )
    if reg["excluded_by_token"]:
        logger.info(
            "  排除原因：%s",
            "，".join(f"{k}×{v}" for k, v in reg["excluded_by_token"].items()),
        )
    if reg["skipped_no_time"] or reg["skipped_outside_window"]:
        logger.info(
            "  无公告时间 %d；超时间窗 %d",
            reg["skipped_no_time"],
            reg["skipped_outside_window"],
        )
    for item in reg["dropped_other_company_examples"]:
        logger.info("    - %s %s %s | %s", item["stock_code"], item["announcement_id"],
                    item["announce_date"], item["title"])
    logger.info(
        "  目标池（三表齐全）%d 只 → 匹配 %d（%.2f%%）：待插 %d、待更新 %d、已覆盖 %d、冲突 %d",
        s["universe_size"], s["matched_in_universe"],
        (s["matched_ratio"] or 0) * 100,
        s["to_insert"], s["to_update"], s["already_covered"], len(s["conflicts"]),
    )
    if s["missing"]:
        logger.info("  缺候选 %d 只（不补）：%s", len(s["missing"]), ", ".join(s["missing"]))
    if s["ambiguous"]:
        logger.warning("  ambiguous %d 只（不自动回填）：%s", len(s["ambiguous"]), ", ".join(s["ambiguous"]))
    if s["conflicts"]:
        for conflict in s["conflicts"]:
            logger.warning("  已存在日期冲突（不写）：%s", conflict)
    if s["outside_universe"]:
        logger.info("  池外候选 %d 只（未写）：%s", len(s["outside_universe"]), ", ".join(s["outside_universe"]))
    if reg["duplicate_same_date"]:
        logger.info("  同日多公告（取最小 announcement_id）：%d 只", len(reg["duplicate_same_date"]))


def _json_payload(plan: ReportDatePlan, *, applied: dict[str, Any] | None, coverage: dict[str, Any],
                  after: dict[str, Any] | None) -> dict[str, Any]:
    payload = summarize_plan(plan)
    return {
        "summary": payload,
        "writes": [asdict(item) | {"report_date": item.report_date.isoformat(),
                                    "announce_date": item.announce_date.isoformat()}
                   for item in plan.writes],
        "applied": applied,
        "coverage_after": coverage,
        "after_replan": after,
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report_date = date.fromisoformat(args.report_date)
    except ValueError:
        parser.error(f"--report-date 不是 YYYY-MM-DD: {args.report_date}")

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        parser.error(str(error))

    duck = DuckDBStore(paths=paths)
    sqlite = SQLiteStore(paths=paths)
    plan = plan_report_date_backfill(duck, sqlite, report_date, source=args.source)
    _print_plan(plan)
    before = report_date_coverage(duck, report_date)
    logger.info("写前 financial_report_dates：%s", json.dumps(before, ensure_ascii=False))

    applied: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    if plan.writes:
        if not args.yes:
            logger.info("[DRY RUN] 未写库；加 --yes 执行（会先备份 financial_report_dates）")
            if args.json_out:
                Path(args.json_out).write_text(
                    json.dumps(_json_payload(plan, applied=None, coverage=before, after=None),
                               ensure_ascii=False, indent=2, default=str) + "\n",
                    encoding="utf-8",
                )
                logger.info("计划已写：%s", args.json_out)
            return 0
        if not confirm_destructive(args.yes):
            return 1
        if not args.no_backup:
            backup_dir = backup_tables(
                duck, ["financial_report_dates"], f"announcement-dates-{report_date.isoformat()}"
            )
            logger.info("[BACKUP] %s", backup_dir)
        try:
            with exclusive_update(paths.duckdb_path):
                applied = apply_report_date_plan(duck, plan)
        except UpdateLockError as error:
            logger.error("自动更新正在持锁，稍后重试：%s", error)
            return 3
        logger.info("已写入 %d 行（insert=%d update=%d），batch_id=%s",
                    applied["written"], applied["inserted"], applied["updated"],
                    applied["batch_id"])
        after_plan = plan_report_date_backfill(duck, sqlite, report_date, source=args.source)
        after = {
            "writes": len(after_plan.writes),
            "already_covered": len(after_plan.already_covered),
            "conflicts": len(after_plan.conflicts),
            "missing": after_plan.missing,
            "ambiguous": sorted(after_plan.ambiguous),
        }
        logger.info("写后重规划：writes=%d already_covered=%d conflicts=%d missing=%s",
                    after["writes"], after["already_covered"], len(after["conflicts"]),
                    after["missing"])
    else:
        logger.info("没有待写行（已覆盖或无可补行）")

    coverage = report_date_coverage(duck, report_date)
    logger.info("写后 financial_report_dates：%s", json.dumps(coverage, ensure_ascii=False))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(_json_payload(plan, applied=applied, coverage=coverage, after=after),
                       ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        logger.info("结果已写：%s", args.json_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
