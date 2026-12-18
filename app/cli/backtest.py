"""CLI entry for the research backtest engine.

Commands are intentionally research-oriented: a ``PARTIAL`` result is NOT a
success/alpha claim and is never rewritten to CERTIFIED.  Certification and
sample-out claims still require frozen pre-registration evidence plus the
engine's own gates and independent review.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from app.core.backtest.contracts import BacktestError
from app.core.backtest.runner import run_definition_from_db, run_definition_from_staging

backtest_app = typer.Typer(
    name="backtest",
    help=(
        "长期回测研究入口（数据门禁/探索性A-B/组合/行业面板）。"
        "PARTIAL 或 FAIL 不是成功结论；认证需冻结预注册证据+独立复审。"
    ),
    no_args_is_help=True,
)


def _summary(envelope: dict) -> dict:
    result = envelope["result"]
    payload = result.get("payload") or {}
    audit = payload.get("audit") or {}
    manifest = envelope.get("staging_manifest") or {}
    sources = manifest.get("sources") or {}
    data_source: dict = {"kind": manifest.get("kind"), "layout": sources.get("layout")}
    if manifest.get("kind") == "backtest_duckdb":
        data_source.update({
            "db_path": sources.get("db_path"),
            "schema": sources.get("schema"),
            "schema_version": sources.get("schema_version"),
            "imported_at": sources.get("imported_at"),
            "source_staging_name": sources.get("source_staging_name"),
            "hash_verified": sources.get("hash_verified"),
            "hash_verification_stage": sources.get("hash_verification_stage"),
        })
    else:
        data_source["staging_root"] = sources.get("staging_root")
    cohorts = []
    for c in payload.get("cohorts") or []:
        counts = c.get("counts") or {}
        cohorts.append({
            "formation_date": c.get("formation_date"),
            "A": counts.get("A"), "B": counts.get("B"),
            "U": counts.get("U"), "E": counts.get("E"),
            "verdict": c.get("verdict"),
            "reason_codes": c.get("reason_codes"),
            "return_unprovable_ratio_max_group": c.get("unprovable_ratio_max_group"),
        })
    return {
        "name": (result.get("definition") or {}).get("name") or payload.get("name"),
        "run_id": result.get("run_id"),
        "config_hash": result.get("config_hash"),
        "snapshot_hash": result.get("snapshot_hash"),
        "result_hash": result.get("result_hash"),
        "verdict": result.get("verdict"),
        "reason_codes": result.get("reason_codes"),
        "overall_verdict": payload.get("overall_verdict"),
        "selection_verified": payload.get("selection_verified"),
        "walk_forward": payload.get("walk_forward") is not None,
        "oos_claimable": audit.get("oos_claimable"),
        "cohorts": cohorts,
        "staging_warnings": envelope.get("staging_warnings", []),
        "data_source": data_source,
        "note": "PARTIAL/FAIL 不是成功结论；无 walk_forward/预注册时禁止称样本外或 alpha。",
    }


def default_db_path() -> Path:
    """Default formal DB path: ``<repo root>/data/valuedashboard.duckdb``."""
    return Path(__file__).resolve().parents[2] / "data" / "valuedashboard.duckdb"


@backtest_app.command("run")
def run(
    definition: Annotated[Path, typer.Option(
        "--definition", exists=True, dir_okay=False, readable=True,
        help="回测 definition JSON（研究定义或已冻结规则定义）",
    )],
    source: Annotated[str, typer.Option(
        "--source",
        help="数据源：staging=parquet staging 目录（默认，兼容旧用法）；db=正式 DuckDB 的 backtest schema（只读）",
    )] = "staging",
    staging_dir: Annotated[Path | None, typer.Option(
        "--staging-dir",
        help="backtest-staging 目录（含 prices/securities/actions/terminals/industry/shares/benchmark/financial）；--source staging 时必填，与 --source db 互斥",
    )] = None,
    db_path: Annotated[Path | None, typer.Option(
        "--db-path", dir_okay=False,
        help="正式 DuckDB 路径；--source db 时使用，缺省为仓库根 data/valuedashboard.duckdb；与 --source staging 互斥",
    )] = None,
    stock_codes: Annotated[Path | None, typer.Option(
        "--stock-codes", exists=True, dir_okay=False, readable=True,
        help="可选：股票代码 JSON 列表（子集/冒烟测试；全市场不传）",
    )] = None,
    date_from: Annotated[str | None, typer.Option("--date-from", help="覆盖 formation.start / dates 下限")] = None,
    date_to: Annotated[str | None, typer.Option("--date-to", help="覆盖 formation.end / dates 上限")] = None,
    price_from: Annotated[str | None, typer.Option(
        "--price-from", help="仅覆盖价格/状态加载窗口起点，不改 formation 日期",
    )] = None,
    price_to: Annotated[str | None, typer.Option(
        "--price-to", help="仅覆盖价格/状态加载窗口终点，不改 formation 日期",
    )] = None,
    benchmark_id: Annotated[str | None, typer.Option("--benchmark-id", help="覆盖基准指数 code（须在 staging benchmark 中）")] = None,
    output: Annotated[Path | None, typer.Option(
        "--output", dir_okay=False,
        help="完整 run JSON 输出路径（含 definition/result_hash/payload/audit）",
    )] = None,
    quiet: Annotated[bool, typer.Option("--quiet", help="仅打印核心 JSON 摘要")] = False,
    fail_on_not_certified: Annotated[bool, typer.Option(
        "--fail-on-not-certified",
        help="若结果为 PARTIAL/FAIL/INSUFFICIENT_SAMPLE 则退出码 3；默认 0=运行完成",
    )] = False,
) -> None:
    """运行一次真实/研究回测并输出 verdict、门禁原因与来源审计。

    默认 ``--source staging``（旧用法不变）；``--source db`` 只读正式 DuckDB
    的 ``backtest`` schema。数据源互斥/缺失或数据合同错误退出码 2；
    ``--fail-on-not-certified`` 且非 CERTIFIED 退出码 3。
    """
    normalized_source = str(source or "").strip().lower()
    if normalized_source not in ("staging", "db"):
        typer.echo(f"参数错误: --source 只能是 staging 或 db，收到 {source!r}", err=True)
        raise typer.Exit(code=2)
    resolved_db: Path | None = None
    if normalized_source == "db":
        if staging_dir is not None:
            typer.echo(
                "参数错误: --source db 与 --staging-dir 互斥；从正式库读取时不要传 --staging-dir",
                err=True,
            )
            raise typer.Exit(code=2)
        resolved_db = db_path if db_path is not None else default_db_path()
    else:
        if staging_dir is None:
            typer.echo(
                "参数错误: --source staging（默认）时必须提供 --staging-dir；"
                "若要从正式库读取请使用 --source db",
                err=True,
            )
            raise typer.Exit(code=2)
        if not staging_dir.exists() or not staging_dir.is_dir():
            typer.echo(f"参数错误: staging 目录不存在或不是目录: {staging_dir}", err=True)
            raise typer.Exit(code=2)
        if db_path is not None:
            typer.echo(
                "参数错误: --source staging 与 --db-path 互斥；请改用 --source db 或去掉 --db-path",
                err=True,
            )
            raise typer.Exit(code=2)
    try:
        if normalized_source == "db":
            assert resolved_db is not None
            envelope = run_definition_from_db(
                definition,
                resolved_db,
                stock_codes_path=stock_codes,
                date_from=date_from,
                date_to=date_to,
                price_from=price_from,
                price_to=price_to,
                benchmark_id=benchmark_id,
                out_path=output,
            )
        else:
            assert staging_dir is not None
            envelope = run_definition_from_staging(
                definition,
                staging_dir,
                stock_codes_path=stock_codes,
                date_from=date_from,
                date_to=date_to,
                price_from=price_from,
                price_to=price_to,
                benchmark_id=benchmark_id,
                out_path=output,
            )
    except BacktestError as exc:
        typer.echo(f"回测失败: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    summary = _summary(envelope)
    if not quiet:
        typer.echo(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        if output is not None:
            typer.echo(f"完整 run 已写入: {output}")
    else:
        typer.echo(json.dumps({
            "verdict": summary["verdict"], "reason_codes": summary["reason_codes"],
            "oos_claimable": summary["oos_claimable"],
        }, ensure_ascii=False, default=str))

    if fail_on_not_certified and summary["verdict"] != "CERTIFIED":
        raise typer.Exit(code=3)
