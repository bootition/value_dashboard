"""Baostock 退市/非上市 SH/SZ 证券历史行情与身份回填（staging-only）。

做什么
------
只读正式库 ``stock_meta`` 取 ``is_listed=false`` 且 ``exchange in (SSE, SZSE)`` 的
345 只证券，逐只调用 Baostock：

* ``query_stock_basic``：上市日、终止日、名称、status、type；
* ``query_history_k_data_plus(adjustflag=3)``：原始未复权日线 + 每日 ``tradestatus`` /
  ``isST`` / ``preclose`` / ``volume`` 等（1990-01-01 ~ 2026-12-31 全区间）；
* 约每 35 只重登、每次请求前 0.28s 限速、检查 ``error_code``、逐只原子 checkpoint；
* 原始响应（rows/basic）与 SHA-256 哈希、逐只 JSON、汇总 JSONL/Parquet 全部写入
  ``--staging-dir``；**不写正式库、不改 schema**。

用法
----
    # 1) 看目标（只读，不联网）
    uv run --locked python scripts/backfill_security_history.py --dry-run \
        --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb"

    # 2) 灰测 5 只（显式代码；仍落同一 staging，全量会跳过已完成）
    uv run --locked python scripts/backfill_security_history.py \
        --codes 600087,000003,000016,600849,300372 \
        --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb"

    # 3) 全量 345 只（可后台；中断后再次执行同一命令自动续跑）
    uv run --locked python scripts/backfill_security_history.py \
        --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb" \
        --materialize-every 25

    # 4) 随时看进度 / 只重建 staging 表（不联网、不读正式库）
    uv run --locked python scripts/backfill_security_history.py --status
    uv run --locked python scripts/backfill_security_history.py --materialize-only

默认值：
* ``--db-path`` = ``$VD_DUCKDB_PATH`` 或 ``<repo>/data/valuedashboard.duckdb``；
* ``--staging-dir`` = ``<repo>/.planning/2026-12-17-backtest-completion/security-backfill-staging``；
* ``--relogin-every 35`` / ``--request-interval 0.28`` / ``--max-attempts 3``；
* ``--start-date 1990-01-01`` / ``--end-date 2026-12-31``；
* ``--materialize-every 25``，``--no-materialize`` 可关；``--limit N`` 只处理前 N 个未完成。

范围与不猜清单：
* BSE 246 只、B 股 115 只（UNKNOWN 2xxxxx/9xxxxx）、Baostock 无记录的 2 只
  （601313、300646）不做数据编造，只在 summary/failures 里如实出现；
* ``outDate`` 是最后记录/终止日，不等于退市结算价；``status=0`` 含合并/换股/代码转换。
* 采集完成 ≠ 导入正式库；后续由单独导入器消费 staging，本轮未改正式库。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.financial_period import cn_now  # noqa: E402
from app.core.security_history import (  # noqa: E402
    DEFAULT_END_DATE,
    DEFAULT_MATERIALIZE_EVERY,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RELOGIN_EVERY,
    DEFAULT_REQUEST_INTERVAL,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_START_DATE,
    BaostockClient,
    TargetSecurity,
    build_summary,
    load_nonlisted_targets,
    materialize_staging,
    run_backfill,
)

DEFAULT_STAGING_DIR = (
    PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion" / "security-backfill-staging"
)


def _default_db_path() -> str:
    env = os.environ.get("VD_DUCKDB_PATH")
    if env:
        return env
    return str(PROJECT_ROOT / "data" / "valuedashboard.duckdb")


def _normalize_requested_code(raw: str) -> str:
    text = raw.strip().lower()
    if text.startswith(("sh.", "sz.")):
        text = text.split(".", 1)[1]
    return text.strip()


def _select_targets(
    targets: list[TargetSecurity], codes: str | None
) -> tuple[list[TargetSecurity], list[str]]:
    if not codes:
        return list(targets), []
    requested = [_normalize_requested_code(part) for part in codes.split(",") if part.strip()]
    requested_set = set(requested)
    by_code = {t.stock_code: t for t in targets}
    selected = [t for t in targets if t.stock_code in requested_set]
    unknown = sorted(
        code
        for code in requested_set
        if code not in by_code and code.removeprefix("sh.").removeprefix("sz.") not in by_code
    )
    return selected, unknown


def _make_logger(log_path: Path) -> Any:
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(message: str) -> None:
        stamp = cn_now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{stamp} {message}"
        print(line, flush=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    return log


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Baostock 退市/非上市 SH/SZ 证券历史行情与身份回填（仅 staging）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db-path", default=_default_db_path(), help="正式 DuckDB 路径（只读）")
    parser.add_argument(
        "--staging-dir",
        default=str(DEFAULT_STAGING_DIR),
        help="staging 输出目录（默认 .planning/.../security-backfill-staging）",
    )
    parser.add_argument("--codes", default=None, help="只处理这些代码，逗号分隔，如 600087,000003")
    parser.add_argument("--limit", type=int, default=None, help="本次最多新处理 N 只（不含跳过）")
    parser.add_argument("--relogin-every", type=int, default=DEFAULT_RELOGIN_EVERY)
    parser.add_argument("--request-interval", type=float, default=DEFAULT_REQUEST_INTERVAL)
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT,
        help="单个 Baostock 请求 socket 超时秒（默认 120；防阻塞 recv 无限挂起）",
    )
    parser.add_argument("--start-date", default=DEFAULT_START_DATE)
    parser.add_argument("--end-date", default=DEFAULT_END_DATE)
    parser.add_argument("--materialize-every", type=int, default=DEFAULT_MATERIALIZE_EVERY)
    parser.add_argument("--no-materialize", action="store_true", help="不生成 JSONL/Parquet")
    parser.add_argument("--dry-run", action="store_true", help="只列目标，不联网、不写 staging")
    parser.add_argument("--status", action="store_true", help="打印 checkpoint 汇总，不联网")
    parser.add_argument(
        "--materialize-only", action="store_true", help="只从已有 symbol JSON 重建 staging 表"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    staging_root = Path(args.staging_dir)

    if args.status:
        summary = build_summary(staging_root)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.materialize_only:
        result = materialize_staging(staging_root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    try:
        targets = load_nonlisted_targets(args.db_path)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    selected, unknown = _select_targets(targets, args.codes)
    if unknown:
        print(
            "ERROR: codes not in SH/SZ non-listed target set (BSE/B-shares not supported by "
            f"Baostock): {unknown}",
            file=sys.stderr,
        )
        return 2
    if args.dry_run:
        print(
            json.dumps(
                {
                    "db_path": args.db_path,
                    "nonlisted_sh_sz_total": len(targets),
                    "selected": len(selected),
                    "requested_codes": sorted({t.stock_code for t in selected}),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not selected:
        print("ERROR: no target selected", file=sys.stderr)
        return 2

    staging_root.mkdir(parents=True, exist_ok=True)
    log = _make_logger(staging_root / "backfill.log")
    log(
        f"START source=baostock_security_history selected={len(selected)} limit={args.limit} "
        f"relogin_every={args.relogin_every} interval={args.request_interval} "
        f"range={args.start_date}..{args.end_date} staging={staging_root}"
    )
    try:
        result = run_backfill(
            selected,
            staging_root,
            client=BaostockClient(request_timeout=args.request_timeout),
            start_date=args.start_date,
            end_date=args.end_date,
            relogin_every=args.relogin_every,
            request_interval=args.request_interval,
            max_attempts=args.max_attempts,
            limit=args.limit,
            materialize_every=args.materialize_every,
            materialize=not args.no_materialize,
            log_fn=log,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 顶层兜底，保留已落盘 checkpoint
        log(f"FATAL {type(exc).__name__}: {exc}")
        return 1

    stats = result.get("stats", {})
    last_run = result.get("last_run") or {}
    log(
        "END completed={completed} basic_missing={basic_missing} history_missing={history_missing} "
        "quality_failed={quality_failed} errors={errors} remaining={remaining} "
        "history_rows={history_rows} elapsed_s={elapsed}".format(
            completed=stats.get("completed"),
            basic_missing=stats.get("basic_missing"),
            history_missing=stats.get("history_missing"),
            quality_failed=stats.get("quality_failed"),
            errors=stats.get("errors"),
            remaining=stats.get("remaining"),
            history_rows=stats.get("history_rows"),
            elapsed=last_run.get("elapsed_s"),
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    hard_problems = (
        int(stats.get("errors") or 0)
        + int(stats.get("quality_failed") or 0)
        + int(stats.get("history_missing") or 0)
    )
    aborted = bool(last_run.get("aborted"))
    return 1 if (aborted or hard_problems) else 0


if __name__ == "__main__":
    raise SystemExit(main())
