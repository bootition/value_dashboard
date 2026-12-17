"""采集 CNINFO 2006–2026 全市场历史公告时间底账 → staging（不写正式库）。

用途
----
为 10–20 年 first-announcement / PIT 时间与更正事件认证，提供官方原始公告底账：
四类定期报告（年报/半年报/一季报/三季报）+ 更正/差错/追溯/修订/补充类 searchkey，
按年/按日期窗、30 条/页、page≤100、超 3000 条自动对半切窗；每页原始响应归档
sha256；checkpoint 续跑；产出 JSONL/Parquet 到
``.planning/2026-12-17-backtest-completion/cninfo-announcement-staging/``。

用法（在仓库根目录运行）
------------------------
1) 只看任务规划（不发请求）::

    .venv\\Scripts\\python.exe scripts/collect_cninfo_announcement_timeline.py --plan

2) 小窗口灰测（2026-10，四类定期报告 + 默认 core searchkey）::

    .venv\\Scripts\\python.exe scripts/collect_cninfo_announcement_timeline.py \\
      --years 2026 --date-start 2026-10-01 --date-end 2026-10-31 \\
      --staging-dir .planning/2026-12-17-backtest-completion/cninfo-announcement-staging/grey-2026-10 \\
      --compare-registry data/valuedashboard.sqlite \\
      --report-date 2026-09-30 --interval 0.8 --workers 2

3) 全量后台采集（默认 core：四类定期报告 + 更正/差错/追溯 + 修订版/补充稿）::

    .venv\\Scripts\\python.exe -u scripts/collect_cninfo_announcement_timeline.py \\
      --profile core --years 2006-2026 --workers 2 --interval 1.0 \\
      --compare-registry data/valuedashboard.sqlite

    # 需要宽词 修订/补充（2006–2026 实测 32.8 万条，约 +3–5h）时加 --profile full
    # 长跑可 Ctrl+C 或 --max-requests N；重跑同一命令自动从 checkpoint 续跑。
    # 仅导出/续算统计（不抓数）::

    .venv\\Scripts\\python.exe scripts/collect_cninfo_announcement_timeline.py --export-only

4) 只导出/与 registry 对照（默认 2026-10）::

    .venv\\Scripts\\python.exe scripts/collect_cninfo_announcement_timeline.py \\
      --export-only --compare-registry data/valuedashboard.sqlite \\
      --compare-start 2026-10-01 --compare-end 2026-10-31 --report-date 2026-09-30

输出（staging 目录下）
--------------------
``raw/<sha256>.json.gz`` 原始页归档；``cp/<task>.json`` 任务 checkpoint；
``parts/<task>.jsonl``+meta；``state.json`` 本轮状态/计数；``announcements.jsonl``
+``announcements.parquet`` 去重全量；``summary.json`` / ``year-stats.json``；
``registry-compare.json``（--compare-registry 时）；日志重定向文件由启动者指定。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.announcement_timeline import (  # noqa: E402
    PROFILE_SEARCHKEY_GROUPS,
    SEARCHKEY_GROUPS,
    CNInfoClient,
    build_tasks,
    collect_timeline,
    compare_with_registry,
    export_staging,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

DEFAULT_STAGING_DIR = (
    PROJECT_ROOT
    / ".planning"
    / "2026-12-17-backtest-completion"
    / "cninfo-announcement-staging"
)
DEFAULT_SQLITE = PROJECT_ROOT / "data" / "valuedashboard.sqlite"


def parse_years(spec: str) -> list[int]:
    """接受 ``2006-2026`` 或 ``2024,2025,2026``（逗号分隔/区间混用）。"""
    years: set[int] = set()
    for part in [piece.strip() for piece in spec.split(",") if piece.strip()]:
        if "-" in part:
            left, right = part.split("-", 1)
            start, end = int(left), int(right)
            if start > end:
                raise ValueError(f"年份区间反了: {part}")
            years.update(range(start, end + 1))
        else:
            years.add(int(part))
    if not years:
        raise ValueError("--years 为空")
    if min(years) < 1990 or max(years) > 2035:
        raise ValueError(f"--years 超出合理范围: {min(years)}..{max(years)}")
    return sorted(years)


def _parse_date(value: str) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CNINFO 全市场历史公告时间底账采集器（只写 staging，不写正式库）"
    )
    parser.add_argument(
        "--staging-dir",
        default=str(DEFAULT_STAGING_DIR),
        help="staging 输出目录（默认 .planning/.../cninfo-announcement-staging）",
    )
    parser.add_argument(
        "--profile",
        choices=["periodic", "corrections", "core", "full"],
        default="core",
        help="采集范围：periodic=仅四类定期报告；corrections=仅更正类 searchkey；"
        "core=periodic+更正/差错/追溯+修订版/补充稿；full=core+宽词 修订/补充",
    )
    parser.add_argument("--years", default="2006-2026", help="年份：2006-2026 或逗号列表")
    parser.add_argument(
        "--year-order",
        choices=["desc", "asc"],
        default="desc",
        help="任务顺序：desc=先做近年（默认）；asc=先做早年",
    )
    parser.add_argument("--date-start", default="", help="可选全局日期下界 YYYY-MM-DD（灰测用）")
    parser.add_argument("--date-end", default="", help="可选全局日期上界 YYYY-MM-DD（灰测用）")
    parser.add_argument("--interval", type=float, default=1.0, help="全局最小请求间隔秒（默认 1.0）")
    parser.add_argument("--workers", type=int, default=2, help="并发任务数（共享全局限速）")
    parser.add_argument("--timeout", type=float, default=30.0, help="单请求超时秒")
    parser.add_argument("--max-retries", type=int, default=5, help="单页最大尝试次数")
    parser.add_argument("--max-requests", type=int, default=0, help="本轮最多发 N 个请求后软停机（0=不限）")
    parser.add_argument("--max-tasks", type=int, default=0, help="本轮最多开始 N 个任务（0=不限）")
    parser.add_argument("--plan", action="store_true", help="只打印任务规划，不抓数")
    parser.add_argument("--export-only", action="store_true", help="不抓数，仅汇总 staging 并对照")
    parser.add_argument("--no-export", action="store_true", help="采集后不汇总导出")
    parser.add_argument("--compare-registry", default="", help="只读 SQLite 路径（如 data/valuedashboard.sqlite）")
    parser.add_argument("--compare-start", default="2026-10-01", help="registry 对照起日（默认 2026-10-01）")
    parser.add_argument("--compare-end", default="2026-10-31", help="registry 对照止日（默认 2026-10-31）")
    parser.add_argument("--report-date", default="", help="可选：对照时按该报告期跑正期报告挑选，如 2026-09-30")
    return parser


def _print_plan(tasks: list[Any], args: argparse.Namespace) -> None:
    from collections import Counter

    by_kind = Counter(task.kind for task in tasks)
    by_year: dict[int, int] = Counter(task.year for task in tasks)
    logger.info("==== CNINFO 历史公告底账采集规划 ====")
    logger.info(
        "profile=%s years=%s..%s tasks=%d：periodic=%d searchkey=%d；日期限制 %s ~ %s；"
        "interval=%.2fs workers=%d",
        args.profile,
        min(by_year) if by_year else "-",
        max(by_year) if by_year else "-",
        len(tasks),
        by_kind.get("periodic", 0),
        by_kind.get("searchkey", 0),
        args.date_start or "annual",
        args.date_end or "annual",
        args.interval,
        args.workers,
    )
    search_terms = []
    for group in PROFILE_SEARCHKEY_GROUPS[args.profile]:
        for term in SEARCHKEY_GROUPS[group]:
            if term not in search_terms:
                search_terms.append(term)
    logger.info("searchkeys=%s", "、".join(search_terms) if search_terms else "（无）")
    logger.info("tasks by year=%s", json.dumps(dict(sorted(by_year.items())), ensure_ascii=False))
    logger.info("前 8 个任务: %s", " | ".join(task.query_key for task in tasks[:8]))
    logger.info("后 4 个任务: %s", " | ".join(task.query_key for task in tasks[-4:]))
    logger.info(
        "预计（core，2006–2026）：四类定期报告约 15.9k 请求；core searchkey 约 2.2k 请求；"
        "interval=1.0s 时约 5h 量级（含重试/切窗开销）；长跑可续跑。"
    )


def _write_compare(
    staging_dir: Path,
    args: argparse.Namespace,
) -> dict[str, Any] | None:
    if not args.compare_registry:
        return None
    sqlite_path = Path(args.compare_registry)
    if not sqlite_path.is_absolute():
        sqlite_path = PROJECT_ROOT / sqlite_path
    compare_start = date.fromisoformat(args.compare_start)
    compare_end = date.fromisoformat(args.compare_end)
    report_date = date.fromisoformat(args.report_date) if args.report_date else None
    report = compare_with_registry(
        staging_dir,
        sqlite_path,
        compare_start,
        compare_end,
        report_date=report_date,
    )
    output = staging_dir / "registry-compare.json"
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    logger.info(
        "registry 对照 %s~%s：registry=%d staging=%d overlap=%d registry_miss=%d staging_only=%d "
        "time_mismatch=%d → %s",
        compare_start,
        compare_end,
        report["registry_rows"],
        report["staging_unique_ids"],
        report["overlap_ids"],
        report["registry_missing_from_staging"],
        report["staging_not_in_registry"],
        report["time_mismatch_count"],
        output,
    )
    period = report.get("period_report")
    if period:
        logger.info(
            "正期报告对照 report_date=%s：eligible=%d 只/%d 行 → chosen=%d 只；"
            "staging 按 ID 覆盖 chosen=%d，ID 缺=%d（其中异 ID 同股票/同日/同题=%d，真实缺=%d）；"
            "staging period_report_ids=%d",
            period["report_date"],
            period["eligible_stocks"],
            period["eligible_rows"],
            period["chosen_stocks"],
            period["chosen_covered_by_staging"],
            period["chosen_missing_by_id"],
            period["chosen_missing_covered_by_alternate_id"],
            period["chosen_truly_missing"],
            period["staging_period_report_ids"],
        )
        for item in period["alias_examples"][:5]:
            logger.info("  异 ID 同题覆盖: %s", item)
        for item in period["missing_examples"][:5]:
            logger.warning("  正期真实缺失: %s", item)
        logger.info(
            "registry 未覆盖按标题类=%s；staging 额外按标题类=%s",
            report.get("registry_missing_by_title_kind"),
            report.get("staging_only_by_title_kind"),
        )
    return report


def _print_summary(summary: dict[str, Any]) -> None:
    logger.info(
        "==== staging 汇总 ==== raw_rows=%d unique=%d period_candidates=%d parts=%d",
        summary["raw_rows"],
        summary["unique_announcements"],
        summary["period_report_candidates"],
        summary["parts"],
    )
    logger.info("by_title_kind=%s", json.dumps(summary["by_title_kind"], ensure_ascii=False))
    logger.info(
        "by_query_year=%s",
        json.dumps(
            {y: {"done": v["tasks_done"], "pages": v["pages"], "rows": v["rows_raw"]}
             for y, v in summary["by_query_year"].items()},
            ensure_ascii=False,
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        years = parse_years(args.years)
        date_start = _parse_date(args.date_start)
        date_end = _parse_date(args.date_end)
    except ValueError as error:
        parser.error(str(error))
    if date_start and date_end and date_start > date_end:
        parser.error("--date-start 晚于 --date-end")
    staging_dir = Path(args.staging_dir)
    if not staging_dir.is_absolute():
        staging_dir = PROJECT_ROOT / staging_dir

    tasks = build_tasks(years, profile=args.profile, year_order=args.year_order)
    if args.plan:
        _print_plan(tasks, args)
        return 0

    if not args.export_only:
        client = CNInfoClient(
            interval=args.interval,
            timeout=args.timeout,
            max_retries=args.max_retries,
        )
        logger.info(
            "start collect: staging=%s tasks=%d profile=%s interval=%.2fs workers=%d "
            "max_requests=%s max_tasks=%s",
            staging_dir,
            len(tasks),
            args.profile,
            args.interval,
            args.workers,
            args.max_requests or "unlimited",
            args.max_tasks or "unlimited",
        )
        try:
            state = collect_timeline(
                tasks,
                staging_dir,
                client=client,
                date_start=date_start,
                date_end=date_end,
                workers=args.workers,
                max_requests=args.max_requests or None,
                max_tasks=args.max_tasks or None,
                run_label=args.profile,
            )
        except KeyboardInterrupt:
            logger.warning("interrupted; checkpoint kept — rerun same command to resume")
            return 130
        logger.info(
            "run state: tasks_done=%s/%s failed=%s pages_fetched=%s cached=%s rows_raw=%s requests=%s",
            state["tasks_done"],
            state["tasks_total"],
            state["tasks_failed"],
            state["counters"]["pages_fetched"],
            state["counters"]["pages_cached"],
            state["counters"]["rows_raw"],
            state["counters"]["requests"],
        )
        if state["tasks_failed"]:
            logger.warning("部分任务失败，详见 state.json task_status/error 与 cp/*.json；重跑自动续跑")

    summary: dict[str, Any] | None = None
    if not args.no_export:
        summary = export_staging(staging_dir)
        _print_summary(summary)
    if args.compare_registry:
        _write_compare(staging_dir, args)

    if not args.export_only and not args.no_export:
        state = json.loads((staging_dir / "state.json").read_text(encoding="utf-8"))
        return 0 if state.get("tasks_failed", 0) == 0 else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
