"""行业研究只读 API（2026-12-29；Web 接入：行业历史面板筛选 + 回测结果摘要）

只读边界
--------
- 不写 DB、不 import 任何写库模块、不连接数据库；只读两份 JSON 产物：
  1. 行业历史面板 artifact（默认 `scripts.industry_screen.DEFAULT_ARTIFACT`，新 25 指标 A 模式路径；
     可用环境变量 `VD_INDUSTRY_HISTORY_ARTIFACT` 覆盖）；
  2. 回测结果摘要 `app/resources/backtest/results_summary.json`（可用环境变量
     `VD_BACKTEST_SUMMARY_PATH` 覆盖）。
- 文件缺失/损坏/信任契约不符时返回明确 HTTP 错误（503/422），绝不返回伪造数据。

一个事实一个实现（AGENTS R1）
----------------------------
- artifact 读取与信任校验只用 `scripts.industry_screen.load_artifact`（含 `validate_artifact`）；
- 参数校验、year/as_of/industry 解析与 metric/top/industry 分发只用 CLI 同一个
  `_dispatch_query`（其内部调用 `query_overview`/`query_metric`/`query_top`/`query_industry`）；
- 响应结构与 CLI `--json` 完全一致（schema_version/trust_banner/trust/artifact + 结果）。
  本模块只做 HTTP 错误映射，不另写筛选、排序、单位或信任判定。
- 对 `scripts.industry_screen` 采用延迟 import：即使打包运行时的 `scripts/` 不可用，
  也只影响本模块端点（503/422 语义），不影响既有页面路由注册与 Web 启动。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/api/industry-research", tags=["industry-research"])

#: 覆盖行业历史面板 artifact 路径的环境变量（测试/部署指向已有产物）。
INDUSTRY_ARTIFACT_ENV = "VD_INDUSTRY_HISTORY_ARTIFACT"
#: 覆盖回测结果摘要 JSON 路径的环境变量（测试/部署指向已有摘要）。
BACKTEST_SUMMARY_ENV = "VD_BACKTEST_SUMMARY_PATH"

#: 回测摘要相对仓库根目录的默认路径。
BACKTEST_SUMMARY_RELATIVE = ("app", "resources", "backtest", "results_summary.json")
#: 回测摘要 schema 版本（与 Lead 维护的产物契约一致）。
BACKTEST_SUMMARY_SCHEMA = "backtest_results_summary_v1"

#: 回测摘要的固定信任声明：回测是历史模拟/近似口径，不构成 alpha 或投资建议。
BACKTEST_SUMMARY_TRUST: dict[str, Any] = {
    "level": "research_approximate",
    "banner": (
        "研究用近似 · 非 alpha · 非投资建议：回测结果为历史模拟/近似口径"
        "（含未认证 PIT 边界、成本与消融敏感性），不构成 alpha 或投资建议"
    ),
    "official_certified": False,
    "pit_claimed": False,
    "alpha_claimed": False,
    "investment_advice": False,
}


def _industry_screen() -> Any:
    """延迟导入 CLI 查询单一实现（见模块 docstring：保护打包运行时 Web 启动）。"""
    import scripts.industry_screen as industry_screen

    return industry_screen


def _http_exception(
    status_code: int, reason: str, message: str, *, error: str | None = None
) -> HTTPException:
    """结构化错误：reason 给程序，message 给用户（中文主句），error 给维护者排障。"""
    detail: dict[str, Any] = {"reason": reason, "message": message}
    if error is not None:
        detail["error"] = error
    return HTTPException(status_code=status_code, detail=detail)


def _artifact_path(industry_screen: Any) -> Path:
    raw = os.environ.get(INDUSTRY_ARTIFACT_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(industry_screen.DEFAULT_ARTIFACT)


def _load_artifact() -> tuple[dict[str, Any], Path]:
    """读取并校验 artifact；缺失 → 503（尚未构建），损坏/信任违规 → 422（拒绝展示）。"""
    industry_screen = _industry_screen()
    path = _artifact_path(industry_screen)
    if not path.is_file():
        raise _http_exception(
            503,
            "industry_artifact_not_built",
            "行业面板产物尚未构建：请先运行行业筛选构建命令（带 --build 参数），"
            "或把产物路径环境变量指向已有产物后刷新页面",
        )
    try:
        artifact = industry_screen.load_artifact(path)
    except industry_screen.ScreenError as exc:
        raise _http_exception(
            422,
            "industry_artifact_invalid",
            "行业面板产物校验失败，已拒绝展示；请重新构建产物后再试",
            error=str(exc),
        ) from exc
    return artifact, path


def _query_args(**overrides: Any) -> SimpleNamespace:
    """构造与 CLI argparse 同形的参数对象，交给 `_dispatch_query` 统一校验/分发。"""
    values: dict[str, Any] = {
        "year": None,
        "as_of": None,
        "metric": None,
        "industry": None,
        "top": None,
        "min_value": None,
        "max_value": None,
        "ascending": False,
        "list_metrics": False,
        "list_years": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _query_envelope(
    industry_screen: Any, artifact: dict[str, Any], artifact_path: Path, result: dict[str, Any]
) -> dict[str, Any]:
    """与 CLI `--json` 相同的顶层结构（信任横幅/声明/artifact 元信息 + 查询结果）。"""
    return {
        "schema_version": industry_screen.QUERY_SCHEMA_VERSION,
        "trust_banner": industry_screen.TRUST_BANNER,
        "trust": dict(artifact["trust"]),
        "artifact": industry_screen._artifact_meta(artifact, artifact_path),
        **result,
    }


def _run_query(industry_screen: Any, artifact: dict[str, Any], artifact_path: Path,
               args: SimpleNamespace) -> dict[str, Any]:
    """执行 CLI 的同一分发入口；ScreenError（含未知指标/年份/行业等）→ 422 + message。"""
    try:
        result = industry_screen._dispatch_query(artifact, artifact_path, args)
    except industry_screen.ScreenError as exc:
        raise _http_exception(422, "invalid_query", str(exc)) from exc
    return _query_envelope(industry_screen, artifact, artifact_path, result)


@router.get("/overview")
def get_overview() -> dict[str, Any]:
    """面板总览：信任横幅/声明、mode A 说明、年份、25 指标目录、覆盖与局限。"""
    industry_screen = _industry_screen()
    artifact, artifact_path = _load_artifact()
    result = industry_screen.query_overview(artifact, artifact_path)
    return _query_envelope(industry_screen, artifact, artifact_path, result)


@router.get("/year/{target_year}")
def get_year(target_year: int) -> dict[str, Any]:
    """指定目标财年的全行业面板行（含每格 value/n_effective/n_total/null_reason）。"""
    industry_screen = _industry_screen()
    artifact, artifact_path = _load_artifact()
    args = _query_args(year=str(target_year))
    return _run_query(industry_screen, artifact, artifact_path, args)


@router.get("/query")
def get_query(
    metric: str | None = Query(default=None, description="指标 id（见 overview.metrics_catalog）"),
    year: int | None = Query(default=None, description="目标财年（artifact 中已覆盖的年份）"),
    as_of: str | None = Query(default=None, description="as-of 日期（YYYY-MM-DD），可与 year 互校"),
    min_value: float | None = Query(default=None, alias="min", description="下限（需 metric）"),
    max_value: float | None = Query(default=None, alias="max", description="上限（需 metric）"),
    industry: str | None = Query(default=None, description="行业代码或名称（模糊匹配同 CLI）"),
    top: int | None = Query(default=None, description="前 N 名（需 metric，不能与 industry 同用）"),
    ascending: bool = Query(default=False, description="反向排序/取 bottom（需 metric）"),
) -> dict[str, Any]:
    """与 CLI 同语义的筛选/排序查询。

    分发与校验复用 `scripts.industry_screen._dispatch_query`：
    metric+top → query_top；metric+industry → query_industry（带指标历史）；metric → query_metric
    （整年按指标排序或跨年）；industry → query_industry（全指标历史）；year → query_year；
    无参数 → overview。非法参数统一 422 + 中文 message（CLI 为 exit 2）。
    """
    industry_screen = _industry_screen()
    artifact, artifact_path = _load_artifact()
    args = _query_args(
        metric=metric.strip() if metric is not None else None,
        year=year,
        as_of=as_of.strip() if as_of is not None else None,
        industry=industry.strip() if industry is not None else None,
        top=top,
        min_value=min_value,
        max_value=max_value,
        ascending=ascending,
    )
    return _run_query(industry_screen, artifact, artifact_path, args)


def _summary_path(industry_screen: Any) -> Path:
    raw = os.environ.get(BACKTEST_SUMMARY_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(industry_screen.ROOT).joinpath(*BACKTEST_SUMMARY_RELATIVE)


@router.get("/backtest-summary")
def get_backtest_summary() -> dict[str, Any]:
    """回测结果摘要：原样透传 Lead 维护的 `results_summary.json` + 固定 trust 声明。

    文件缺失 → 200 `available=false`（不是错误，也不是伪造数字）；损坏/版本不符 → 422。
    """
    industry_screen = _industry_screen()
    path = _summary_path(industry_screen)
    if not path.is_file():
        return {
            "available": False,
            "message": "回测结果摘要尚未生成",
            "trust": dict(BACKTEST_SUMMARY_TRUST),
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _http_exception(
            422,
            "backtest_summary_unreadable",
            "回测结果摘要文件损坏或不可读，已拒绝展示；请重新生成摘要后再试",
            error=str(exc),
        ) from exc
    if not isinstance(data, dict):
        raise _http_exception(
            422,
            "backtest_summary_invalid",
            "回测结果摘要格式不符合约定（顶层应为对象），已拒绝展示；请重新生成摘要后再试",
        )
    if data.get("schema") != BACKTEST_SUMMARY_SCHEMA:
        raise _http_exception(
            422,
            "backtest_summary_schema_unsupported",
            "回测结果摘要的格式版本不受支持，已拒绝展示；请重新生成摘要后再试",
            error=f"schema={data.get('schema')!r}; expected={BACKTEST_SUMMARY_SCHEMA}",
        )
    return {**data, "available": True, "trust": dict(BACKTEST_SUMMARY_TRUST)}
