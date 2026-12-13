"""CLI 入口 - Typer 命令行工具

M0: server 启动 + schema 初始化
M1: data init (最小可用初始化)
M7: 完整命令树
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from app.core.financial_period import cn_today


def _configure_update_logging() -> None:
    """自动更新是长时间子进程：把 INFO 级日志写到 stderr。

    此前 CLI 入口未配置 logging，根 logger 仅在 WARNING+ 时经 lastResort
    输出，更新过程（阶段、缺口、吞吐、跳过原因）的 INFO 日志全部丢弃，
    只能靠 SQLite 的 job_logs 事后还原（2026-10-20 更新变慢诊断）。
    stderr 在 Python 3.9+ 始终行缓冲，重定向到 auto-update-child.log 后
    可实时看到进度。

    同时启用 faulthandler：2026-10-29 更新子进程在 ucrtbase.dll 中
    以 0xc0000409（BEX64/fail-fast）原生崩溃，日志只停在最后一条业务
    INFO，既没有 Python traceback 也没有可定位的调用栈。faulthandler
    会把致命信号发生时的 Python 线程栈写入同一个 stderr 日志，下一次
    原生崩溃可直接定位到适配器/落库调用。

    2026-11-30（reports/197 §4）：上一轮只把 ``silence_known_noise()`` 挂在
    Web 进程的 ``run_server()`` 上，**子进程漏了**——而子进程的 stderr 就是
    运维要读的那份 ``data/logs/auto-update-child.log``（实测 5.2 MB / 72,867
    行里 12.2% 是 httpx 逐请求 INFO、1.6% 是 pandas 副本警告）。降噪是纯
    warnings 过滤器 + logger 级别操作，**不往 stdout 打任何东西**（stdout 是
    JSON 协议通道），所以放在这里安全。
    """
    import faulthandler

    faulthandler.enable(file=sys.stderr, all_threads=True)
    # 子进程输出就是运维要读的那份日志，必须与 Web 进程同样降噪。
    from app.core.log_setup import silence_known_noise

    silence_known_noise()
    root = logging.getLogger()
    if root.handlers:
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )


def _sanitize_path_json(obj: Any) -> str:
    """C13(报告41): json.dumps default——路径对象输出相对/脱敏形式，
    避免在 CLI 输出泄露本机绝对路径。"""
    if isinstance(obj, Path):
        try:
            return str(obj.relative_to(Path.cwd()))
        except ValueError:
            return obj.name
    return str(obj)


#: 压缩后的 results 摘要保留多少个 key/code 作为样例。
_RESULTS_SAMPLE_CODES = 5

#: results 里的条目没有 ``status`` 字段时归到这个桶（不静默丢弃计数）。
_RESULTS_UNKNOWN_STATUS = "unknown"


def _result_status_counts(values: list[Any]) -> dict[str, int]:
    """逐股关键结果的 status 直方图（``{"success": 4390, "failed": 27}``）。"""
    counts: dict[str, int] = {}
    for value in values:
        status = value.get("status") if isinstance(value, dict) else None
        bucket = str(status) if status else _RESULTS_UNKNOWN_STATUS
        counts[bucket] = counts.get(bucket, 0) + 1
    return counts


def _result_codes(results: dict[Any, Any] | list[Any]) -> list[str]:
    """results 的 key（dict）/ 条目里的股票代码（list），保持原顺序。"""
    if isinstance(results, dict):
        return [str(key) for key in results]
    codes: list[str] = []
    for item in results:
        if isinstance(item, dict):
            code = item.get("stock_code") or item.get("code") or item.get("ts_code")
            if code:
                codes.append(str(code))
            continue
        codes.append(str(item))
    return codes


def _summarize_step_results(results: dict[Any, Any] | list[Any]) -> dict[str, Any]:
    """把逐股 results 换成 ``{count, status_counts, sample_codes}`` 摘要。"""
    values = list(results.values()) if isinstance(results, dict) else list(results)
    return {
        "count": len(results),
        "status_counts": _result_status_counts(values),
        "sample_codes": _result_codes(results)[:_RESULTS_SAMPLE_CODES],
    }


def _compact_update_report(report: Any) -> Any:
    """把 ``data update`` 报告里的逐股明细压成摘要（纯函数，不改入参）。

    为什么要压：``data update`` 的输出经 ``typer.echo`` 走 **stdout**，而自动
    更新子进程的 stdout 正是运维要读的 ``data/logs/auto-update-child.log``
    （2026-11-30 reports/197 §4 实测）：整份报告 ``json.dumps(indent=2)`` 贡献
    44,468 行 / 5.2 MB 日志的 **61%**，其中 ``steps.business_overview.results``
    是 4,417 只股票的逐股结果字典（一万多行）。逐股明细早已逐条进了 INFO 日志
    与 ``job_logs``，报告里再摆一遍只是把运维日志撑大。

    压缩口径：只动 ``steps.<name>.results``（dict 或 list 时替换成
    ``{count, status_counts, sample_codes}``），其余字段（含各 step 的
    ``status`` / ``targeted`` / ``failed_codes`` 与报告级 ``started_at`` /
    ``finished_at``）**原样保留**。``make_response("data.update", ...)`` 的
    command 名与 ``error_code`` 语义不变 —— 状态推导只看各 step 的
    ``status`` / ``error`` / ``healthy``，从不读 ``results``。
    """
    if not isinstance(report, dict):
        return report
    steps = report.get("steps")
    if not isinstance(steps, dict):
        return report
    compacted_steps: dict[Any, Any] = {}
    for name, step in steps.items():
        if not isinstance(step, dict):
            compacted_steps[name] = step
            continue
        compacted_step = dict(step)
        results = compacted_step.get("results")
        if isinstance(results, (dict, list)):
            compacted_step["results"] = _summarize_step_results(results)
        compacted_steps[name] = compacted_step
    compacted = dict(report)
    compacted["steps"] = compacted_steps
    return compacted


def _database_context(*, initialize: bool = True):
    """Create the CLI's database pair through the validated path boundary.

    Status and evidence commands must not mutate a formal profile merely to
    inspect it, so schema initialization and interrupted-restore recovery are
    reserved for commands that explicitly need a writable composition.
    """
    from app.core.config import Config
    from app.core.storage.duckdb_store import DuckDBStore
    from app.core.storage.path_policy import PathIsolationError, resolve_and_validate_paths
    from app.core.storage.sqlite_store import SQLiteStore

    try:
        paths = resolve_and_validate_paths()
    except PathIsolationError as error:
        # 2026-08-14 红队 P2-17：路径策略拒绝（缺 VD_ENV/ACK/路径不符）时
        # 不再向用户抛裸 traceback，输出协议化错误并以退出码 2 结束。
        from app.cli.protocol import make_response

        typer.echo(json.dumps(make_response(
            "cli.database_context",
            error_code="E004",
            error_message="path_isolation_violation",
            data={"detail": str(error)},
        ), ensure_ascii=False, default=str))
        raise typer.Exit(code=2) from error
    Config.load_with_paths(paths)
    duck, sqlite = DuckDBStore(paths=paths), SQLiteStore(paths=paths)
    if initialize:
        from app.core.backup.manager import recover_pending_restore
        from app.core.storage.schema import init_all_schema

        # schema 已是最新版本时跳过全量幂等 DDL。Web 启动路径已有同样优化
        # （reports/79 方案 C）；CLI 此前每次写命令都会全量重跑，schema v17
        # 的 hash 集合重建会扫描 raw_response_archive_all 大 BLOB 视图，
        # 慢且可能 OOM。
        init_all_schema(duckdb_store=duck, sqlite_store=sqlite, skip_if_current=True)
        recover_pending_restore(paths)
    return paths, duck, sqlite


def _with_update_lock(duck, operation):
    """Run a DuckDB-mutating CLI operation under the cross-process update lock.

    All data-mutating CLI commands share the same single-writer contract as
    auto-update. Without this, a manual treasury/funding/capital/statistics
    rebuild could interleave with an auto-update cycle and publish a snapshot
    computed from a half-refreshed input set.
    """
    from app.core.storage.update_lock import UpdateLockError, exclusive_update

    try:
        with exclusive_update(duck.db_path):
            return operation()
    except UpdateLockError as error:
        return {"status": "skipped", "reason": "another_update_running", "error": str(error)}


def _recompute_snapshots(duck, sqlite, codes=None):
    """Run snapshot recompute inside an already-held update lock."""
    from app.core.indicators.calculator import IndicatorCalculator

    calc = IndicatorCalculator(duck=duck, sqlite=sqlite)
    if codes:
        return calc.compute_snapshot_for_codes(list(codes))
    return calc.compute_snapshot_for_all()


def _financial_detail_gap_count(duck, sqlite) -> int:
    from app.core.update import IncrementalUpdater

    return len(IncrementalUpdater(duck=duck, sqlite=sqlite)._financial_detail_gap_codes())


def _database_stores(*, initialize: bool = True):
    _, duck, sqlite = _database_context(initialize=initialize)
    return duck, sqlite


def _duck_store(*, initialize: bool = True):
    return _database_stores(initialize=initialize)[0]


def _sqlite_store(*, initialize: bool = True):
    return _database_stores(initialize=initialize)[1]


def _dsl_engine():
    from app.core.dsl.engine import DSLEngine

    _, duck, sqlite = _database_context()
    return DSLEngine(duck=duck, sqlite=sqlite)


def _screening_engine():
    from app.cli.protocol import make_response
    from app.core.data_quality import screening_readiness
    from app.core.screening.engine import ScreeningEngine

    _, duck, sqlite = _database_context()
    readiness = screening_readiness(duck, sqlite)
    if not readiness["ready"]:
        typer.echo(json.dumps(make_response(
            "screening.run", error_code="E002", error_message="minimum_data_not_ready",
            data=readiness,
        ), ensure_ascii=False))
        return
    return ScreeningEngine(duck=duck, sqlite=sqlite)


def _backup_manager(*, initialize: bool = True):
    from app.core.backup.manager import BackupManager

    _, duck, sqlite = _database_context(initialize=initialize)
    return BackupManager(duck=duck, sqlite=sqlite)


def _pdf_manager(*, initialize: bool = True):
    from app.core.pdf.manager import PDFManager

    _, _, sqlite = _database_context(initialize=initialize)
    return PDFManager(sqlite=sqlite)


def _correction_manager():
    from app.core.pdf.correction import CorrectionManager

    _, duck, sqlite = _database_context()
    return CorrectionManager(duck=duck, sqlite=sqlite)


app = typer.Typer(
    name="value-dashboard",
    help="A股价值投资研究与筛选工具 CLI",
    no_args_is_help=True,
)


@app.command()
def server() -> None:
    """启动 Web 服务器（等同于一键启动）"""
    from app.web.main import run_server

    run_server()


@app.command()
def init() -> None:
    """初始化数据库 schema"""
    from app.core.storage.schema import init_all_schema

    _, duck, sqlite = _database_context()
    init_all_schema(duckdb_store=duck, sqlite_store=sqlite)
    from app.cli.protocol import make_response

    typer.echo(json.dumps(make_response("init", {"status": "ok"}), ensure_ascii=False))


data_app = typer.Typer(help="数据管理")
app.add_typer(data_app, name="data")

etf_app = typer.Typer(help="ETF 轮动工作台")
app.add_typer(etf_app, name="etf")

_ETF_XLSX_PATH_ARG = typer.Argument(..., help="A股ETF交易记录.xlsx 路径")


@etf_app.command("import-xlsx")
def etf_import_xlsx(
    path: Path = _ETF_XLSX_PATH_ARG,
    dry_run: bool = typer.Option(False, "--dry-run", help="只预览解析与校验，不写库"),
) -> None:
    """导入 ETF 交易记录 Excel（交易流水/资金流水/持仓看板/ETF基础信息）

    - 幂等：同 (代码,日期,方向,价格,份额) 的流水自动跳过
    - 手续费计入成本；旧网格价不导入，由引擎按 5% 默认重算
    - 总资产从「持仓看板」sheet 的 ETF策略总资产读取，可在界面修改
    """
    from app.cli.protocol import make_response
    from app.core.etf_import import import_etf_xlsx

    _, _duck, sqlite = _database_context()
    report = import_etf_xlsx(sqlite, path, dry_run=dry_run)
    typer.echo(json.dumps(make_response("etf.import-xlsx", report), ensure_ascii=False, indent=2, default=_sanitize_path_json))


_ETF_CSV_PATH_ARG = typer.Argument(..., help="ETF 合并结果 CSV 路径")
_ETF_TEMPLATE_PATH_ARG = typer.Argument(..., help="模板输出路径（.csv）")


@etf_app.command("seed-pool")
def etf_seed_pool(
    apply: bool = typer.Option(False, "--apply", help="写入正式库（否则只预览）"),
) -> None:
    """写入默认 ETF 池（行业 26 + 策略 4 + 市场 4）

    - 无合格工具的申万行业不加入观察
    - 市场层含沪深300/中证500/中证1000/恒生科技
    - 只插入缺失代码，不覆盖已有预算与启用状态
    """
    from app.cli.protocol import make_response
    from app.core.etf_pool import seed_etf_pool

    _, _duck, sqlite = _database_context()
    report = seed_etf_pool(sqlite, apply=apply)
    typer.echo(json.dumps(make_response("etf.seed-pool", report), ensure_ascii=False, indent=2, default=_sanitize_path_json))


@etf_app.command("import-merge")
def etf_import_merge(
    path: Path = _ETF_CSV_PATH_ARG,
    dry_run: bool = typer.Option(False, "--dry-run", help="只预览解析与校验，不写库"),
) -> None:
    """导入合并调仓结果 CSV（meta/trade/cash 三类行）"""
    from app.cli.protocol import make_response
    from app.core.etf_pool import import_etf_merge_csv

    _, _duck, sqlite = _database_context()
    report = import_etf_merge_csv(sqlite, path, dry_run=dry_run)
    typer.echo(json.dumps(make_response("etf.import-merge", report), ensure_ascii=False, indent=2, default=_sanitize_path_json))


@etf_app.command("merge-template")
def etf_merge_template(
    path: Path = _ETF_TEMPLATE_PATH_ARG,
) -> None:
    """生成合并结果导入模板 CSV"""
    from app.cli.protocol import make_response
    from app.core.etf_pool import write_merge_template

    report = write_merge_template(path)
    typer.echo(json.dumps(make_response("etf.merge-template", report), ensure_ascii=False, indent=2, default=_sanitize_path_json))


@etf_app.command("reset-portfolio")
def etf_reset_portfolio(
    yes: bool = typer.Option(False, "--yes", help="确认执行重置（默认只预览）"),
) -> None:
    """清空 ETF 持仓/流水/资金/设置，保留三层池与行情数据（重新开始）"""
    from app.cli.protocol import make_response
    from app.core.etf_reset import reset_portfolio

    _, _duck, sqlite = _database_context()
    report = reset_portfolio(sqlite, dry_run=not yes)
    typer.echo(json.dumps(make_response("etf.reset-portfolio", report), ensure_ascii=False, indent=2, default=_sanitize_path_json))


@etf_app.command("update-prices")
def etf_update_prices(
    codes: str = typer.Option("", "--codes", help="只更新指定 ETF 代码，逗号分隔（默认全部启用）"),
    years: int = typer.Option(5, "--years", help="回补年数（同花顺单窗口 ≤5 年）"),
    check_only: bool = typer.Option(False, "--check-only", help="只显示覆盖状态，不抓取"),
) -> None:
    """更新 ETF 日线行情与跟踪指数 PE-TTM 五年分位（同花顺官方源）

    - 每只 ETF 最多 2 次请求（日线 + 跟踪分位），单实例 0.5s 限速
    - 源失败保留旧值并登记 retry，不阻断个股主链
    """
    from app.cli.protocol import make_response
    from app.core.etf_prices import EtfPriceUpdater

    _, duck, sqlite = _database_context()
    updater = EtfPriceUpdater(duck=duck, sqlite=sqlite)
    if check_only:
        report = updater.status_report()
    else:
        code_list = [c.strip() for c in codes.split(",") if c.strip()] or None
        report = _with_update_lock(
            duck, lambda: updater.update_all(code_list, years=years),
        )
    typer.echo(json.dumps(make_response("etf.update-prices", report), ensure_ascii=False, indent=2, default=_sanitize_path_json))


@data_app.command("init")
def data_init(
    skip_prices: bool = typer.Option(False, "--skip-prices", help="跳过价格数据"),
    skip_financials: bool = typer.Option(False, "--skip-financials", help="跳过财务数据"),
    skip_csrc: bool = typer.Option(False, "--skip-csrc", help="跳过 CSRC 行业全量抓取（先行建立最小可用）"),
) -> None:
    """最小可用初始化 (PRD §6.7)

    按顺序获取: 股票全集 → 交易日历 → 申万行业 → 近5年价格 → 核心财务
    """
    from app.cli.protocol import make_response
    from app.core.init import DataInitializer

    _, duck, sqlite = _database_context()
    initializer = DataInitializer(duck=duck, sqlite=sqlite)
    report = _with_update_lock(duck, lambda: initializer.run_full_init(
        skip_prices=skip_prices,
        skip_financials=skip_financials,
        skip_csrc=skip_csrc,
    ))

    typer.echo(json.dumps(make_response("data.init", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("refresh_universe")
def data_refresh_universe() -> None:
    """Refresh the current listed universe and its verified pool metadata."""
    from app.cli.protocol import make_response
    from app.core.init import DataInitializer

    _, duck, sqlite = _database_context()
    initializer = DataInitializer(duck=duck, sqlite=sqlite)

    def _refresh() -> dict:
        universe = initializer._fetch_stock_universe()
        metadata = (
            initializer._fetch_listing_info()
            if universe.get("status") == "success"
            else {"status": "skipped", "reason": "universe_not_refreshed"}
        )
        return {
            "status": "success" if metadata.get("status") == "success" else "partial",
            "universe": universe,
            "pool_metadata": metadata,
        }

    result = _with_update_lock(duck, _refresh)
    typer.echo(
        json.dumps(
            make_response("data.refresh_universe", result),
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )


@data_app.command("refresh_csrc")
def data_refresh_csrc(
    full: bool = typer.Option(False, "--full", help="全市场重抓并纠正历史非证监会口径"),
) -> None:
    """补抓/纠正 CSRC 证监会行业分类（跨进程单写者串行）。"""
    from app.cli.protocol import make_response
    from app.core.init import DataInitializer
    from app.core.storage.update_lock import UpdateLockError, exclusive_update

    _, duck, sqlite = _database_context()
    initializer = DataInitializer(duck=duck, sqlite=sqlite)
    try:
        with exclusive_update(duck.db_path):
            report = initializer._fetch_csrc_industry(full_refresh=full)
    except UpdateLockError as error:
        report = {"status": "skipped", "reason": "another_update_running", "error": str(error)}
    if report.get("status") in {"success", "partial"}:
        sqlite.execute(
            """INSERT INTO data_refresh_state (key, value, updated_at)
               VALUES ('csrc_industry_last_refresh', ?, ?)
               ON CONFLICT(key) DO UPDATE SET
                 value=excluded.value, updated_at=excluded.updated_at""",
            [datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()],
        )
    typer.echo(json.dumps(
        make_response("data.refresh_csrc", report),
        ensure_ascii=False, indent=2, default=str,
    ))

@data_app.command("update")
def data_update(
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多更新N只股票(0=全部)"),
    check_only: bool = typer.Option(False, "--check-only", help="只检查不更新"),
    stocks: str = typer.Option("", "--stocks", help="只更新指定股票，逗号分隔（如 000001,600519）"),
) -> None:
    """增量更新 (PRD §7.3)

    检查新交易日、新公告、待重试任务，执行增量更新。
    """
    from app.cli.protocol import make_response
    from app.core.update import IncrementalUpdater

    _, duck, sqlite = _database_context()
    updater = IncrementalUpdater(duck=duck, sqlite=sqlite)

    if check_only:
        report = updater.run_incremental_check()
    elif stocks.strip():
        # 指定股票更新（PRD §16.1）：只刷新这些股票的核心数据
        codes = [c.strip() for c in stocks.split(",") if c.strip()]

        def _refetch_codes() -> dict:
            report = {
                "status": "success",
                "targeted": len(codes),
                "results": {},
            }
            succeeded: list[str] = []
            for code in codes:
                report["results"][code] = {
                    data_type: updater.refetch_one(code, data_type)
                    for data_type in ("price_daily", "balance_sheet", "income_statement", "cash_flow", "dividends", "xdxr")
                }
                if any(
                    outcome.get("status") == "success"
                    for outcome in report["results"][code].values()
                    if isinstance(outcome, dict)
                ):
                    succeeded.append(code)
            if succeeded:
                report["snapshot_recompute"] = _recompute_snapshots(
                    duck, sqlite, succeeded,
                )
            return report

        report = _with_update_lock(duck, _refetch_codes)
    else:
        report = updater.run_incremental_update(max_stocks=max_stocks)

    # 逐股 results 压成摘要再输出：这一行是写进 auto-update-child.log 的最大
    # 单一噪音源（61%，见 _compact_update_report）。command 名与 error_code
    # 语义不变，仍是同一份 make_response 契约。
    compacted = _compact_update_report(report)
    typer.echo(json.dumps(make_response("data.update", compacted), ensure_ascii=False, indent=2, default=str))


@data_app.command("financial-detail-backfill")
def data_financial_detail_backfill(
    max_stocks: int = typer.Option(500, "--max-stocks", help="最多回填N只股票(0=全部)"),
) -> None:
    """有界回填三大报表明细字段（单写者串行）。"""
    from app.cli.protocol import make_response
    from app.core.storage.update_lock import UpdateLockError, exclusive_update

    _, duck, sqlite = _database_context()
    from app.core.update import IncrementalUpdater

    updater = IncrementalUpdater(duck=duck, sqlite=sqlite)
    updater.financial_detail_backfill_max_stocks_per_run = max_stocks
    try:
        with exclusive_update(duck.db_path):
            report = updater._refresh_financial_detail_backfill()
            succeeded_codes = list(report.get("succeeded_codes", []))
            if succeeded_codes:
                from app.core.indicators.calculator import IndicatorCalculator

                report["snapshot_recompute"] = IndicatorCalculator(
                    duck=duck, sqlite=sqlite,
                ).compute_snapshot_for_codes(succeeded_codes)
    except UpdateLockError as error:
        report = {"status": "skipped", "reason": "another_update_running", "error": str(error)}
    typer.echo(json.dumps(make_response("data.financial-detail-backfill", report), ensure_ascii=False, indent=2, default=str))

@data_app.command("business-overview")
def data_business_overview(
    stocks: str = typer.Option("", "--stocks", help="只更新指定股票，逗号分隔"),
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多更新N只上市股票(0=全部)"),
    check_only: bool = typer.Option(False, "--check-only", help="只显示覆盖/队列状态，不抓取"),
) -> None:
    """低频业务概览更新 (reports/67 独立域)

    更新 company_profile / business_breakdown（东财 F10 独立源）。
    - 单股事务原子替换；失败保留旧值并写入独立 retry/missing
    - 不进入 stock_meta / indicator_snapshot / readiness，不阻断价格与筛选
    """
    from app.cli.protocol import make_response
    from app.core.business import BusinessOverviewUpdater
    from app.core.storage.update_lock import UpdateLockError, exclusive_update

    _, duck, sqlite = _database_context()
    updater = BusinessOverviewUpdater(duck=duck, sqlite=sqlite)
    if check_only:
        report = updater.status_report()
    else:
        try:
            with exclusive_update(duck.db_path):
                if stocks.strip():
                    codes = [code.strip() for code in stocks.split(",") if code.strip()]
                    report = updater.update_many(codes)
                else:
                    report = updater.update_all(max_stocks=max_stocks)
        except UpdateLockError as error:
            report = {"status": "skipped", "reason": "another_update_running", "error": str(error)}
    typer.echo(json.dumps(make_response("data.business-overview", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("treasury-curve")
def data_treasury_curve(
    backfill: bool = typer.Option(False, "--backfill", help="按关键期限回填全部历史"),
    tenors: str = typer.Option("", "--tenors", help="回填期限，逗号分隔（如 0.25,10）"),
    max_tenors: int = typer.Option(0, "--max-tenors", help="回填最多N个期限(0=全部)"),
    daily: bool = typer.Option(False, "--daily", help="抓取指定/当日曲线并 upsert"),
    work_date: str = typer.Option("", "--work-date", help="日终增量日期 YYYY-MM-DD（默认今天）"),
    check_only: bool = typer.Option(False, "--check-only", help="只显示覆盖/队列状态，不抓取"),
) -> None:
    """财政部国债收益率曲线更新 (reports/68 P3 独立基准域)

    - 历史回填：单期限一次请求（czbQueryYz），单期限事务原子替换。
    - 日终增量：czbQueryXy 单日全曲线 upsert；未来日期拒绝。
    - 失败保留旧值并写入独立 retry/missing；不进入 A 股表或 readiness。
    """
    from app.cli.protocol import make_response
    from app.core.treasury import TreasuryCurveUpdater

    _, duck, sqlite = _database_context()
    updater = TreasuryCurveUpdater(duck=duck, sqlite=sqlite)

    def _run_with_recompute(operation) -> dict:
        from app.core.update import IncrementalUpdater

        before = IncrementalUpdater(
            duck=duck, sqlite=sqlite,
        )._treasury_curve_fingerprint()
        result = operation()
        after = IncrementalUpdater(
            duck=duck, sqlite=sqlite,
        )._treasury_curve_fingerprint()
        result["curve_changed"] = before != after
        if result["curve_changed"]:
            result["snapshot_recompute"] = _recompute_snapshots(duck, sqlite)
        return result

    if check_only:
        report = updater.status_report()
    elif backfill:
        tenor_list = (
            [float(t.strip()) for t in tenors.split(",") if t.strip()]
            if tenors.strip() else None
        )
        report = _with_update_lock(
            duck,
            lambda: _run_with_recompute(
                lambda: updater.backfill(tenor_list, max_tenors=max_tenors),
            ),
        )
    elif daily:
        report = _with_update_lock(
            duck,
            lambda: _run_with_recompute(
                lambda: updater.update_daily(
                    [work_date] if work_date.strip() else None,
                ),
            ),
        )
    else:
        report = _with_update_lock(
            duck, lambda: _run_with_recompute(updater.refresh_if_due),
        )
    typer.echo(json.dumps(make_response("data.treasury-curve", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("funding")
def data_funding(
    stocks: str = typer.Option("", "--stocks", help="只更新指定股票，逗号分隔"),
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多更新N只上市股票(0=全部)"),
    batch_size: int = typer.Option(50, "--batch-size", help="每批N只后冷却(默认50)"),
    batch_cooldown: int = typer.Option(30, "--batch-cooldown", help="批间冷却秒数(默认30)"),
    check_only: bool = typer.Option(False, "--check-only", help="只显示覆盖/队列状态，不抓取"),
) -> None:
    """融资事件低频更新（数据补全：分红融资比指标的数据前置）

    更新 funding_events（IPO 首发 CNINFO + 增发/配股 东财 F10）。
    - 单股事务原子替换；失败保留旧值并写入独立 retry/missing
    - 防封纪律：东财仅 emweb host，限速 ≤2 req/s，批 50 + 冷却 30s
    - 有界续传：--max-stocks 每轮只处理前 N 只未覆盖股票
    """
    from app.cli.protocol import make_response
    from app.core.funding import FundingUpdater

    _, duck, sqlite = _database_context()
    updater = FundingUpdater(duck=duck, sqlite=sqlite)
    if check_only:
        report = updater.status_report()
    elif stocks.strip():
        codes = [code.strip() for code in stocks.split(",") if code.strip()]

        def _run_stocks() -> dict:
            before = {
                row["stock_code"]: row["amount"]
                for row in duck.read_query(
                    """SELECT stock_code, COALESCE(SUM(raise_funds), 0) AS amount
                       FROM funding_events GROUP BY stock_code"""
                )
            }
            result = updater.update_many(
                codes, batch_size=batch_size,
                batch_cooldown_seconds=float(batch_cooldown),
            )
            after = {
                row["stock_code"]: row["amount"]
                for row in duck.read_query(
                    """SELECT stock_code, COALESCE(SUM(raise_funds), 0) AS amount
                       FROM funding_events GROUP BY stock_code"""
                )
            }
            changed = sorted({
                code for code in set(before) | set(after)
                if before.get(code) != after.get(code)
            })
            result["changed_codes"] = changed
            succeeded = [
                code for code, outcome in (result.get("results") or {}).items()
                if isinstance(outcome, dict) and outcome.get("status") == "success"
            ]
            if result.get("status") in {"success", "partial"} and succeeded:
                result["snapshot_recompute"] = _recompute_snapshots(
                    duck, sqlite, succeeded,
                )
            return result

        report = _with_update_lock(duck, _run_stocks)
    else:
        def _run_all() -> dict:
            before = {
                row["stock_code"]: row["amount"]
                for row in duck.read_query(
                    """SELECT stock_code, COALESCE(SUM(raise_funds), 0) AS amount
                       FROM funding_events GROUP BY stock_code"""
                )
            }
            result = updater.update_all(max_stocks=max_stocks)
            after = {
                row["stock_code"]: row["amount"]
                for row in duck.read_query(
                    """SELECT stock_code, COALESCE(SUM(raise_funds), 0) AS amount
                       FROM funding_events GROUP BY stock_code"""
                )
            }
            changed = sorted({
                code for code in set(before) | set(after)
                if before.get(code) != after.get(code)
            })
            result["changed_codes"] = changed
            if changed and result.get("status") in {"success", "partial"}:
                result["snapshot_recompute"] = _recompute_snapshots(
                    duck, sqlite, changed,
                )
            return result

        report = _with_update_lock(duck, _run_all)
    typer.echo(json.dumps(make_response("data.funding", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("buyback")
def data_buyback(
    check_only: bool = typer.Option(False, "--check-only", help="只显示回购域状态，不抓取"),
) -> None:
    """回购/注销事件低频全量更新（2026-08-26，分红融资比广义分红数据补齐）

    东财股票回购明细单次全市场请求，原子替换 buyback_events。
    """
    from app.cli.protocol import make_response
    from app.core.buyback import BuybackUpdater
    from app.core.storage.update_lock import UpdateLockError, exclusive_update

    _, duck, sqlite = _database_context()
    updater = BuybackUpdater(duck=duck, sqlite=sqlite)
    if check_only:
        report = updater.status_report()
    else:
        try:
            with exclusive_update(duck.db_path):
                before = duck.read_query(
                    """SELECT stock_code, COALESCE(SUM(buyback_amount), 0) AS amount
                       FROM buyback_events GROUP BY stock_code"""
                )
                before_by_code = {row["stock_code"]: row["amount"] for row in before}
                report = updater.refresh_all()
                if report.get("status") == "success":
                    after = duck.read_query(
                        """SELECT stock_code, COALESCE(SUM(buyback_amount), 0) AS amount
                           FROM buyback_events GROUP BY stock_code"""
                    )
                    after_by_code = {row["stock_code"]: row["amount"] for row in after}
                    changed_codes = sorted({
                        code for code in set(before_by_code) | set(after_by_code)
                        if before_by_code.get(code) != after_by_code.get(code)
                    })
                    if changed_codes:
                        from app.core.indicators.calculator import IndicatorCalculator

                        calc_report = IndicatorCalculator(
                            duck=duck, sqlite=sqlite,
                        ).compute_snapshot_for_codes(changed_codes)
                        report["snapshot_recompute"] = calc_report
                    report["changed_codes"] = changed_codes
                    # 与自动更新 _refresh_buyback 同口径：成功后写节流标记，
                    # 下一轮自动更新不会在同一间隔内重复全市场请求。
                    sqlite.execute(
                        """INSERT INTO data_refresh_state (key, value, updated_at)
                           VALUES ('buyback_last_refresh', ?, ?)
                           ON CONFLICT(key) DO UPDATE SET
                             value=excluded.value, updated_at=excluded.updated_at""",
                        [datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()],
                    )
        except UpdateLockError as error:
            report = {"status": "skipped", "reason": "another_update_running", "error": str(error)}
    typer.echo(json.dumps(make_response("data.buyback", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("hk-dividends")
def data_hk_dividends(
    check_only: bool = typer.Option(False, "--check-only", help="只显示港股分红覆盖/队列状态，不抓取"),
    stocks: str = typer.Option("", "--stocks", help="只更新指定 A 股代码，逗号分隔（如 600941）"),
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多更新N只未覆盖的映射股票(0=全部)"),
    batch_size: int = typer.Option(50, "--batch-size", help="进度/日志分批大小(默认50)"),
) -> None:
    """港股分红历史更新（A+H 双地上市股票，总市场分红融资比数据前置）

    更新 hk_dividends（东财 datacenter 单股接口，源侧硬限速 ≤2 req/s）。
    - A 股代码经 app/core/ah_hk_mapping.py 映射到 5 位港股代码
    - 单股事务原子替换；失败保留旧值并写入 retry/missing
    - 独立低频域：不写 stock_meta / indicator_snapshot / readiness
    """
    from app.cli.protocol import make_response
    from app.core.hk_dividends import HKDividendUpdater

    _, duck, sqlite = _database_context()
    updater = HKDividendUpdater(duck=duck, sqlite=sqlite)
    if check_only:
        report = updater.status_report()
    elif stocks.strip():
        codes = [code.strip() for code in stocks.split(",") if code.strip()]

        def _run_stocks() -> dict:
            return updater.update_many(
                codes,
                batch_size=batch_size,
                refresh_mapping=True,
            )

        report = _with_update_lock(duck, _run_stocks)
    else:
        def _run_all() -> dict:
            return updater.update_all(
                max_stocks=max_stocks,
                refresh_mapping=True,
            )

        report = _with_update_lock(duck, _run_all)
    typer.echo(json.dumps(make_response("data.hk-dividends", report), ensure_ascii=False, indent=2, default=str))



@data_app.command("index-valuation")
def data_index_valuation(
    indexes: str = typer.Option("", "--indexes", help="指数代码，逗号分隔（默认 000300；--all-broad 覆盖）"),
    all_broad: bool = typer.Option(False, "--all-broad", help="更新乐咕全部 12 个宽基/红利指数"),
    sw_start: str = typer.Option("", "--sw-start", help="申万一级行业回填起始日 YYYYMMDD（与 --sw-end 一起用）"),
    sw_end: str = typer.Option("", "--sw-end", help="申万一级行业回填结束日 YYYYMMDD（与 --sw-start 一起用）"),
    check_only: bool = typer.Option(False, "--check-only", help="只显示覆盖状态，不抓取"),
) -> None:
    """指数估值低频更新（多指数 ERP 与 ETF 分位的数据前置）

    - 默认只更新沪深300（乐咕 PE/PB + 中证官网交叉）
    - --all-broad：更新乐咕 12 个宽基/红利指数
    - --sw-start/--sw-end：回填申万一级行业窗口（日度 PE/PB，2006+）
    - 每日 1 次节流；主源失败保留旧值并登记 retry；交叉失败不阻断主源落库
    """
    from app.cli.protocol import make_response
    from app.core.index_valuation import IndexValuationUpdater

    _, duck, sqlite = _database_context()
    updater = IndexValuationUpdater(duck=duck, sqlite=sqlite)
    if check_only:
        report = updater.status_report()
    elif sw_start.strip() or sw_end.strip():
        if not (sw_start.strip() and sw_end.strip()):
            typer.echo("--sw-start 与 --sw-end 必须同时提供", err=True)
            raise typer.Exit(code=2)
        report = _with_update_lock(
            duck, lambda: updater.update_sw_industries(sw_start.strip(), sw_end.strip()),
        )
    else:
        code_list = None
        if all_broad:
            from app.core.index_valuation import BROAD_INDEX_CODES
            code_list = list(BROAD_INDEX_CODES)
        elif indexes.strip():
            code_list = [c.strip() for c in indexes.split(",") if c.strip()]
        report = _with_update_lock(
            duck, lambda: updater.update_daily(code_list),
        )
    typer.echo(json.dumps(make_response("data.index-valuation", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("capital-history")
def data_capital_history(
    stocks: str = typer.Option("", "--stocks", help="只回填指定股票，逗号分隔"),
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多回填N只上市股票(0=全部)"),
    no_cross: bool = typer.Option(False, "--no-cross", help="跳过东财交叉核验"),
    cross_only: bool = typer.Option(
        False, "--cross-only",
        help="仅交叉核验：主链不重新抓取，直接读库中已有股本链重算 verified",
    ),
    batch_size: int = typer.Option(20, "--batch-size", help="每批N只，批间冷却(0=不分批)"),
    batch_cooldown: int = typer.Option(120, "--batch-cooldown", help="批间冷却秒数"),
    verbose: bool = typer.Option(False, "--verbose", help="逐股/逐批进度输出到 stderr"),
    check_only: bool = typer.Option(False, "--check-only", help="只显示覆盖/队列/交叉核验状态，不抓取"),
) -> None:
    """历史总股本链回填 (reports/68 P4)

    CNINFO p_stock2215 主链（半年/年报锚点 + 变动事件），东财 F10 近邻交叉核验；
    冲突区间 fail-closed；缺失日禁止当前股本或插值回填。
    --cross-only：交叉核验补强模式（STATUS 缺口 #7），东财批量约 46-50 次连续
    请求触发风控，务必配合 --batch-size/--batch-cooldown 使用。
    """
    from app.cli.protocol import make_response
    from app.core.capital import CapitalHistoryUpdater

    _, duck, sqlite = _database_context()
    updater = CapitalHistoryUpdater(duck=duck, sqlite=sqlite)
    if check_only:
        report = {
            "coverage": updater._coverage_all(),
            "cross": updater.cross_audit(),
        }
    elif stocks.strip():
        codes = [code.strip() for code in stocks.split(",") if code.strip()]

        def cb(code: str, outcome: dict) -> None:
            if verbose:
                print(
                    f"[{code}] {outcome.get('status')} "
                    f"cross={outcome.get('cross_status', '-')}",
                    file=__import__("sys").stderr, flush=True,
                )

        def _run_many() -> dict:
            result = updater.update_many(
                codes, cross_check=not no_cross, cross_only=cross_only,
                batch_size=batch_size, batch_cooldown_seconds=float(batch_cooldown),
                progress_cb=cb if verbose else None,
            )
            if result.get("status") in {"success", "partial"}:
                from app.core.statistics import StatisticsBuilder

                result["research_statistics_rebuild"] = StatisticsBuilder(
                    duck=duck, sqlite=sqlite,
                ).rebuild_incremental()
            return result

        report = _with_update_lock(duck, _run_many)
    else:
        def _run_all() -> dict:
            result = updater.update_all(
                max_stocks=max_stocks, cross_check=not no_cross, cross_only=cross_only,
                batch_size=batch_size, batch_cooldown_seconds=float(batch_cooldown),
            )
            if result.get("status") in {"success", "partial"}:
                from app.core.statistics import StatisticsBuilder

                result["research_statistics_rebuild"] = StatisticsBuilder(
                    duck=duck, sqlite=sqlite,
                ).rebuild_incremental()
            return result

        report = _with_update_lock(duck, _run_all)
    typer.echo(json.dumps(make_response("data.capital-history", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("research-statistics")
def data_research_statistics(
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多构建N只上市股票(0=全部)"),
    parallel: int = typer.Option(0, "--parallel", help="进程池并行数(0=串行；全量建议8)"),
) -> None:
    """历史研究统计域构建与原子发布 (reports/68 P4)

    PE/PB/TTM股息率/10年利差 × 1/3/5/10/全部窗口 × 分位/z-score；
    staging → 原子发布；覆盖与最小样本门槛不满足时该字段为 null + 原因码。
    --parallel: 全量构建可用多进程并行（只读分析，发布仍主进程原子完成）。
    """
    from app.cli.protocol import make_response
    from app.core.statistics import StatisticsBuilder

    _, duck, sqlite = _database_context()
    report = _with_update_lock(
        duck, lambda: StatisticsBuilder(duck=duck, sqlite=sqlite).rebuild_all(
            max_stocks=max_stocks, parallel=parallel,
        ),
    )
    typer.echo(json.dumps(make_response("data.research-statistics", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("replenish_missing_core_data")
def data_replenish_missing_core_data(
    max_stocks: int = typer.Option(0, "--max-stocks", min=0, help="最多补齐 N 只股票，0=全部缺项"),
) -> None:
    """Only fetch listed stocks missing snapshot-required prices or financial fields."""
    from app.cli.protocol import make_response
    from app.core.update import IncrementalUpdater

    _, duck, sqlite = _database_context()

    def _run() -> dict:
        updater = IncrementalUpdater(duck=duck, sqlite=sqlite)
        result = updater.replenish_missing_core_data(max_stocks)
        completed = result.get("completed_codes", [])
        if completed:
            result["snapshot_recompute"] = _recompute_snapshots(
                duck, sqlite, completed,
            )
        return result

    result = _with_update_lock(duck, _run)
    typer.echo(
        json.dumps(
            make_response("data.replenish_missing_core_data", result),
            ensure_ascii=False,
            indent=2,
            # C13修复(报告41): 路径对象相对化/取文件名，不在 CLI 输出泄露绝对路径
            default=_sanitize_path_json,
        )
    )


@data_app.command("backfill-prices")
def data_backfill_prices(
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多处理N只股票(0=全部)"),
    skip_complete: bool = typer.Option(True, "--skip-complete", help="跳过已有充足历史的股票"),
    no_dividends: bool = typer.Option(False, "--no-dividends", help="跳过分红回填"),
) -> None:
    """历史价格回填 (PRD §6.1 D4: 上市以来全部可得数据)

    将 price_daily 从"近5年"扩展到"上市以来全部"。
    同时回填 dividends 送股/转增字段。
    """
    from app.cli.protocol import make_response
    from app.core.backfill import PriceBackfiller

    _, duck, sqlite = _database_context()
    backfiller = PriceBackfiller(duck=duck, sqlite=sqlite)

    def _run() -> dict:
        result = backfiller.run_full_backfill(
            skip_if_complete=skip_complete,
            max_stocks=max_stocks,
            fetch_dividends=not no_dividends,
        )
        if result.get("status") in {"success", "partial"}:
            result["snapshot_recompute"] = _recompute_snapshots(duck, sqlite)
            from app.core.statistics import StatisticsBuilder

            result["research_statistics_rebuild"] = StatisticsBuilder(
                duck=duck, sqlite=sqlite,
            ).rebuild_incremental()
        return result

    report = _with_update_lock(duck, _run)
    typer.echo(json.dumps(make_response("data.backfill_prices", report), ensure_ascii=False, indent=2, default=str))


# ─── 自动更新控制 (PRD §7.3, §16.1) ───────────────────────────────

auto_update_app = typer.Typer(help="自动更新控制（开关/立即更新/暂停/继续/状态）")
data_app.add_typer(auto_update_app, name="auto-update")


def _auto_update_controller():
    from app.core.auto_update import AutoUpdateController

    _, duck, sqlite = _database_context()
    return AutoUpdateController(duck=duck, sqlite=sqlite)


@auto_update_app.command("status")
def auto_update_status() -> None:
    """查询自动更新状态（网页只读展示同源数据）"""
    from app.cli.protocol import make_response
    from app.core.auto_update import read_persisted_auto_update_status

    # 只读查询：禁止走 _auto_update_controller() 的 schema 初始化路径。
    # schema v17 的幂等初始化会扫描 raw_response_archive_all 视图，
    # 在默认 DuckDB 内存预算下 OOM（2026-09-02 体检发现）。
    sqlite = _sqlite_store(initialize=False)
    payload = read_persisted_auto_update_status(sqlite)
    typer.echo(json.dumps(make_response("data.auto-update.status", payload), ensure_ascii=False, indent=2, default=str))


@auto_update_app.command("enable")
def auto_update_enable() -> None:
    """开启自动更新（默认行为，PRD §7.3）"""
    from app.cli.protocol import make_response

    controller = _auto_update_controller()
    typer.echo(json.dumps(make_response("data.auto-update.enable", controller.enable()), ensure_ascii=False, indent=2, default=str))


@auto_update_app.command("disable")
def auto_update_disable() -> None:
    """关闭自动更新（改为完全手动模式）"""
    from app.cli.protocol import make_response

    controller = _auto_update_controller()
    typer.echo(json.dumps(make_response("data.auto-update.disable", controller.disable()), ensure_ascii=False, indent=2, default=str))


def _auto_update_qfq_only_once(
    controller: Any, *, max_stocks: int = 0,
) -> dict[str, Any] | None:
    """`data auto-update run --qfq-only` 的一轮：只补 qfq + 受影响指标重算。

    透传链路（2026-12-08）：CLI ``--qfq-only`` → 构造 ``IncrementalUpdater`` 并把
    ``updater.qfq_only = True`` → ``prices_step.run_qfq_only_cycle()`` →
    ``update_prices_incremental(qfq_only=True)``（**不再重抓已达标**的 raw：
    ``latest_raw_date >= end_date`` 且血缘齐备的股票只补 qfq；raw 真有缺口或
    raw 血缘缺失的股票照样抓 raw，见 `prices_step.fetch_one` 的 P1-3 注释）。

    返回值语义（调用方据此决定是否回落）：

    * ``dict`` —— 快路径跑完了（``status`` 照常 success/partial/skipped）；
    * ``None`` —— **这条快路径没走通，必须回落整轮**（导入失败 / 属性透传失败 /
      加锁或执行异常）。绝不能因为快路径出错而让 qfq 补不上；
    * ``{"status": "skipped", "reason": "another_update_running"}`` —— 另一更新
      正在写。这是**唯一**不回落的情况：回落只会被同一把锁再拒一次，还会多
      打一遍 WARNING。

    2026-12-08 复审 P1-2：``max_stocks`` **原样透传**到 ``run_qfq_only_cycle``
    （旧实现把它写死成 0，于是 ``--max-stocks 5 --qfq-only`` 会静默变成对全市场
    写 qfq）。qfq-only 轮的选股集仍是"谁缺 qfq"，``max_stocks`` 只在稳定排序
    （``ORDER BY stock_code``）之后截断前 N 只 —— 语义与整轮的 `--max-stocks`
    一致，绝不静默忽略。
    """
    log = logging.getLogger(__name__)
    try:
        from app.core.storage.update_lock import UpdateLockError, exclusive_update
        from app.core.update import IncrementalUpdater
        from app.core.update_parts import prices_step
    except Exception as error:  # noqa: BLE001 - 依赖导入失败也必须回落整轮
        log.warning("--qfq-only 依赖导入失败，回落到整轮更新: %s", error)
        return None
    try:
        duck, sqlite = controller.duck, controller.sqlite
        updater = IncrementalUpdater(duck=duck, sqlite=sqlite)
        # 透传落点：prices_step 只认 owner 上的这个标记（读不到就是普通整轮）。
        updater.qfq_only = True
        with exclusive_update(
            duck.db_path,
            on_stale_lock=updater._reconcile_crashed_incremental_jobs,
        ):
            report = prices_step.run_qfq_only_cycle(updater, max_stocks=max_stocks)
        if not isinstance(report, dict) or not report.get("steps"):
            raise RuntimeError(f"qfq-only 轮没有返回步骤报告: {report!r}")
        return report
    except UpdateLockError as error:
        log.warning("--qfq-only 轮让路：另一更新正在运行（%s）", error)
        return {
            "status": "skipped",
            "reason": "another_update_running",
            "error": str(error),
        }
    except Exception as error:  # noqa: BLE001 - 快路径的任何失败都必须回落整轮
        log.warning("--qfq-only 透传/执行失败，回落到整轮更新: %s", error)
        return None


@auto_update_app.command("run")
def auto_update_run(
    max_stocks: int = typer.Option(0, "--max-stocks", help="最多更新N只股票(0=全部)"),
    qfq_only: bool = typer.Option(
        False,
        "--qfq-only",
        help="只补 qfq（不重抓 raw、不跑其它步骤）；默认关闭 = 原样整轮",
    ),
) -> None:
    """立即执行一次自动更新（等价手动触发）"""
    _configure_update_logging()
    from app.cli.protocol import make_response

    controller = _auto_update_controller()
    # `--qfq-only`（默认关闭）：先走"只补 qfq"的窄路径；它返回 None（= 透传/
    # 执行没走通）时**回落旧行为**（整轮 run_once），命令名与语义不变。
    report = (
        _auto_update_qfq_only_once(controller, max_stocks=max_stocks)
        if qfq_only
        else None
    )
    if report is None:
        report = controller.run_once(max_stocks=max_stocks)
    # 自动更新子进程跑的就是这条命令，它的 stdout 被父进程重定向成
    # auto-update-child.log（父进程只读 exit code，不解析这段 JSON）。
    # 所以这里也必须压掉逐股 results —— reports/197 §4 的 61% 噪音就是
    # 这份 indent=2 报告；command 名与 error_code 语义不变。
    typer.echo(json.dumps(
        make_response("data.auto-update.run", _compact_update_report(report)),
        ensure_ascii=False, indent=2, default=str,
    ))


@auto_update_app.command("pause")
def auto_update_pause() -> None:
    """暂停自动更新推进"""
    from app.cli.protocol import make_response

    controller = _auto_update_controller()
    typer.echo(json.dumps(make_response("data.auto-update.pause", controller.pause()), ensure_ascii=False, indent=2, default=str))


@auto_update_app.command("resume")
def auto_update_resume() -> None:
    """继续自动更新推进"""
    from app.cli.protocol import make_response

    controller = _auto_update_controller()
    typer.echo(json.dumps(make_response("data.auto-update.resume", controller.resume()), ensure_ascii=False, indent=2, default=str))


@data_app.command("compute_indicators")
def data_compute_indicators() -> None:
    """计算全部内建指标并写入 indicator_snapshot 表 (PRD §10)"""
    from app.cli.protocol import make_response
    from app.core.indicators.calculator import IndicatorCalculator

    _, duck, sqlite = _database_context()
    calc = IndicatorCalculator(duck=duck, sqlite=sqlite)
    report = _with_update_lock(duck, calc.compute_snapshot_for_all)

    typer.echo(json.dumps(make_response("data.compute_indicators", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("compute-extended-indicators")
def data_compute_extended_indicators(
    codes: str = typer.Option("", "--codes", help="只重建指定股票代码，逗号分隔（默认全部）"),
) -> None:
    """构建扩展指标域 indicator_ext（周转率 / 自由现金流 / 杠杆，schema v25）

    - 独立低频域，不写 `indicator_snapshot` 主链，不影响 readiness 门禁
    - 依赖 cash_flow_indirect（折旧摊销）与 cash_flow_activity（资本支出）；
      输入缺失时对应列为 NULL，不做估算
    - 口径裁定见 `config/csmar_field_verdict.json`
    """
    from app.cli.protocol import make_response
    from app.core.indicators.extended import ExtendedIndicatorBuilder

    paths, duck, _sqlite = _database_context()
    builder = ExtendedIndicatorBuilder(duck=duck, paths=paths)
    code_list = [c.strip() for c in codes.split(",") if c.strip()] or None
    report = builder.build(codes=code_list)

    typer.echo(json.dumps(make_response("data.compute_extended_indicators", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("compute-roce")
def data_compute_roce() -> None:
    """构建已动用资本回报率 ROCE 域（schema v42，reports/130）

    口径 C：`已动用资本 = 总资产 − 流动负债`（= 净营运资本 + 全部长期资产），
    `EBIT = 利润总额 + 财务费用`，只取**年报**，单年 ROCE = EBIT ÷ 平均已动用资本。

    - 写入 `roce_history`（每股每年一行）并刷新 `indicator_snapshot.roce_*` 五列；
    - 快照值 = 最近 5 / 10 个有效年报 ROCE 的**中位数**（书中「历史 ROCE」用法）；
    - **不设任何比例护栏**：资本占用 ≤ 0 时 ROCE 无定义（除法不成立），
      历史表 `status` 如实标注，CE 原值保留可复核；
    - 口径依据见 `app/core/indicators/roce.py` 模块 docstring。
    """
    from app.cli.protocol import make_response
    from app.core.indicators.roce import RoceBuilder

    paths, duck, _sqlite = _database_context()
    report = RoceBuilder(duck=duck, paths=paths).build()

    typer.echo(json.dumps(make_response("data.compute_roce", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("industry-history")
def data_industry_history(
    import_csmar: bool = typer.Option(False, "--import-csmar", help="从 CSMAR C17 原始包导入 2012 证监会口径行业历史"),
    refresh_csrc: bool = typer.Option(False, "--refresh-csrc", help="从证监会接口增量刷新历史（需先有 stock_meta 分类）"),
    show: str = typer.Option("", "--show", help="打印某只股票的行业变更时间线，如 --show 600519"),
    yes: bool = typer.Option(False, "--yes", help="确认写库（默认 dry-run）"),
    max_rows: int = typer.Option(0, "--max-rows", help="只处理前 N 行（抽样验证用）"),
) -> None:
    """行业变更历史（reports/119 P2-2 / reports/122 §2.1 J3）

    背景：库里此前只有"现在"的行业，回测用当前行业解释过去 = 未来信息。
    CSMAR 原始包每个报告期带 `Indcd`（2012 证监会标准，止于 2023-03-31），
    证监会接口每条带 `as_of_date`（变更日期）——旧实现把后者压平成当前值。

    - `--import-csmar`：读 `额外资料/C17 .../原始数据（dta格式）/偿债能力/FI_T1.dta`
    - `--refresh-csrc`：读 `stock_meta` 里已有分类的股票，重新拉变更历史
    - `--show`：只读查询，不需要 `--yes`
    """
    from app.cli.protocol import make_response
    from app.core import industry_history as ih

    _paths, duck, _sqlite = _database_context()
    if show:
        timeline = ih.read_industry_timeline(duck, show)
        typer.echo(json.dumps(
            make_response("data.industry_history", {"stock_code": show, "timeline": timeline}),
            ensure_ascii=False, indent=2, default=str,
        ))
        return
    reports: dict[str, Any] = {}
    if import_csmar:
        reports["csmar"] = ih.import_csmar_industry_history(
            duck, dry_run=not yes, max_rows=max_rows,
        )
    if refresh_csrc:
        from app.core.adapters.base import FetchRequest
        from app.core.adapters.manager import AdapterManager

        codes = [
            row["stock_code"]
            for row in duck.read_query(
                "SELECT stock_code FROM stock_meta WHERE is_listed IS TRUE AND csrc_l1 IS NOT NULL"
            )
        ]
        records: list[dict[str, Any]] = []
        manager = AdapterManager()
        for index in range(0, len(codes), 100):
            chunk = codes[index:index + 100]
            result = manager.fetch(FetchRequest(data_type="csrc_industry", stock_codes=chunk))
            records.extend(result.data or [])
        reports["csrc"] = {
            "records": len(records),
            "written": 0 if not yes else ih.upsert_csrc_history(duck, records)["written"],
            "dry_run": not yes,
        }
    if not reports:
        typer.echo("请指定 --import-csmar / --refresh-csrc / --show 之一", err=True)
        raise typer.Exit(code=2)
    typer.echo(json.dumps(
        make_response("data.industry_history", reports),
        ensure_ascii=False, indent=2, default=str,
    ))


@data_app.command("report-metadata")
def data_report_metadata(
    import_csmar: bool = typer.Option(False, "--import-csmar", help="从 CSMAR 原始包导入报表类型/更正标记"),
    yes: bool = typer.Option(False, "--yes", help="确认写库（默认 dry-run）"),
    max_rows: int = typer.Option(0, "--max-rows", help="只处理前 N 行（抽样验证用）"),
) -> None:
    """报告元数据（Typrep 合并/母公司、IfCorrect 更正标记、DeclareDate 更正披露日）

    背景：这三个字段在导入时被整体丢弃，导致 PRD 的 as_reported vs
    latest_restated 语义无法落地。本命令只存标记，不存数值（数值仍在三表里）。
    """
    from app.cli.protocol import make_response
    from app.core import industry_history as ih

    _paths, duck, _sqlite = _database_context()
    if not import_csmar:
        typer.echo("请指定 --import-csmar", err=True)
        raise typer.Exit(code=2)
    report = ih.import_csmar_report_metadata(duck, dry_run=not yes, max_rows=max_rows)
    typer.echo(json.dumps(
        make_response("data.report_metadata", report),
        ensure_ascii=False, indent=2, default=str,
    ))


@data_app.command("cross-check-archive")
def data_cross_check_archive() -> None:
    """用历史归档域的独立实现，核验本项目自算指标（可重复执行的正确性哨兵）

    - 归档域保存着外部数据包用**自己的算法**算出的同概念数值；
      两者按 (股票, 报告期) 逐行比对，一致率即自算实现的独立证据
    - 一致率 < 85% 的概念会被标记为 needs_review（提示复核，不是失败）
    - 2026-09-20 系统性审查发现：18 张归档域此前**零业务引用**（导入了但没人读），
      本命令把它们变成持续有效的核验机制
    """
    from app.cli.protocol import make_response
    from app.core.quality.archive_crosscheck import run_crosscheck

    _paths, duck, _sqlite = _database_context()
    report = run_crosscheck(duck)
    typer.echo(json.dumps(
        make_response("data.cross_check_archive", report.as_dict()),
        ensure_ascii=False, indent=2, default=str,
    ))


@data_app.command("report-dates")
def data_report_dates(
    code: str = typer.Option("", "--code", help="股票代码；留空则只打印公布日域覆盖概况"),
    as_of: str = typer.Option("", "--as-of", help="观察日 YYYY-MM-DD；留空取今天"),
) -> None:
    """查询「当时可见」年报口径（point-in-time，年度频率）

    - 回答「在 as_of 这一天，投资者能看到的最新一份年报是哪一期」
    - 数据来源：financial_report_dates（历史归档，74,509 条）
    - **仅年度频率**：不提供季报/中报公布日；缺失即返回无记录，不做推断
    """
    from datetime import date as _date

    from app.cli.protocol import make_response
    from app.core.point_in_time import coverage, latest_visible_annual, was_visible

    _, duck, _sqlite = _database_context()
    result: dict = {"coverage": coverage(duck)}
    if code:
        as_of_date = _date.fromisoformat(as_of) if as_of else cn_today()
        visible = latest_visible_annual(duck, code, as_of_date)
        result["query"] = {
            "stock_code": code,
            "as_of": str(as_of_date),
            "visible_annual_period": str(visible.report_date) if visible else None,
            "announce_date": str(visible.announce_date) if visible else None,
            "days_since_announce": visible.days_since_announce if visible else None,
            "is_stale": visible.is_stale if visible else None,
            "note": "仅有年报公布日；未登记公布日的报告期不参与判定",
        }
        if visible:
            result["query"]["that_period_was_visible"] = was_visible(
                duck, code, visible.report_date, as_of_date
            )
    typer.echo(json.dumps(make_response("data.report_dates", result), ensure_ascii=False, indent=2, default=str))


# ─── DSL/复合指标命令 (PRD §16.1, §11.5) ─────────────────────────

indicator_app = typer.Typer(help="复合指标管理 (DSL)")
app.add_typer(indicator_app, name="indicator")


@indicator_app.command("create")
def indicator_create(
    name: str = typer.Argument(..., help="指标名称 (英文标识符)"),
    expression: str = typer.Argument(..., help="DSL 表达式"),
    description: str = typer.Option("", "--desc", help="中文描述"),
    direction: str = typer.Option("none", "--dir", help="higher_is_better/lower_is_better/none"),
) -> None:
    """创建复合指标草稿 (PRD §11.5 DL13)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    engine = _dsl_engine()
    result = engine.create(name, expression, description, direction)
    typer.echo(json.dumps(make_response("indicator.create", result), ensure_ascii=False, indent=2))


@indicator_app.command("validate")
def indicator_validate(
    name: str = typer.Argument(...),
    version: int = typer.Argument(...),
) -> None:
    """校验复合指标"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    engine = _dsl_engine()
    result = engine.validate(name, version)
    typer.echo(json.dumps(make_response("indicator.validate", result), ensure_ascii=False, indent=2, default=str))


@indicator_app.command("preview_single")
def indicator_preview_single(
    name: str = typer.Argument(...),
    version: int = typer.Argument(...),
    stock_code: str = typer.Argument(...),
) -> None:
    """单股预览"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    engine = _dsl_engine()
    result = engine.preview_single(name, version, stock_code)
    typer.echo(json.dumps(make_response("indicator.preview_single", result), ensure_ascii=False, indent=2, default=str))


@indicator_app.command("preview_sample")
def indicator_preview_sample(
    name: str = typer.Argument(...),
    version: int = typer.Argument(...),
    limit: int = typer.Option(10, "--limit"),
) -> None:
    """小样本预览"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    engine = _dsl_engine()
    result = engine.preview_sample(name, version, limit)
    typer.echo(json.dumps(make_response("indicator.preview_sample", result), ensure_ascii=False, indent=2, default=str))


@indicator_app.command("publish")
def indicator_publish(
    name: str = typer.Argument(...),
    version: int = typer.Argument(...),
) -> None:
    """发布复合指标 (PRD §11.5 DL14: 不可变更)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    engine = _dsl_engine()
    result = engine.publish(name, version)
    typer.echo(json.dumps(make_response("indicator.publish", result), ensure_ascii=False, indent=2, default=str))


@indicator_app.command("list")
def indicator_list() -> None:
    """列出所有复合指标"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    engine = _dsl_engine()
    result = engine.list_all()
    typer.echo(json.dumps(make_response("indicator.list", result), ensure_ascii=False, indent=2, default=str))


@indicator_app.command("discover")
def indicator_discover(
    what: str = typer.Argument("all", help="fields/indicators/functions/reason_codes/all"),
) -> None:
    """发现可用字段/指标/函数/原因码 (PRD §16.1 CL4)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    engine = _dsl_engine()

    if what == "all":
        result = {
            "fields": engine.discover_fields(),
            "indicators": engine.discover_indicators(),
            "functions": engine.discover_functions(),
            "reason_codes": engine.discover_reason_codes(),
        }
    elif what == "fields":
        result = {"fields": engine.discover_fields()}
    elif what == "indicators":
        result = {"indicators": engine.discover_indicators()}
    elif what == "functions":
        result = {"functions": engine.discover_functions()}
    elif what == "reason_codes":
        result = {"reason_codes": engine.discover_reason_codes()}
    else:
        result = {"error": f"unknown: {what}"}

    typer.echo(json.dumps(make_response("indicator.discover", result), ensure_ascii=False, indent=2))


def _data_quality_for_cli(duck, sqlite) -> tuple[dict, bool]:
    """Read-only data-quality payload that is safe while auto-update writes.

    A full build during the update window can observe a half-written universe and
    report false “not ready”. Prefer the persistent screening readiness decision
    when a write lock is active; otherwise run the authoritative full build.
    """
    from app.core.data_quality import (
        build_data_quality_status,
        load_screening_readiness_cache,
        read_cached_data_readiness,
        screening_readiness_cache_key,
    )
    from app.core.storage.update_lock import any_write_lock_active

    lock_active = any_write_lock_active(duck.db_path)
    fingerprint = screening_readiness_cache_key(duck, sqlite)
    decision = (
        load_screening_readiness_cache(sqlite, fingerprint, allow_stale=True)
        if fingerprint
        else None
    )
    if lock_active:
        readiness = (decision or {}).get("readiness") or read_cached_data_readiness(sqlite)
        if readiness is not None:
            return {
                "minimum_data_readiness": readiness,
                "warning_codes": (decision or {}).get("warning_codes") or [],
                "cached": True,
            }, True
    return build_data_quality_status(duck, sqlite), False


@data_app.command("source-audit-archive")
def data_source_audit_archive(
    before: str = typer.Option(..., "--before", help="归档 report_date 早于该日期的审计行 (YYYY-MM-DD)"),
    batch_size: int = typer.Option(50_000, "--batch-size", min=1_000, max=500_000),
    max_batches: int = typer.Option(0, "--max-batches", min=0),
    check_only: bool = typer.Option(False, "--check-only"),
) -> None:
    """source_audit 冷热分离：把历史审计行移入 source_audit_archive。

    日常 readiness/lineage 只扫描热表；历史排查经 source_audit_all 视图。
    每个批次一个独立 DuckDB 事务，Web 请求在批次之间可继续读取。
    """
    from datetime import date as _date

    from app.cli.protocol import make_response
    from app.core.source_audit_archive import archive_before, read_archive_state

    try:
        cutoff = _date.fromisoformat(before)
    except ValueError as error:
        typer.echo(json.dumps(make_response(
            "data.source-audit-archive", error_code="E005",
            error_message="invalid_before_date", data={"detail": str(error)},
        ), ensure_ascii=False, indent=2, default=str))
        raise typer.Exit(code=2) from error

    duck, sqlite = _database_stores()
    if check_only:
        rows = duck.read_query(
            "SELECT COUNT(*) AS c FROM source_audit WHERE report_date < ?",
            [before],
        )
        state = read_archive_state(sqlite)
        typer.echo(json.dumps(make_response(
            "data.source-audit-archive",
            {"check": True, "eligible_rows": rows[0]["c"], "before": before, "state": state},
        ), ensure_ascii=False, indent=2, default=str))
        return

    def _run() -> dict:
        return archive_before(duck, sqlite, cutoff, batch_size=batch_size, max_batches=max_batches)

    report = _with_update_lock(duck, _run)
    typer.echo(json.dumps(make_response("data.source-audit-archive", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("status")
def data_status() -> None:
    """查看数据覆盖状态"""
    from app.core.config import Config

    Config.load()
    from app.cli.protocol import make_response
    duck, sqlite = _database_stores(initialize=False)

    stock_count = duck.read_query("SELECT COUNT(*) as cnt FROM stock_meta WHERE is_listed IS TRUE")
    raw_count = duck.read_query(
        """SELECT COUNT(DISTINCT price.stock_code) as cnt FROM price_daily_raw price
           JOIN stock_meta stock ON stock.stock_code = price.stock_code
           WHERE stock.is_listed IS TRUE"""
    )
    qfq_count = duck.read_query(
        """SELECT COUNT(DISTINCT price.stock_code) as cnt FROM price_daily_qfq price
           JOIN stock_meta stock ON stock.stock_code = price.stock_code
           WHERE stock.is_listed IS TRUE"""
    )
    bs_count = duck.read_query(
        """SELECT COUNT(DISTINCT statement.stock_code) as cnt FROM balance_sheet statement
           JOIN stock_meta stock ON stock.stock_code = statement.stock_code
           WHERE stock.is_listed IS TRUE"""
    )
    ic_count = duck.read_query(
        """SELECT COUNT(DISTINCT statement.stock_code) as cnt FROM income_statement statement
           JOIN stock_meta stock ON stock.stock_code = statement.stock_code
           WHERE stock.is_listed IS TRUE"""
    )
    cf_count = duck.read_query(
        """SELECT COUNT(DISTINCT statement.stock_code) as cnt FROM cash_flow statement
           JOIN stock_meta stock ON stock.stock_code = statement.stock_code
           WHERE stock.is_listed IS TRUE"""
    )
    retry_count = sqlite.query("SELECT COUNT(*) as cnt FROM retry_list")
    # 2026-11-12 P1（契约 §3）：missing_count 只有一个口径——可行动缺口
    # （resolved_at IS NULL），与状态页/update.py 共用同一函数。此前这里用
    # 裸 COUNT(*) 把已解决行也算进去，报 11,823 vs 状态页 162。
    from app.core.data_quality import actionable_missing_count

    missing_count = actionable_missing_count(sqlite)
    try:
        financial_detail_gap = [{"cnt": _financial_detail_gap_count(duck, sqlite)}]
    except Exception:
        financial_detail_gap = [{"cnt": -1}]
    business_overview_gap = duck.read_query(
        """SELECT COUNT(*) AS cnt FROM stock_meta m
           WHERE m.is_listed IS TRUE
             AND NOT EXISTS (SELECT 1 FROM company_profile p WHERE p.stock_code = m.stock_code)"""
    )

    data_quality_payload, _ = _data_quality_for_cli(duck, sqlite)

    data = {
        "stock_count": stock_count[0]["cnt"],
        "raw_price_count": raw_count[0]["cnt"],
        "qfq_price_count": qfq_count[0]["cnt"],
        "balance_sheet_count": bs_count[0]["cnt"],
        "income_statement_count": ic_count[0]["cnt"],
        "cash_flow_count": cf_count[0]["cnt"],
        "retry_count": retry_count[0]["cnt"],
        "missing_count": missing_count,
        "financial_detail_gap_count": (
            financial_detail_gap[0]["cnt"]
            if financial_detail_gap[0]["cnt"] >= 0 else "error"
        ),
        "business_overview_gap_count": business_overview_gap[0]["cnt"],
        "data_quality": data_quality_payload,
    }
    typer.echo(json.dumps(make_response("data.status", data), ensure_ascii=False, indent=2, default=str))


def _format_doctor_report(payload: dict) -> str:
    """把体检结果渲染成人能读的摘要（`--json` 之外的另一条出口）。

    为什么两种出口都要：人看的是"哪条规则、哪个域、该跑什么命令"；
    机器（自动更新 / CI / 另一个 agent）读的是结构化 findings。渲染时把
    suggestion 单独缩进一行，避免报告里出现"知道坏了但不知道跑什么"。
    """
    counts = payload.get("level_counts") or {}
    lines: list[str] = [
        (
            f"资产健康检查 run_id={payload.get('run_id')} "
            f"耗时 {payload.get('elapsed_ms')}ms | "
            f"P1 {counts.get('P1', 0)} / P2 {counts.get('P2', 0)} / P3 {counts.get('P3', 0)} "
            f"（预算 {(payload.get('budget') or {}).get('max_seconds')}s）"
        )
    ]
    findings = payload.get("findings") or []
    if not findings:
        lines.append("未发现异常。")
    for finding in findings:
        lines.append(
            f"[{finding.get('level')}] {finding.get('code')} "
            f"{finding.get('domain')}.{finding.get('field')} "
            f"metric={finding.get('metric')} threshold={finding.get('threshold')}"
        )
        lines.append(f"    {finding.get('detail')}")
        lines.append(f"    → {finding.get('suggestion')}")
    rules = payload.get("rules") or []
    warn_rules = [r for r in rules if r.get("status") in ("warn", "error")]
    if warn_rules:
        lines.append("命中规则: " + ", ".join(f"{r['code']}({r.get('findings')})" for r in warn_rules))
    for skipped in payload.get("skipped") or []:
        lines.append(f"跳过 {skipped.get('code')}: {skipped.get('reason')}")
    for failure in payload.get("errors") or []:
        lines.append(f"规则失败 {failure.get('code')}: {failure.get('error')}")
    history = payload.get("history") or {}
    if history:
        lines.append(
            f"覆盖率基线: {history.get('status')} rows={history.get('rows')} "
            f"run_id={history.get('run_id')} {history.get('reason') or ''}".rstrip()
        )
    p1_codes = payload.get("p1_codes") or []
    lines.append("P1 告警码: " + (", ".join(p1_codes) if p1_codes else "无"))
    return "\n".join(lines)


@data_app.command("doctor")
def data_doctor(
    json_output: bool = typer.Option(False, "--json", help="输出结构化 JSON（默认人类可读摘要）"),
    write_history: bool = typer.Option(
        False,
        "--write-history",
        help="把本轮字段覆盖率写入 field_coverage_history（下一轮环比的基线；唯一写路径）",
    ),
    fast: bool = typer.Option(
        False,
        "--fast",
        help="只跑廉价规则，跳过归档交叉核验（正式库约 31s）",
    ),
    max_seconds: float = typer.Option(
        0.0,
        "--max-seconds",
        help="整体时间预算（秒）；0 表示取配置 asset_health.max_seconds",
    ),
) -> None:
    """资产健康检查：把 reports/119 的人工审查结论固化成 12 条可复跑的规则

    - 12 条规则见 `app/core/quality/asset_health.py` 模块文档；P1 进
      `data_quality.warning_codes`，P2/P3 只进数据状态页与本命令输出
    - **只读**：默认不写库；`--write-history` 才写 `field_coverage_history`，
      且写前自检更新锁（更新进行中拒绝写基线）
    - 退出码：0 = 无 P1；1 = 有 P1（可直接用于自动更新后的门禁）
    """
    from app.cli.protocol import make_response
    from app.core.quality.asset_health import run_doctor

    duck, sqlite = _database_stores(initialize=False)
    payload = run_doctor(
        duck,
        sqlite,
        write_history=write_history,
        allow_expensive=not fast,
        max_seconds=max_seconds if max_seconds > 0 else None,
    )
    if json_output:
        typer.echo(json.dumps(
            make_response("data.doctor", payload), ensure_ascii=False, indent=2, default=str,
        ))
    else:
        typer.echo(_format_doctor_report(payload))
    raise typer.Exit(code=1 if (payload.get("level_counts") or {}).get("P1") else 0)


@app.command()
def status() -> None:
    """检查数据库连接状态"""
    from app.core.config import Config

    Config.load()
    from app.cli.protocol import make_response
    duck, sqlite = _database_stores(initialize=False)

    data: dict[str, Any] = {}
    try:
        tables = duck.read_query(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
        )
        data["duckdb"] = {"connected": True, "tables": len(tables)}
    except Exception as e:
        data["duckdb"] = {"connected": False, "error": str(e)}

    try:
        tables = sqlite.query(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        data["sqlite"] = {"connected": True, "tables": len(tables)}
    except Exception as e:
        data["sqlite"] = {"connected": False, "error": str(e)}

    typer.echo(json.dumps(make_response("status", data), ensure_ascii=False, indent=2, default=str))




# ─── discover 命令 (PRD §16.1 CL4, §16.2 CL6) ────────────────────

discover_app = typer.Typer(help="发现字段/指标/函数/原因码/能力")
app.add_typer(discover_app, name="discover")


@discover_app.command("schema")
def discover_schema() -> None:
    """获取 JSON schema"""
    from app.cli.protocol import get_schema, make_response
    schema = get_schema()
    response = make_response("discover.schema", data=schema)
    typer.echo(json.dumps(response, ensure_ascii=False, indent=2))


@discover_app.command("capabilities")
def discover_capabilities() -> None:
    """获取能力清单"""
    from app.cli.protocol import get_capabilities, make_response
    caps = get_capabilities()
    response = make_response("discover.capabilities", data=caps)
    typer.echo(json.dumps(response, ensure_ascii=False, indent=2))


@discover_app.command("examples")
def discover_examples() -> None:
    """获取示例"""
    from app.cli.protocol import get_examples, make_response
    examples = get_examples()
    response = make_response("discover.examples", data=examples)
    typer.echo(json.dumps(response, ensure_ascii=False, indent=2))


# ─── screening 命令 (PRD §16.1, M3遗留) ──────────────────────────

screening_app = typer.Typer(help="筛选规则管理")
app.add_typer(screening_app, name="screening")


@screening_app.command("run")
def screening_run(
    rule_id: int = typer.Argument(..., help="已保存规则 ID"),
    version: int = typer.Option(..., "--version", help="规则版本"),
    include_st: bool = typer.Option(False, "--include-st"),
    include_suspended: bool = typer.Option(False, "--include-suspended"),
    min_years: int = typer.Option(1, "--min-years"),
    strict_only: bool = typer.Option(False, "--strict-only"),
) -> None:
    """手动运行筛选 (PRD §12.2 SC8)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    from app.core.data_quality import screening_readiness
    from app.core.screening.engine import ScreeningEngine
    from app.web.api.screening import (
        _normalized_result_columns,
        _prepare_run_rule_and_locks,
    )

    _, duck, sqlite = _database_context()
    decision = screening_readiness(duck, sqlite)
    if not decision["ready"]:
        typer.echo(json.dumps(make_response(
            "screening.run",
            error_code="E002",
            error_message="screening_data_not_ready",
            data=decision,
        ), ensure_ascii=False))
        return
    rows = sqlite.query("SELECT rule_json, locked_indicators FROM screening_rules WHERE id = ? AND version = ?", [rule_id, version])
    if not rows:
        typer.echo(json.dumps(make_response("screening.run", error_code="E001", error_message="saved rule version not found"), ensure_ascii=False))
        return
    engine = ScreeningEngine(duck=duck, sqlite=sqlite)
    rule_dict = json.loads(rows[0]["rule_json"])
    locked_indicators = json.loads(rows[0]["locked_indicators"] or "{}")
    # 与 Web `/run` 共用同一条执行准备：空锁/非排名覆盖等历史行在这里补齐
    # 当前 published artifact，已有 immutable 锁（version/hash）永远优先。
    # 不在这里复制 suffix lookup 或空锁回退（R1）。
    try:
        rule_dict, locked_indicators = _prepare_run_rule_and_locks(
            sqlite, rule_dict, locked_indicators, None,
        )
    except ValueError as error:
        typer.echo(json.dumps(make_response(
            "screening.run", error_code="E001", error_message=str(error),
        ), ensure_ascii=False))
        return
    try:
        result = engine.run(
            rule=rule_dict,
            include_st=include_st,
            include_suspended=include_suspended,
            min_listing_years=min_years,
            strict_only=strict_only,
            locked_indicators=locked_indicators,
        )
    except ValueError as error:
        # 坏结构/未知字段照旧是错误：给可读 E001，不静默 skip 也不喷 traceback。
        typer.echo(json.dumps(make_response(
            "screening.run", error_code="E001", error_message=str(error),
        ), ensure_ascii=False))
        return
    for stock in result["results"]:
        stock["_entry_explanation"] = engine.generate_entry_explanation(stock, rule_dict.get("conditions", {}))
    from app.web.api.screening import _attach_result_report_dates
    _attach_result_report_dates(duck, result["results"])
    run_id = __import__("uuid").uuid4().hex
    sqlite.execute(
        """INSERT INTO screening_runs
           (run_id, rule_id, rule_version, result_json, columns_json, sort_json, data_date,
            base_pool_config, strict_only, confidence_summary)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            run_id, rule_id, version, json.dumps(result["results"], ensure_ascii=False, default=str),
            json.dumps(_normalized_result_columns(rule_dict.get("columns", [])), ensure_ascii=False),
            json.dumps(rule_dict.get("sort", []), ensure_ascii=False), result["data_date"],
            json.dumps({"include_st": include_st, "include_suspended": include_suspended, "min_listing_years": min_years}),
            strict_only, json.dumps({
                "strict_only": strict_only,
                "locked_indicators": locked_indicators,
                # F3修复: CLI 运行同样持久化截断状态与真实匹配数，
                # 与 web 路径对齐，保证 CLI run → save → web 导出带 _truncated 标注
                "truncated": bool(result.get("truncated")),
                "total": result.get("total"),
            }, ensure_ascii=False),
        ],
    )
    result["run_id"] = run_id
    typer.echo(json.dumps(make_response("screening.run", result), ensure_ascii=False, indent=2, default=str))


@screening_app.command("save_result")
def screening_save(
    title: str = typer.Argument(..., help="标题(必填)"),
    run_id: str = typer.Argument(..., help="服务端筛选运行 ID"),
) -> None:
    """保存筛选结果 (PRD §12.5 SC14-15)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    from app.core.data_quality import screening_readiness
    from app.web.api.screening import _normalized_result_columns

    _, duck, sqlite = _database_context()
    decision = screening_readiness(duck, sqlite)
    if not decision["ready"]:
        typer.echo(json.dumps(make_response(
            "screening.save_result", error_code="E002", error_message="screening_data_not_ready",
            data=decision,
        ), ensure_ascii=False))
        return
    if not title.strip():
        typer.echo(json.dumps(make_response("screening.save_result", error_code="E001", error_message="title is required"), ensure_ascii=False))
        return
    with sqlite.transaction() as conn:
        run = conn.execute("SELECT * FROM screening_runs WHERE run_id = ?", [run_id]).fetchone()
        if run is None:
            typer.echo(json.dumps(make_response("screening.save_result", error_code="E001", error_message="server screening run not found"), ensure_ascii=False))
            return
        # 2026-11-25：规则可以被删除，而运行日志行**保留**为审计（`delete_rule`
        # 有意留下悬空 `rule_id`，见 `app/web/api/screening.py::delete_rule`）。
        # 拿这种"所属规则已被删"的运行记录保存结果，会直接撞
        # `screening_results.rule_id` 的 FOREIGN KEY → 裸 IntegrityError 崩 CLI。
        # 与 web `POST /api/screening/save` 的 400 `run rule was deleted` 同口径：
        # 写入前先查一次规则行，缺失就中文提示 + 非 0 退出码，让用户重跑一次。
        live_rule = conn.execute(
            "SELECT 1 FROM screening_rules WHERE id = ?", [run["rule_id"]],
        ).fetchone()
        if live_rule is None:
            typer.echo(json.dumps(make_response(
                "screening.save_result",
                error_code="E001",
                error_message=(
                    "这条运行记录所属的规则已被删除，无法保存为结果；"
                    "请重新运行筛选后再保存。"
                ),
                data={"reason": "run_rule_deleted", "run_id": run_id},
            ), ensure_ascii=False))
            # 非 0 退出码：脚本/OpenCode 靠退出码判定这条命令没成功。
            # 事务里尚未 DML，rollback 后运行记录原样保留，用户仍可重跑。
            raise typer.Exit(code=1)
        stored_columns = _normalized_result_columns(json.loads(run["columns_json"] or "[]"))
        cursor = conn.execute(
            """INSERT INTO screening_results
               (title, rule_id, rule_version, data_date, result_json, columns_json, sort_json,
                confidence_summary, base_pool_config)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [title, run["rule_id"], run["rule_version"], run["data_date"], run["result_json"],
              json.dumps(stored_columns, ensure_ascii=False),
              run["sort_json"], run["confidence_summary"], run["base_pool_config"]],
        )
        result_id = cursor.lastrowid
        conn.execute("DELETE FROM screening_runs WHERE run_id = ?", [run_id])
    typer.echo(json.dumps(make_response("screening.save_result", {"status": "ok", "result_id": result_id}), ensure_ascii=False))


@screening_app.command("list")
def screening_list(limit: int = typer.Option(20, "--limit")) -> None:
    """列出已保存的筛选结果"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    # 2026-08-14 红队 P2-14：只读命令不得触发 schema 初始化/恢复接管
    sqlite = _sqlite_store(initialize=False)
    rows = sqlite.query(
        "SELECT id, title, data_date, created_at FROM screening_results ORDER BY created_at DESC LIMIT ?",
        [limit],
    )
    typer.echo(json.dumps(make_response("screening.list", {"results": rows, "count": len(rows)}), ensure_ascii=False, default=str))


# 08-13 单位 bug 影响的字段（reports/80 F3 簇 A/B/C）；规则里的条件值在
# 修复前按错误口径保存，需要人工复核另存。
_LEGACY_UNIT_FIELDS = frozenset({
    "ttm_dividend_yield", "div_yield_spread_0p25y", "div_yield_spread_0p5y",
    "div_yield_spread_1y", "div_yield_spread_2y", "div_yield_spread_3y",
    "div_yield_spread_5y", "div_yield_spread_7y", "div_yield_spread_10y",
    "div_yield_spread_30y", "turnover_rate", "net_profit_cagr3",
    "deducted_profit_cagr3", "deducted_profit_cagr5", "period_return",
    "annualized_volatility", "max_drawdown",
})


@screening_app.command("audit-legacy-unit-rules")
def screening_audit_legacy_unit_rules() -> None:
    """审计 08-13 单位 bug 期间保存的旧规则（技术债 T6）。"""
    from app.cli.protocol import make_response
    from app.web.api.screening import _normalized_result_columns

    def walk_fields(node) -> set[str]:
        fields: set[str] = set()
        if not isinstance(node, dict):
            return fields
        if "field" in node and isinstance(node["field"], str):
            fields.add(node["field"])
        if "right_field" in node and isinstance(node["right_field"], str):
            fields.add(node["right_field"])
        for value in node.values():
            if isinstance(value, dict):
                fields |= walk_fields(value)
            elif isinstance(value, list):
                for child in value:
                    fields |= walk_fields(child)
        return fields

    sqlite = _sqlite_store(initialize=False)
    rows = sqlite.query(
        "SELECT id, name, version, status, created_at, rule_json FROM screening_rules "
        "WHERE created_at < ? ORDER BY created_at",
        ["2026-08-14T12:00:00"],
    )
    affected: list[dict] = []
    for row in rows:
        try:
            rule = json.loads(row["rule_json"])
        except Exception:
            continue
        fields = walk_fields(rule.get("conditions")) | {
            item.get("field", "") for item in (rule.get("sort") or [])
        } | set(_normalized_result_columns(rule.get("columns") or []))
        hits = sorted(fields & _LEGACY_UNIT_FIELDS)
        if hits:
            affected.append({
                "id": row["id"], "name": row["name"], "version": row["version"],
                "status": row["status"], "created_at": row["created_at"],
                "legacy_unit_fields": hits,
            })
    typer.echo(json.dumps(make_response("screening.audit-legacy-unit-rules", {
        "affected_rule_count": len(affected),
        "rules": affected,
        "note": "请对命中的规则复核条件值并另存为新版本；字段含义见 reports/80 F3。",
    }), ensure_ascii=False, indent=2, default=str))


# ─── override 命令 (PRD §9.5, §16.1) ─────────────────────────────

override_app = typer.Typer(help="人工覆写管理")
app.add_typer(override_app, name="override")


@override_app.command("list_conflicts")
def override_list() -> None:
    """查看来源冲突"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    # P2-14：只读查询不得初始化 schema/接管恢复
    duck = _duck_store(initialize=False)
    try:
        rows = duck.read_query(
            "SELECT stock_code, field_name, source, value, confidence "
            "FROM source_audit WHERE confidence != 'strict' "
            "ORDER BY stock_code, field_name LIMIT 50"
        )
        typer.echo(json.dumps(make_response("override.list_conflicts", {"conflicts": rows, "count": len(rows)}), ensure_ascii=False, default=str))
    except Exception as e:
        typer.echo(json.dumps(make_response("override.list_conflicts", {"error": str(e)}), ensure_ascii=False))


@override_app.command("submit")
def override_submit(
    stock_code: str = typer.Argument(...),
    field_name: str = typer.Argument(...),
    value: float = typer.Argument(...),
    reason: str = typer.Option("manual", "--reason"),
    report_date: str = typer.Option("", "--report-date"),
) -> None:
    """提交人工校正 (PRD §9.5 R7)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    sqlite = _sqlite_store()
    with sqlite.transaction() as conn:
        conn.execute(
            """INSERT INTO manual_overrides
               (stock_code, field_name, report_date, override_value, reason)
               VALUES (?, ?, ?, ?, ?)""",
            [stock_code, field_name, report_date or None, value, reason],
        )
    typer.echo(json.dumps(make_response("override.submit", {"status": "ok", "stock_code": stock_code, "field": field_name, "value": value}), ensure_ascii=False))


@override_app.command("revoke")
def override_revoke(
    override_id: int = typer.Argument(...),
) -> None:
    """撤销人工覆写 (PRD §9.5 R7: 可回滚)"""
    from datetime import UTC, datetime

    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    sqlite = _sqlite_store()
    # 2026-11-27 自查：这里原来是 `datetime.now()`（**朴素本地时间**），而同一个表的
    # `created_at` 走 `CURRENT_TIMESTAMP`（SQLite 给的是 **UTC**）——
    # 同一张表两列两种时间基准，日后并排展示必然重演"把 UTC 当本地"的误判
    # （我 2026-11-24 就因此把一轮 58 秒的更新误判成"卡了 8 小时"）。
    sqlite.execute(
        "UPDATE manual_overrides SET rolled_back_at = ? WHERE id = ?",
        [datetime.now(UTC).isoformat(), override_id],
    )
    typer.echo(json.dumps(make_response("override.revoke", {"status": "ok", "revoked": override_id}), ensure_ascii=False))


# ─── plan 命令 (PRD §16.3 CL10-11) ───────────────────────────────

plan_app = typer.Typer(help="危险操作两段式确认")
app.add_typer(plan_app, name="plan")


@plan_app.command("confirm")
def plan_confirm(plan_id: str = typer.Argument(...)) -> None:
    """确认危险操作 (PRD §16.3 CL11: 15分钟有效期)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import confirm_plan

    _, _, sqlite = _database_context()
    result = confirm_plan(plan_id, sqlite=sqlite)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


# ─── backup 命令 (PRD §18, §16.1) ────────────────────────────────

backup_app = typer.Typer(help="备份管理")
app.add_typer(backup_app, name="backup")


@backup_app.command("create")
def backup_create(
    password: str = typer.Option("", "--password", help="用户口令(加密个性化数据)"),
    prompt_password: bool = typer.Option(
        False,
        "--prompt-password",
        help="在隐藏输入提示中读取口令，避免将其写入命令行历史",
    ),
    target_dir: str = typer.Option("data/backup", "--target"),
) -> None:
    """创建全量备份 (PRD §18.3 AR9-10)

    --password: 提供口令则加密个性化数据并生成离线恢复密钥
    --prompt-password: 在隐藏输入提示中读取口令，不能与 --password 同时使用
    """
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    if password and prompt_password:
        raise typer.BadParameter("--password and --prompt-password cannot be used together")
    if prompt_password:
        password = typer.prompt("Backup password", hide_input=True, confirmation_prompt=True)

    mgr = _backup_manager()
    result = mgr.create_full_backup(
        user_password=password or None,
        target_dir=target_dir,
    )
    typer.echo(json.dumps(make_response("backup.create", result), ensure_ascii=False, indent=2, default=str))


@backup_app.command("restore")
def backup_restore(
    backup_path: str = typer.Argument(..., help="备份ZIP文件路径"),
    password: str = typer.Option("", "--password", help="用户口令(解密个性化数据)"),
    recovery_key: str = typer.Option("", "--recovery-key", help="离线恢复密钥(忘记口令时使用)"),
) -> None:
    """恢复备份 (PRD §18.2 AR5: 只能通过CLI, 两段式确认)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import create_plan

    # restore 是危险操作 → 必须两段式确认
    operation = "backup.restore"
    plan_summary = {
        "operation": operation,
        "backup_path": backup_path,
        "password_provided": bool(password),
        "recovery_key_provided": bool(recovery_key),
        "warning": "恢复将覆盖当前数据，请确保Web服务已停止",
    }
    _, _, sqlite = _database_context()
    result = create_plan(operation, plan_summary, sqlite=sqlite)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


@backup_app.command("list")
def backup_list() -> None:
    """列出备份"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _backup_manager(initialize=False)
    backups = mgr.list_backups()
    typer.echo(json.dumps(make_response("backup.list", {"backups": backups, "count": len(backups)}), ensure_ascii=False, default=str))


@backup_app.command("restore_execute")
def backup_restore_execute(
    backup_path: str = typer.Argument(..., help="备份ZIP文件路径"),
    plan_id: str = typer.Option(..., "--plan-id", help="已确认的恢复计划 ID"),
    password: str = typer.Option("", "--password", help="用户口令"),
    recovery_key: str = typer.Option("", "--recovery-key", help="离线恢复密钥"),
) -> None:
    """执行恢复 (在 plan confirm 之后调用)

    P0#16修复: 验证 plan confirm 已执行, 防止绕过两段式确认
    """
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import consume_confirmed_plan, make_response
    from app.core.backup.manager import BackupManager

    # P0#16修复: 验证 plan confirm 已执行
    _, duck, sqlite = _database_context()
    plan_error, plan_summary = consume_confirmed_plan(
        "backup.restore", plan_id=plan_id, sqlite=sqlite
    )
    if plan_error:
        typer.echo(json.dumps(plan_error, ensure_ascii=False, indent=2, default=str))
        return

    if plan_summary.get("backup_path") != backup_path:
        typer.echo(json.dumps(make_response(
            "backup.restore_execute",
            error_code="E001",
            error_message="backup_path does not match the confirmed plan",
        ), ensure_ascii=False, indent=2))
        return

    mgr = BackupManager(duck=duck, sqlite=sqlite)
    result = mgr.restore_from_backup(
        backup_path,
        user_password=password or None,
        recovery_key=recovery_key or None,
    )
    typer.echo(json.dumps(make_response("backup.restore_execute", result), ensure_ascii=False, indent=2, default=str))


# ─── archive 命令 (PRD §18.1-18.2) ───────────────────────────────

archive_app = typer.Typer(help="冷归档管理")
app.add_typer(archive_app, name="archive")


@archive_app.command("create")
def archive_create(
    target_dir: str = typer.Option("data/parquet", "--target"),
) -> None:
    """创建冷归档 (PRD §18.1 AR1: 热数据→冷归档)"""
    from app.cli.protocol import make_response
    from app.core.archive import DataArchiveManager
    from app.core.config import Config

    paths, duck, sqlite = _database_context()
    Config.load_with_paths(paths)
    try:
        result = DataArchiveManager(duck, paths, sqlite).create(target_dir)
    except Exception as error:
        result = {"status": "error", "error": str(error)}
    typer.echo(json.dumps(make_response("archive.create", result), ensure_ascii=False))


@archive_app.command("verify")
def archive_verify(
    target_dir: str = typer.Argument("data/parquet"),
) -> None:
    """验证归档完整性 (PRD §18.2 AR4: 归档验证成功后才允许清理)"""
    from app.cli.protocol import make_response
    from app.core.archive import DataArchiveManager
    from app.core.config import Config

    paths, duck, sqlite = _database_context()
    Config.load_with_paths(paths)
    try:
        result = DataArchiveManager(duck, paths, sqlite).verify(target_dir)
    except Exception as error:
        result = {"status": "error", "error": str(error)}
    typer.echo(json.dumps(make_response("archive.verify", result), ensure_ascii=False))


@archive_app.command("clean")
def archive_clean(
    target_dir: str = typer.Argument("data/parquet"),
) -> None:
    """清理已归档的本地热数据 (PRD §18.2 AR4: 归档验证成功后才允许清理, 两段式确认)"""
    from app.cli.protocol import create_plan
    from app.core.archive import DataArchiveManager
    from app.core.config import Config

    operation = "archive.clean"
    paths, duck, sqlite = _database_context()
    Config.load_with_paths(paths)
    try:
        archive_root = DataArchiveManager(duck, paths, sqlite).resolve_target(target_dir)
    except Exception as error:
        typer.echo(json.dumps({"status": "error", "error": str(error)}, ensure_ascii=False))
        return
    plan_summary = {
        "operation": operation,
        "target_dir": str(archive_root),
        "warning": "清理将删除本地热数据, 请确保归档已验证成功",
    }
    result = create_plan(operation, plan_summary, sqlite=sqlite)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


@archive_app.command("clean_execute")
def archive_clean_execute(
    target_dir: str = typer.Argument("data/parquet"),
    plan_id: str = typer.Option(..., "--plan-id", help="已确认的清理计划 ID"),
) -> None:
    """执行已确认的归档清理，只删除已验证的公共热表数据。"""
    from app.cli.protocol import consume_confirmed_plan, make_response
    from app.core.archive import ARCHIVE_TABLES, DataArchiveManager
    from app.core.config import Config

    paths, duck, sqlite = _database_context()
    Config.load_with_paths(paths)
    try:
        archive_manager = DataArchiveManager(duck, paths, sqlite)
        archive_root = archive_manager.resolve_target(target_dir)
    except Exception as error:
        typer.echo(json.dumps(make_response("archive.clean_execute", error_code="E001", error_message=str(error)), ensure_ascii=False))
        return
    plan_error, summary = consume_confirmed_plan("archive.clean", plan_id=plan_id, sqlite=sqlite)
    if plan_error:
        typer.echo(json.dumps(plan_error, ensure_ascii=False, indent=2))
        return
    if summary.get("target_dir") != str(archive_root):
        typer.echo(json.dumps(make_response("archive.clean_execute", error_code="E001", error_message="target_dir does not match the confirmed plan"), ensure_ascii=False))
        return
    verified, verification_error = archive_manager.delete_verified_hot_data(target_dir)
    if not verified:
        typer.echo(json.dumps(make_response("archive.clean_execute", error_code="E002", error_message=f"archive verification failed: {verification_error}"), ensure_ascii=False))
        return
    typer.echo(json.dumps(make_response("archive.clean_execute", {"status": "success", "cleared_tables": list(ARCHIVE_TABLES), "archive": str(archive_root)}), ensure_ascii=False))


@archive_app.command("restore")
def archive_restore(
    target_dir: str = typer.Argument("data/parquet"),
) -> None:
    """从已验证的冷归档恢复热表（reports/102 §6 P2 配套命令）"""
    from app.cli.protocol import create_plan
    from app.core.archive import DataArchiveManager
    from app.core.config import Config

    operation = "archive.restore"
    paths, duck, sqlite = _database_context()
    Config.load_with_paths(paths)
    try:
        archive_root = DataArchiveManager(duck, paths, sqlite).resolve_target(target_dir)
    except Exception as error:
        typer.echo(json.dumps({"status": "error", "error": str(error)}, ensure_ascii=False))
        return
    plan_summary = {
        "operation": operation,
        "target_dir": str(archive_root),
        "warning": "恢复将清空当前所有热数据并以冷归档覆盖；执行前请确保归档已验证成功（archive verify）",
    }
    result = create_plan(operation, plan_summary, sqlite=sqlite)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


@archive_app.command("restore_execute")
def archive_restore_execute(
    target_dir: str = typer.Argument("data/parquet"),
    plan_id: str = typer.Option(..., "--plan-id", help="已确认的恢复计划 ID"),
) -> None:
    """执行已确认的冷归档恢复（reports/102 §6 P2）"""
    from app.cli.protocol import consume_confirmed_plan, make_response
    from app.core.archive import DataArchiveManager
    from app.core.config import Config

    paths, duck, sqlite = _database_context()
    Config.load_with_paths(paths)
    try:
        archive_manager = DataArchiveManager(duck, paths, sqlite)
        archive_root = archive_manager.resolve_target(target_dir)
    except Exception as error:
        typer.echo(json.dumps(make_response("archive.restore_execute", error_code="E001", error_message=str(error)), ensure_ascii=False))
        return
    plan_error, summary = consume_confirmed_plan("archive.restore", plan_id=plan_id, sqlite=sqlite)
    if plan_error:
        typer.echo(json.dumps(plan_error, ensure_ascii=False, indent=2))
        return
    if summary.get("target_dir") != str(archive_root):
        typer.echo(json.dumps(make_response("archive.restore_execute", error_code="E001", error_message="target_dir does not match the confirmed plan"), ensure_ascii=False))
        return
    result = _with_update_lock(duck, lambda: archive_manager.restore_from_archive(target_dir))
    if isinstance(result, dict) and result.get("status") == "skipped":
        typer.echo(json.dumps(make_response(
            "archive.restore_execute", error_code="E003",
            error_message=result.get("reason", "another_update_running"),
        ), ensure_ascii=False, indent=2))
        return
    typer.echo(json.dumps(make_response("archive.restore_execute", result), ensure_ascii=False, indent=2, default=str))


# ─── 补充缺失的 data 命令 (M7-问题2/4) ───────────────────────────

@data_app.command("diagnose")
def data_diagnose() -> None:
    """数据健康诊断 (M7-问题2)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    duck, sqlite = _database_stores(initialize=False)

    report: dict = {}

    # 检查股票全集
    try:
        row = duck.read_query("SELECT COUNT(*) as cnt FROM stock_meta WHERE is_listed IS TRUE")
        report["stock_count"] = row[0]["cnt"]
    except Exception:
        report["stock_count"] = "error"

    # 检查价格覆盖
    try:
        row = duck.read_query(
            """SELECT COUNT(DISTINCT price.stock_code) as cnt FROM price_daily_raw price
               JOIN stock_meta stock ON stock.stock_code = price.stock_code
               WHERE stock.is_listed IS TRUE"""
        )
        report["price_coverage"] = row[0]["cnt"]
    except Exception:
        report["price_coverage"] = "error"

    # 检查财务覆盖
    try:
        row = duck.read_query(
            """SELECT COUNT(DISTINCT statement.stock_code) as cnt FROM balance_sheet statement
               JOIN stock_meta stock ON stock.stock_code = statement.stock_code
               WHERE stock.is_listed IS TRUE"""
        )
        report["financial_coverage"] = row[0]["cnt"]
    except Exception:
        report["financial_coverage"] = "error"

    # 检查指标快照
    try:
        row = duck.read_query("SELECT COUNT(*) as cnt FROM indicator_snapshot")
        report["indicator_snapshot"] = row[0]["cnt"]
    except Exception:
        report["indicator_snapshot"] = "error"

    # 检查重试/缺失
    try:
        row = sqlite.query("SELECT COUNT(*) as cnt FROM retry_list")
        report["retry_count"] = row[0]["cnt"]
    except Exception:
        report["retry_count"] = "error"

    try:
        # 同一口径函数（契约 §3），口径漂移会让健康报告与状态页对不上。
        from app.core.data_quality import actionable_missing_count

        report["missing_count"] = actionable_missing_count(sqlite)
    except Exception:
        report["missing_count"] = "error"

    try:
        report["financial_detail_gap_count"] = _financial_detail_gap_count(duck, sqlite)
    except Exception:
        report["financial_detail_gap_count"] = "error"

    try:
        row = duck.read_query(
            """SELECT COUNT(*) AS cnt FROM stock_meta m
               WHERE m.is_listed IS TRUE
                 AND NOT EXISTS (SELECT 1 FROM company_profile p WHERE p.stock_code = m.stock_code)"""
        )
        report["business_overview_gap_count"] = row[0]["cnt"]
    except Exception:
        report["business_overview_gap_count"] = "error"

    data_quality, cached = _data_quality_for_cli(duck, sqlite)
    report["data_quality"] = data_quality
    report["auto_update_in_progress"] = cached

    # 健康评估
    issues: list[str] = []
    if report.get("stock_count", 0) == 0:
        issues.append("股票全集为空, 请运行: vd data init")
    if report.get("price_coverage", 0) == 0 and report.get("stock_count", 0) > 0:
        issues.append("无价格数据, 请运行: vd data init (不带 --skip-prices)")
    if report.get("financial_coverage", 0) == 0 and report.get("stock_count", 0) > 0:
        issues.append("无财务数据, 请运行: vd data init (不带 --skip-financials)")
    if report.get("indicator_snapshot", 0) == 0 and report.get("financial_coverage", 0) > 0:
        issues.append("指标快照为空, 请运行: vd data compute_indicators")
    if report.get("retry_count", 0) > 0:
        issues.append(f"有 {report['retry_count']} 个待重试任务, 请运行: vd data update")
    if isinstance(report.get("financial_detail_gap_count"), int) and report["financial_detail_gap_count"] > 0:
        issues.append(
            f"有 {report['financial_detail_gap_count']} 只股票财务明细字段待回填, "
            "请运行: vd data financial-detail-backfill --max-stocks N"
        )
    if isinstance(report.get("business_overview_gap_count"), int) and report["business_overview_gap_count"] > 0:
        issues.append(
            f"有 {report['business_overview_gap_count']} 只股票业务概览未采集, "
            "请运行: vd data business-overview --max-stocks N"
        )
    blocking_warnings = {
        "FINANCIAL_SHELL_ROWS",
        "SNAPSHOT_STALE",
        "MINIMUM_DATA_NOT_READY",
        "DIVIDEND_DATES_UNVERIFIED",
    }
    issues.extend(
        f"数据质量阻断: {warning_code}"
        for warning_code in data_quality["warning_codes"]
        if warning_code in blocking_warnings
    )
    report["operational_warnings"] = [
        warning_code
        for warning_code in data_quality["warning_codes"]
        if warning_code not in blocking_warnings
    ]

    report["issues"] = issues
    report["healthy"] = len(issues) == 0

    typer.echo(json.dumps(make_response("data.diagnose", report), ensure_ascii=False, indent=2, default=str))


@data_app.command("reconcile_jobs")
def data_reconcile_jobs(
    older_than_hours: int = typer.Option(24, "--older-than-hours", min=1, max=24 * 365),
) -> None:
    """Create a confirmation plan for stale running jobs; no records change yet."""
    from datetime import datetime, timedelta

    from app.cli.protocol import create_plan

    _, _, sqlite = _database_context()
    cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)
    jobs = sqlite.query(
        """SELECT id, job_type, started_at FROM job_logs
           WHERE status = 'running' AND started_at < ? ORDER BY started_at""",
        [cutoff.isoformat()],
    )
    result = create_plan(
        "data.reconcile_jobs",
        {
            "older_than_hours": older_than_hours,
            "cutoff": cutoff.isoformat(),
            "job_ids": [job["id"] for job in jobs],
            "count": len(jobs),
            "action": "mark stale running jobs failed; preserve original details and add reconciliation reason",
        },
        sqlite=sqlite,
    )
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


@data_app.command("reconcile_jobs_execute")
def data_reconcile_jobs_execute(
    plan_id: str = typer.Option(..., "--plan-id", help="confirmed reconciliation plan ID"),
) -> None:
    """Execute a confirmed stale-job reconciliation plan."""
    from datetime import datetime

    from app.cli.protocol import consume_confirmed_plan, make_response

    _, _, sqlite = _database_context()
    error, summary = consume_confirmed_plan("data.reconcile_jobs", plan_id=plan_id, sqlite=sqlite)
    if error:
        typer.echo(json.dumps(error, ensure_ascii=False, indent=2, default=str))
        return
    job_ids = summary.get("job_ids", [])
    if not isinstance(job_ids, list) or not all(isinstance(job_id, int) for job_id in job_ids):
        typer.echo(json.dumps(make_response(
            "data.reconcile_jobs_execute", error_code="E001", error_message="invalid confirmed job plan"
        ), ensure_ascii=False, indent=2))
        return
    reconciled = 0
    with sqlite.transaction() as conn:
        for job_id in job_ids:
            row = conn.execute("SELECT details_json FROM job_logs WHERE id = ? AND status = 'running'", [job_id]).fetchone()
            if row is None:
                continue
            try:
                details = json.loads(row["details_json"] or "{}")
            except json.JSONDecodeError:
                details = {"legacy_details": row["details_json"]}
            details["reconciliation"] = {
                "reason_code": "stale_running_job",
                "plan_id": plan_id,
                "reconciled_at": datetime.now(UTC).isoformat(),
            }
            conn.execute(
                """UPDATE job_logs SET status = 'failed', finished_at = ?, details_json = ?
                   WHERE id = ? AND status = 'running'""",
                [datetime.now(UTC).isoformat(), json.dumps(details, ensure_ascii=False), job_id],
            )
            reconciled += 1
    typer.echo(json.dumps(make_response(
        "data.reconcile_jobs_execute", {"status": "success", "reconciled": reconciled, "plan_id": plan_id}
    ), ensure_ascii=False, indent=2, default=str))


@data_app.command("probe-eastmoney-push2")
def data_probe_eastmoney_push2(
    secid: str = typer.Option("1.600519", "--secid", help="东财 secid（1.600519=沪，0.000001=深）"),
) -> None:
    """东财行情源冷却期后单次探测（技术债 T5）。

    严格只发 1 个行情报价请求，不批量、不重试，用于确认 push2 是否解封；
    恢复后仍须遵守 ≤2 req/s、并发 ≤5 的项目约束。
    """
    import httpx

    from app.cli.protocol import make_response

    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            response = client.get(
                "https://push2.eastmoney.com/api/qt/stock/get",
                params={"secid": secid, "fields": "f43,f57,f58,f60"},
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
        result = {
            "status": "ok",
            "http_status": response.status_code,
            "content_type": response.headers.get("content-type"),
            "body": response.text[:300],
        }
    except Exception as error:
        result = {"status": "error", "error": f"{type(error).__name__}: {error}"}
    typer.echo(json.dumps(make_response("data.probe-eastmoney-push2", result), ensure_ascii=False, indent=2, default=str))


@data_app.command("quarantine-dividends-audit")
def data_quarantine_dividends_audit(
    include_samples: bool = typer.Option(False, "--samples", help="输出前 20 条可恢复样本"),
) -> None:
    """只读评估 dividends_quarantine 剩余占位除权日的核验路径（技术债 T4）。"""
    from app.cli.protocol import make_response
    from scripts.repair_dividend_ex_dates import collect_matches

    paths, duck, sqlite = _database_context(initialize=False)
    report = collect_matches(duck)
    response: dict = {
        key: report[key]
        for key in (
            "quarantine_rows_scanned", "restorable", "duplicates",
            "skipped_no_candidate", "skipped_ambiguous",
            "skipped_conflicting_existing", "skipped_cross_conflict",
        )
    }
    if include_samples:
        response["sample_matches"] = report["matches"][:20]
    typer.echo(json.dumps(make_response("data.quarantine-dividends-audit", response), ensure_ascii=False, indent=2, default=str))


@data_app.command("quarantine_legacy_records")
def data_quarantine_legacy_records() -> None:
    """Create a confirmation plan to quarantine unsupported legacy lineage and dividends."""
    from app.cli.protocol import create_plan
    from app.core.data_maintenance import legacy_quarantine_summary

    _, duck, sqlite = _database_context()
    summary = legacy_quarantine_summary(duck)
    result = create_plan("data.quarantine_legacy_records", summary, sqlite=sqlite)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


@data_app.command("quarantine_legacy_records_execute")
def data_quarantine_legacy_records_execute(
    plan_id: str = typer.Option(..., "--plan-id", help="confirmed legacy quarantine plan ID"),
) -> None:
    """Execute a confirmed legacy-record quarantine without deleting retained evidence."""
    from app.cli.protocol import consume_confirmed_plan, make_response
    from app.core.data_maintenance import legacy_quarantine_summary, quarantine_legacy_records

    _, duck, sqlite = _database_context()
    error, planned = consume_confirmed_plan("data.quarantine_legacy_records", plan_id=plan_id, sqlite=sqlite)
    if error:
        typer.echo(json.dumps(error, ensure_ascii=False, indent=2, default=str))
        return
    current = legacy_quarantine_summary(duck)
    if current != planned:
        typer.echo(json.dumps(make_response(
            "data.quarantine_legacy_records_execute",
            error_code="E001",
            error_message="legacy record set changed after plan creation",
        ), ensure_ascii=False, indent=2))
        return
    result = _with_update_lock(duck, lambda: quarantine_legacy_records(duck))
    result["plan_id"] = plan_id
    typer.echo(json.dumps(make_response(
        "data.quarantine_legacy_records_execute", result
    ), ensure_ascii=False, indent=2, default=str))


@data_app.command("switch_source")
def data_switch_source(
    data_type: str = typer.Argument(..., help="数据类型: balance_sheet/income_statement/cash_flow/price_daily"),
    source: str = typer.Argument(..., help="数据源: akshare_eastmoney/tdx/baostock"),
) -> None:
    """切换数据源 (M7-问题4)"""
    from app.core.config import Config, is_frozen_runtime
    Config.load()
    import yaml

    from app.cli.protocol import make_response
    from app.core.adapters.manager import build_adapter_priority

    if is_frozen_runtime():
        typer.echo(json.dumps(make_response(
            "data.switch_source", error_code="E002",
            error_message="frozen releases do not support persistent adapter configuration",
        ), ensure_ascii=False))
        return

    priorities = build_adapter_priority(None)
    if data_type not in priorities:
        typer.echo(json.dumps(make_response("data.switch_source", error_code="E001", error_message=f"未知数据类型: {data_type}"), ensure_ascii=False))
        return

    if source not in priorities[data_type]:
        typer.echo(json.dumps(make_response("data.switch_source", error_code="E001", error_message=f"数据源 {source} 不支持 {data_type}, 可用: {priorities[data_type]}"), ensure_ascii=False))
        return

    current = priorities[data_type]
    new_order = [source] + [s for s in current if s != source]
    cfg = Config.current()
    user_config = cfg.project_root / "config" / "user.yaml"
    existing = yaml.safe_load(user_config.read_text(encoding="utf-8")) if user_config.exists() else {}
    if not isinstance(existing, dict):
        existing = {}
    adapters = existing.setdefault("adapters", {})
    primary = adapters.setdefault("primary", {})
    primary[data_type] = new_order
    user_config.write_text(yaml.safe_dump(existing, allow_unicode=True, sort_keys=True), encoding="utf-8")

    typer.echo(json.dumps(make_response("data.switch_source", {"status": "ok", "data_type": data_type, "new_priority": new_order, "persisted": str(user_config)}), ensure_ascii=False))


@data_app.command("refetch")
def data_refetch(
    stock_code: str = typer.Argument(..., help="股票代码"),
    data_type: str = typer.Option("price_daily", "--type", help="数据类型"),
) -> None:
    """指定范围重抓 (M7-问题4, 危险操作, 两段式确认)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import create_plan

    operation = "data.refetch"
    plan_summary = {
        "operation": operation,
        "stock_code": stock_code,
        "data_type": data_type,
        "warning": "重抓将覆盖该股票的现有数据",
    }
    _, _, sqlite = _database_context()
    result = create_plan(operation, plan_summary, sqlite=sqlite)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


@data_app.command("refetch_execute")
def data_refetch_execute(
    stock_code: str = typer.Argument(..., help="股票代码"),
    data_type: str = typer.Option("price_daily", "--type", help="数据类型"),
    plan_id: str = typer.Option(..., "--plan-id", help="已确认的重抓计划 ID"),
) -> None:
    """执行已确认的单股票重抓并保留可追溯的持久化结果。"""
    from app.cli.protocol import consume_confirmed_plan, make_response
    from app.core.update import IncrementalUpdater

    _, duck, sqlite = _database_context()
    plan_error, summary = consume_confirmed_plan("data.refetch", plan_id=plan_id, sqlite=sqlite)
    if plan_error:
        typer.echo(json.dumps(plan_error, ensure_ascii=False, indent=2))
        return
    if summary.get("stock_code") != stock_code or summary.get("data_type") != data_type:
        typer.echo(json.dumps(make_response("data.refetch_execute", error_code="E001", error_message="arguments do not match the confirmed plan"), ensure_ascii=False))
        return
    def _run() -> dict:
        result = IncrementalUpdater(duck=duck, sqlite=sqlite).refetch_one(
            stock_code, data_type,
        )
        if result.get("status") == "success" and data_type in {
            "price_daily", "balance_sheet", "income_statement",
            "cash_flow", "dividends", "xdxr",
        }:
            result["snapshot_recompute"] = _recompute_snapshots(
                duck, sqlite, [stock_code],
            )
        return result

    result = _with_update_lock(duck, _run)
    typer.echo(json.dumps(make_response("data.refetch_execute", result), ensure_ascii=False, indent=2, default=str))


# ─── 补充缺失的 screening 命令 (M7-问题1) ───────────────────────

@screening_app.command("create")
def screening_create(
    name: str = typer.Argument(..., help="规则名称"),
    rule: str = typer.Argument(..., help="规则JSON"),
) -> None:
    """创建筛选规则 (M7-问题1)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    sqlite = _sqlite_store()
    rule_dict = json.loads(rule)
    from fastapi import HTTPException

    from app.web.api.screening import _validated_rule_payload
    try:
        rule_text, locks_text = _validated_rule_payload(sqlite, rule_dict, {})
    except HTTPException as error:
        typer.echo(json.dumps(make_response("screening.create", error_code="E001", error_message=str(error.detail)), ensure_ascii=False))
        return
    with sqlite.transaction() as conn:
        existing = conn.execute("SELECT MAX(version) FROM screening_rules WHERE name = ?", [name]).fetchone()[0]
        version = (existing or 0) + 1
        conn.execute(
            "INSERT INTO screening_rules (name, version, rule_json, locked_indicators, status) VALUES (?, ?, ?, ?, 'draft')",
            [name, version, rule_text, locks_text],
        )
    typer.echo(json.dumps(make_response("screening.create", {"status": "ok", "name": name, "version": version}), ensure_ascii=False))


@screening_app.command("export_csv")
def screening_export_csv(
    result_id: int = typer.Argument(..., help="已保存筛选结果 ID"),
    output_file: str = typer.Argument(..., help="输出CSV文件路径"),
) -> None:
    """导出CSV (M7-问题1, PRD §12.5 SC16)"""
    import csv

    from app.cli.protocol import make_response
    from app.core.data_quality import screening_readiness
    from app.web.api.screening import (
        _csv_export_header,
        _csv_export_row,
        _field_provenance,
        _run_locked_indicators_metadata,
    )
    # P2-14：导出只读数据库并写 CSV 文件，不得初始化 schema/接管恢复
    _, duck, sqlite = _database_context(initialize=False)
    decision = screening_readiness(duck, sqlite)
    if not decision["ready"]:
        typer.echo(json.dumps(make_response(
            "screening.export_csv", error_code="E002", error_message="screening_data_not_ready", data=decision,
        ), ensure_ascii=False))
        return
    saved = sqlite.query("SELECT * FROM screening_results WHERE id = ?", [result_id])
    if not saved:
        typer.echo(json.dumps(make_response("screening.export_csv", error_code="E001", error_message="saved result not found"), ensure_ascii=False))
        return
    record = saved[0]
    results = json.loads(record["result_json"])

    if not results:
        typer.echo(json.dumps(make_response("screening.export_csv", {"error": "no results"}), ensure_ascii=False))
        return

    from app.web.api.screening import _normalized_result_columns
    keys = _normalized_result_columns(json.loads(record["columns_json"] or "[]"))
    try:
        provenance = _field_provenance(duck, sqlite, results, keys)
    except ValueError as error:
        typer.echo(json.dumps(make_response(
            "screening.export_csv", error_code="E002", error_message=str(error),
        ), ensure_ascii=False))
        return
    rule = sqlite.query(
        "SELECT locked_indicators FROM screening_rules WHERE id = ? AND version = ?",
        [record["rule_id"], record["rule_version"]],
    )
    if not rule:
        # 2026-11-25：与 web `POST /api/screening/export_csv` 同口径 —— 改条件走
        # **原地升版本**（`PUT /rules/{id}` 把同一 id 的 version +1），于是历史结果里
        # 记的 `rule_version` 不再对应规则行上的版本号。这不是"溯源缺失"：id 还在，
        # 只是版本号往前走了，不能拿 400/E001 挡住用户导出自己的历史结果。
        # CSV 表头照旧打印结果自己的 run-time 版本号（`record["rule_version"]`），
        # 只有指标锁降级用当前规则行 —— 与 web 逐字同义。
        rule = sqlite.query(
            "SELECT locked_indicators FROM screening_rules WHERE id = ?",
            [record["rule_id"]],
        )
    if not rule:
        typer.echo(json.dumps(make_response(
            "screening.export_csv", error_code="E001", error_message="saved result rule provenance is missing",
        ), ensure_ascii=False))
        return

    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        summary = json.loads(record["confidence_summary"] or "{}")
        # F4修复: 与网页导出对齐，截断结果必须显式标注 _truncated，禁止静默丢尾
        truncated = bool(summary.get("truncated"))
        # reports/79 方案 A: 与网页导出对齐的快照口径标注
        auto_update = bool(summary.get("auto_update_in_progress"))
        data_as_of = summary.get("data_as_of")
        locked_indicators = _run_locked_indicators_metadata(summary, rule[0]["locked_indicators"])
        writer.writerow(_csv_export_header(keys, truncated, auto_update))
        for index, row in enumerate(results):
            writer.writerow(_csv_export_row(
                keys, row, record["data_date"], record["rule_id"], record["rule_version"],
                locked_indicators, summary.get("strict_only", False),
                provenance[index], truncated, auto_update, data_as_of,
            ))

    typer.echo(json.dumps(make_response("screening.export_csv", {"status": "ok", "rows": len(results), "file": output_file}), ensure_ascii=False))


@screening_app.command("add_to_watchlist")
def screening_add_to_watchlist(
    result_id: int = typer.Argument(..., help="已保存筛选结果 ID"),
    group: str = typer.Option("screening", "--group"),
) -> None:
    """将筛选结果加入自选 (M7-问题1, PRD §12.5 SC17)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    from app.core.data_quality import screening_readiness
    _, duck, sqlite = _database_context()
    decision = screening_readiness(duck, sqlite)
    if not decision["ready"]:
        typer.echo(json.dumps(make_response(
            "screening.add_to_watchlist", error_code="E002", error_message="screening_data_not_ready", data=decision,
        ), ensure_ascii=False))
        return
    saved = sqlite.query("SELECT rule_id, result_json FROM screening_results WHERE id = ?", [result_id])
    if not saved:
        typer.echo(json.dumps(make_response("screening.add_to_watchlist", error_code="E001", error_message="saved result not found"), ensure_ascii=False))
        return
    record = saved[0]
    results = json.loads(record["result_json"])

    # 2026-11-25：`watchlist.source_rule_id` 带 FOREIGN KEY REFERENCES
    # screening_rules(id)。历史/旧版本库里可能存在"结果还在、规则已被删"的行
    # （现在的 `delete_rule` 会拦，但老数据拦不住），照抄 `record["rule_id"]`
    # 写自选就撞外键 → 裸 IntegrityError 崩 CLI。规则行缺失时把来源降级成
    # NULL（该列可空，`source_result_id` 仍然指向这条结果），并把这件事如实
    # 披露到输出里，不再挡住用户"把股票加进自选"这个正当动作。
    rule_alive = bool(sqlite.query(
        "SELECT 1 FROM screening_rules WHERE id = ?", [record["rule_id"]],
    ))
    source_rule_id = record["rule_id"] if rule_alive else None

    added = 0
    with sqlite.transaction() as conn:
        for row in results:
            code = row.get("stock_code", "")
            if code:
                conn.execute(
                    """INSERT INTO watchlist (stock_code, group_name, source_rule_id, source_result_id)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(stock_code, group_name) DO UPDATE SET
                         source_rule_id=excluded.source_rule_id,
                         source_result_id=excluded.source_result_id,
                         added_at=CURRENT_TIMESTAMP""",
                    [code, group, source_rule_id, result_id],
                )
                added += 1

    payload: dict[str, object] = {"status": "ok", "added": added}
    if not rule_alive:
        payload["rule_provenance"] = "rule_deleted"
        payload["note"] = "来源规则已被删除，自选记录只保留结果溯源（source_rule_id 置空）。"
    typer.echo(json.dumps(make_response("screening.add_to_watchlist", payload), ensure_ascii=False))


# ─── 凭据管理 (PRD §18.3 AR12) ───────────────────────────────────

@backup_app.command("store_credential")
def backup_store_credential(
    key: str = typer.Argument(..., help="凭据键名"),
    value: str = typer.Argument(..., help="凭据值"),
) -> None:
    """存储凭据到 Windows Credential Manager (PRD §18.3 AR12)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    from app.core.backup.manager import CredentialManager

    ok = CredentialManager.store_credential(key, value)
    typer.echo(json.dumps(make_response("backup.store_credential", {"status": "ok" if ok else "failed", "key": key}), ensure_ascii=False))


@backup_app.command("retrieve_credential")
def backup_retrieve_credential(
    key: str = typer.Argument(...),
) -> None:
    """从 Windows Credential Manager 读取凭据"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response
    from app.core.backup.manager import CredentialManager

    value = CredentialManager.retrieve_credential(key)
    if value:
        typer.echo(json.dumps(make_response("backup.retrieve_credential", {"status": "ok", "key": key, "value": value}), ensure_ascii=False))
    else:
        typer.echo(json.dumps(make_response("backup.retrieve_credential", {"status": "not_found", "key": key}), ensure_ascii=False))


# ─── PDF 管理命令 (PRD §14 SD9, §17, §18) ────────────────────────

@data_app.command("download_pdf")
def data_download_pdf(
    stock_code: str = typer.Argument(..., help="股票代码"),
    max_count: int = typer.Option(3, "--max", help="最多下载数量"),
) -> None:
    """下载 CNINFO 公告 PDF (PRD §14 SD9)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _pdf_manager()
    result = mgr.download_announcement_pdfs(stock_code, max_count=max_count)
    typer.echo(json.dumps(make_response("data.download_pdf", result), ensure_ascii=False, indent=2, default=str))


@data_app.command("list_pdfs")
def data_list_pdfs(stock_code: str = typer.Argument(...)) -> None:
    """列出新下载的 PDF"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    # P2-14：仅列举本地文件，不需要 schema 初始化/恢复接管
    mgr = _pdf_manager(initialize=False)
    files = mgr.list_local_pdfs(stock_code)
    typer.echo(json.dumps(make_response("data.list_pdfs", {"files": files, "count": len(files)}), ensure_ascii=False, default=str))


@data_app.command("archive_pdfs")
def data_archive_pdfs(
    stock_code: str = typer.Argument("", help="股票代码(空=全部)"),
    target_dir: str = typer.Option("data/archive_pdf", "--target"),
) -> None:
    """归档 PDF 到冷存储 (PRD §18.1 AR1)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _pdf_manager()
    result = mgr.archive_pdfs(stock_code or None, target_dir)
    typer.echo(json.dumps(make_response("data.archive_pdfs", result), ensure_ascii=False, indent=2, default=str))


@data_app.command("restore_pdf")
def data_restore_pdf(
    stock_code: str = typer.Argument(...),
    filename: str = typer.Argument(...),
) -> None:
    """从冷归档恢复 PDF (PRD §18.2 AR5: 只能通过CLI)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _pdf_manager()
    result = mgr.restore_pdf(stock_code, filename)
    typer.echo(json.dumps(make_response("data.restore_pdf", result), ensure_ascii=False, indent=2, default=str))


# ─── 校正模板命令 (PRD §17) ──────────────────────────────────────

@override_app.command("submit_template")
def override_submit_template(
    template_file: str = typer.Argument(..., help="校正模板JSON文件路径"),
) -> None:
    """提交受控JSON校正模板 (PRD §17: 草稿→校验→预览→发布 第1步)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    with open(template_file, encoding="utf-8") as f:
        template_json = f.read()

    mgr = _correction_manager()
    result = mgr.create_from_json(template_json)
    typer.echo(json.dumps(make_response("override.submit_template", result), ensure_ascii=False, indent=2, default=str))


@override_app.command("validate_template")
def override_validate_template(
    override_id: int = typer.Argument(...),
) -> None:
    """校正模板校验 (PRD §17: 第2步)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _correction_manager()
    result = mgr.validate(override_id)
    typer.echo(json.dumps(make_response("override.validate_template", result), ensure_ascii=False, indent=2, default=str))


@override_app.command("preview_template")
def override_preview_template(
    override_id: int = typer.Argument(...),
) -> None:
    """校正模板影响预览 (PRD §17: 第3步, PRD §9.5 R7: 可预览影响面)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _correction_manager()
    result = mgr.preview_impact(override_id)
    typer.echo(json.dumps(make_response("override.preview_template", result), ensure_ascii=False, indent=2, default=str))


@override_app.command("publish_template")
def override_publish_template(
    override_id: int = typer.Argument(...),
) -> None:
    """确认发布校正模板 (PRD §17: 第4步, PRD §9.5 R7: 与原始值分离存储)"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _correction_manager()
    result = mgr.publish(override_id)
    typer.echo(json.dumps(make_response("override.publish_template", result), ensure_ascii=False, indent=2, default=str))


@override_app.command("list_templates")
def override_list_templates() -> None:
    """列出校正模板"""
    from app.core.config import Config
    Config.load()
    from app.cli.protocol import make_response

    mgr = _correction_manager()
    templates = mgr.list_templates()
    typer.echo(json.dumps(make_response("override.list_templates", {"templates": templates, "count": len(templates)}), ensure_ascii=False, default=str))


if __name__ == "__main__":
    app()
