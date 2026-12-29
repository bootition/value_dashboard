"""行业研究只读 API（2026-12-29；Web 接入：行业历史面板筛选 + 回测结果摘要）

只读边界
--------
- 不写 DB、不 import 任何写库模块；只读：
  1. 正式库 `backtest.industry_panel_history` + `backtest.industry_panel_manifest`
     （DuckDB `read_only=True`；若当前 Web 进程的 `app.state.duck` 指向同一库则复用它只读
     `read_query`；可用环境变量 `VD_INDUSTRY_DB_PATH` 指向另一个只读库）；
  2. 行业历史面板 artifact（默认 `scripts.industry_screen.DEFAULT_ARTIFACT`，新 25 指标 A 模式路径；
     可用环境变量 `VD_INDUSTRY_HISTORY_ARTIFACT` 覆盖）；
  3. 回测结果摘要 `app/resources/backtest/results_summary.json`（可用环境变量
     `VD_BACKTEST_SUMMARY_PATH` 覆盖）。
- 文件缺失/损坏/信任契约不符时返回明确 HTTP 错误（503/422），绝不返回伪造数据。

数据源选择（2026-12-29 第二轮；只读 DB 优先）
--------------------------------------------
- `VD_INDUSTRY_RESEARCH_SOURCE`：`auto`（默认）| `db` | `artifact`。
  * `auto`：优先正式库；DB 文件/面板表缺失或只读连接失败时回退原 artifact 行为；
    DB 内容不符合契约（坏 manifest/坏行/信任违规）直接 422，不静默掩盖。
  * `db`：只用正式库，不读取 artifact 作为主数据源；缺失 → 503，内容不符 → 422。
  * `artifact`：只用 artifact JSON（旧行为，响应与 CLI `--json` 完全一致）。
- DB 重建：manifest 的 trust/scope/metrics_catalog/not_covered/limitations/provenance/coverage/
  year_meta 原样使用；history 表按 (target_year, industry_code, metric) 还原行业行与全部单元格
  （行 coverage 由成员计数确定性换算，与 artifact 133 行逐值相等；metric_summary 仍由
  `query_year` 从 cells 复算，与 artifact 存储值逐值相等）。重建后仍经
  `validate_artifact` 校验并交给同一 `_dispatch_query`，不另写查询/排序/信任逻辑。
- DB 未持久化的展示性附加字段（`industries[].details/annual_metric_value_source_counts/warnings`、
  `year.label_profile/non_pit_latest_only_derived_inputs/...`、`csv`、年 coverage 的
  `annual_metric_value_source_counts_total`）在 DB-only 时缺省/为空；若本地 artifact 文件的
  sha256 与 manifest `artifact_sha256` 相同（同一快照），则用该 artifact 提供完整字段
  （仅补全展示字段，不改变 DB 对 cells/catalog/trust 的校验）。DB 模式响应追加顶层
  `data_source` 说明实际来源/是否使用匹配 artifact；artifact 模式不追加，保持 CLI 同结构。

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

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

router = APIRouter(prefix="/api/industry-research", tags=["industry-research"])

#: 覆盖行业历史面板 artifact 路径的环境变量（测试/部署指向已有产物）。
INDUSTRY_ARTIFACT_ENV = "VD_INDUSTRY_HISTORY_ARTIFACT"
#: 覆盖回测结果摘要 JSON 路径的环境变量（测试/部署指向已有摘要）。
BACKTEST_SUMMARY_ENV = "VD_BACKTEST_SUMMARY_PATH"
#: 覆盖行业面板 DB 路径的环境变量（默认走请求 app.state.duck 或正式库 data/valuedashboard.duckdb）。
INDUSTRY_DB_ENV = "VD_INDUSTRY_DB_PATH"
#: 行业面板数据源：auto（默认，DB 优先/不可用回退 artifact）| db | artifact。
INDUSTRY_SOURCE_ENV = "VD_INDUSTRY_RESEARCH_SOURCE"
INDUSTRY_SOURCE_MODES = ("auto", "db", "artifact")

#: 正式库行业面板表的写入契约版本（由 scripts/import_industry_panel_history.py 写入）。
PANEL_DB_SCHEMA_VERSION = "industry_panel_history_v1"
DB_HISTORY_TABLE = "backtest.industry_panel_history"
DB_MANIFEST_TABLE = "backtest.industry_panel_manifest"
_DB_INVALID_MESSAGE = (
    "行业面板数据库内容校验失败，已拒绝展示；请重新运行行业面板导入后再试"
)
_DB_MANIFEST_REQUIRED_KEYS = (
    "schema_version",
    "artifact_id",
    "artifact_sha256",
    "generated_at",
    "artifact_schema_version",
    "artifact_kind",
    "trust_level",
    "metric_count",
    "year_count",
    "cell_count",
    "industry_rows_total",
    "trust_json",
    "scope_json",
    "metrics_catalog_json",
    "not_covered_json",
    "limitations_json",
    "provenance_json",
    "coverage_json",
    "year_meta_json",
    "target_years_json",
    "imported_at",
)
_DB_HISTORY_REQUIRED_COLUMNS = (
    "artifact_id",
    "artifact_sha256",
    "generated_at",
    "target_year",
    "as_of",
    "taxonomy",
    "mode",
    "industry_code",
    "industry_name",
    "n_stocks",
    "n_financial_valid",
    "n_price_valid",
    "metric",
    "value",
    "unit",
    "n_effective",
    "n_total",
    "null_reason",
    "status",
    "formula_version",
    "trust_level",
)
#: DB 表未持久化、DB-only 模式因此缺省的展示性附加字段（与匹配 artifact 同快照时补全）。
_DB_ONLY_OMITTED_FIELDS = (
    "artifact.csv",
    "year.coverage.annual_metric_value_source_counts_total",
    "year.industries[].annual_metric_value_source_counts",
    "year.industries[].details",
    "year.industries[].warnings",
    "year.label_profile",
    "year.non_pit_latest_only_derived_inputs",
    "year.year_meta.panel_notes",
    "query(industry history).annual_metric_value_source_counts",
    "query(industry history).warnings",
)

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
    """延迟导入 CLI 查询单一实现（保护打包运行时 Web 启动）；依赖缺失 → 503 可读错误。"""
    try:
        import scripts.industry_screen as industry_screen
    except ImportError as exc:
        raise _http_exception(
            503,
            "industry_screen_dependency_missing",
            "行业研究查询依赖不可用（scripts.industry_screen 未随运行环境提供）；"
            "请检查安装/部署后重试",
            error=f"{type(exc).__name__}: {exc}",
        ) from exc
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


def _load_artifact_from_file(industry_screen: Any) -> tuple[dict[str, Any], Path]:
    """读取并校验 artifact；缺失 → 503（尚未构建），损坏/信任违规 → 422（拒绝展示）。"""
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


# ─── 只读 DB 数据源（2026-12-29 第二轮）─────────────────────────────────────


class _PanelDbUnavailable(Exception):
    """DB 源不可用（文件/表缺失、只读连接失败）：auto 回退 artifact；db 模式 503。"""

    def __init__(self, reason: str, message: str, *, error: str | None = None) -> None:
        super().__init__(error or message)
        self.reason = reason
        self.message = message
        self.error = error


class _PanelDbInvalid(Exception):
    """DB 面板内容与契约不符：一律 422，不静默回退（不掩盖损坏）。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.error = detail


def _resolve_source_mode() -> str:
    raw = os.environ.get(INDUSTRY_SOURCE_ENV, "").strip().lower()
    mode = raw or "auto"
    if mode not in INDUSTRY_SOURCE_MODES:
        raise _http_exception(
            422,
            "industry_source_mode_invalid",
            "行业研究数据源配置非法：只接受 auto / db / artifact（默认 auto：优先正式库）",
            error=f"{INDUSTRY_SOURCE_ENV}={raw!r}",
        )
    return mode


def _request_duck(request: Request | None) -> Any:
    if request is None:
        return None
    state = getattr(getattr(request, "app", None), "state", None)
    if state is None:
        return None
    return getattr(state, "duck", None)


def _same_path(left: Any, right: Any) -> bool:
    try:
        return Path(left).expanduser().resolve() == Path(right).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return False


def _resolve_panel_db(
    industry_screen: Any, request: Request | None
) -> tuple[Path, Any | None]:
    """DB 路径 + 同路径的 app DuckDBStore（同库时复用其只读 read_query）。"""
    raw = os.environ.get(INDUSTRY_DB_ENV, "").strip()
    store = _request_duck(request)
    store_path = getattr(store, "db_path", None) if store is not None else None
    if raw:
        path = Path(raw).expanduser()
        if store_path is not None and _same_path(store_path, path):
            return path, store
        return path, None
    if store_path is not None:
        return Path(store_path), store
    return Path(industry_screen._default_db_path()), None


@contextmanager
def _panel_db_runner(
    db_path: Path, store: Any | None
) -> Iterator[Callable[[str, list[Any] | None], list[dict[str, Any]]]]:
    """产出只读查询函数：store.read_query（同路径）或短生命周期 DuckDB read_only 连接。"""

    def unavailable(exc: BaseException) -> _PanelDbUnavailable:
        return _PanelDbUnavailable(
            "industry_db_unavailable",
            "行业面板数据库暂时不可读（可能正在更新中）；请稍后刷新页面，或等待更新完成后重试",
            error=f"{type(exc).__name__}: {exc}",
        )

    if store is not None and _same_path(getattr(store, "db_path", None), db_path):

        def run_via_store(
            sql: str, params: list[Any] | None = None
        ) -> list[dict[str, Any]]:
            try:
                return store.read_query(sql, params)
            except Exception as exc:
                raise unavailable(exc) from exc

        yield run_via_store
        return

    try:
        import duckdb

        connection = duckdb.connect(str(db_path), read_only=True)
    except Exception as exc:
        raise unavailable(exc) from exc
    try:

        def run_local(sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
            try:
                cursor = connection.execute(sql, params or [])
                columns = [item[0] for item in cursor.description]
                return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
            except Exception as exc:
                raise unavailable(exc) from exc

        yield run_local
    finally:
        connection.close()


def _db_int(manifest: dict[str, str], key: str) -> int:
    raw = manifest.get(key)
    try:
        value = int(str(raw))
    except (TypeError, ValueError) as exc:
        raise _PanelDbInvalid(f"manifest.{key}={raw!r} 不是整数") from exc
    if value < 0:
        raise _PanelDbInvalid(f"manifest.{key}={value} 为负数")
    return value


def _manifest_json(manifest: dict[str, str], key: str) -> Any:
    raw = manifest.get(key)
    if raw is None:
        raise _PanelDbInvalid(f"manifest 缺 key: {key}")
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise _PanelDbInvalid(f"manifest.{key} 不是合法 JSON: {exc}") from exc


def _optional_nonneg_int(value: Any, what: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _PanelDbInvalid(f"{what}={value!r} 不是非负整数（允许 null 或非负整数）")
    return value


def _as_of_text(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_artifact_from_db(
    industry_screen: Any,
    manifest: dict[str, str],
    history_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """从 manifest + history 表只读重建 artifact 核心 payload，并用 validate_artifact 校验。"""
    if manifest.get("schema_version") != PANEL_DB_SCHEMA_VERSION:
        raise _PanelDbInvalid(
            f"manifest.schema_version={manifest.get('schema_version')!r} 不受支持"
            f"（期望 {PANEL_DB_SCHEMA_VERSION}）"
        )
    for key in _DB_MANIFEST_REQUIRED_KEYS:
        if key not in manifest:
            raise _PanelDbInvalid(f"manifest 缺 key: {key}")
    trust = _manifest_json(manifest, "trust_json")
    scope = _manifest_json(manifest, "scope_json")
    catalog = _manifest_json(manifest, "metrics_catalog_json")
    not_covered = _manifest_json(manifest, "not_covered_json")
    limitations = _manifest_json(manifest, "limitations_json")
    provenance = _manifest_json(manifest, "provenance_json")
    coverage = _manifest_json(manifest, "coverage_json")
    year_meta = _manifest_json(manifest, "year_meta_json")
    target_years = _manifest_json(manifest, "target_years_json")
    if not isinstance(catalog, dict) or not catalog:
        raise _PanelDbInvalid("metrics_catalog_json 不是非空对象")
    if not isinstance(year_meta, dict) or not year_meta:
        raise _PanelDbInvalid("year_meta_json 不是非空对象")
    if not isinstance(target_years, list):
        raise _PanelDbInvalid("target_years_json 不是列表")
    artifact_id = manifest["artifact_id"]
    artifact_sha = manifest["artifact_sha256"]
    generated_at = manifest["generated_at"]
    if not isinstance(trust, dict) or trust.get("level") != manifest["trust_level"]:
        raise _PanelDbInvalid("trust_json.level 与 manifest.trust_level 不一致")
    if _db_int(manifest, "metric_count") != len(catalog):
        raise _PanelDbInvalid("manifest.metric_count 与 metrics_catalog 数量不一致")
    if _db_int(manifest, "year_count") != len(year_meta):
        raise _PanelDbInvalid("manifest.year_count 与 year_meta_json 年份数不一致")
    if _db_int(manifest, "cell_count") != len(history_rows):
        raise _PanelDbInvalid("manifest.cell_count 与 history 表行数不一致")
    declared_rows = _db_int(manifest, "industry_rows_total")
    try:
        target_year_ints = [int(str(year)) for year in target_years]
    except (TypeError, ValueError) as exc:
        raise _PanelDbInvalid(f"target_years_json={target_years!r} 含非年份") from exc
    try:
        # 年份键先统一转 int 排序（后续年份表也用这个顺序）；非数字 key 不得冒泡成 500。
        year_key_order = sorted(year_meta, key=int)
        year_meta_keys = [int(key) for key in year_key_order]
    except (TypeError, ValueError) as exc:
        raise _PanelDbInvalid(
            f"year_meta_json 含非整数年份键（年份键不是整数）: {exc}"
        ) from exc
    if target_year_ints != year_meta_keys:
        raise _PanelDbInvalid("target_years_json 与 year_meta_json 年份不一致")
    if not isinstance(provenance, dict):
        raise _PanelDbInvalid("provenance_json 不是对象")

    catalog_metrics = set(catalog)
    year_groups: dict[str, dict[str, list[dict[str, Any]]]] = {}
    identity: dict[tuple[str, str], tuple[Any, ...]] = {}
    seen: set[tuple[str, str, str]] = set()
    for index, row in enumerate(history_rows):
        where = f"history[{index}]"
        missing = [name for name in _DB_HISTORY_REQUIRED_COLUMNS if name not in row]
        if missing:
            raise _PanelDbInvalid(f"{where} 缺少列: {missing}")
        if row.get("artifact_id") != artifact_id:
            raise _PanelDbInvalid(f"{where}.artifact_id 与 manifest.artifact_id 不一致")
        if row.get("artifact_sha256") != artifact_sha:
            raise _PanelDbInvalid(f"{where}.artifact_sha256 与 manifest.artifact_sha256 不一致")
        if row.get("generated_at") != generated_at:
            raise _PanelDbInvalid(f"{where}.generated_at 与 manifest.generated_at 不一致")
        if row.get("trust_level") != manifest["trust_level"]:
            raise _PanelDbInvalid(f"{where}.trust_level 与 manifest.trust_level 不一致")
        target = row.get("target_year")
        if isinstance(target, bool) or not isinstance(target, int):
            raise _PanelDbInvalid(f"{where}.target_year={target!r} 不是整数")
        year_key = str(target)
        ymeta = year_meta.get(year_key)
        if not isinstance(ymeta, dict):
            raise _PanelDbInvalid(f"{where}.target_year={target} 不在 manifest.year_meta_json 中")
        metric = row.get("metric")
        if not isinstance(metric, str) or metric not in catalog:
            raise _PanelDbInvalid(f"{where}.metric={metric!r} 不在 metrics_catalog 中")
        code = row.get("industry_code")
        name = row.get("industry_name")
        if not isinstance(code, str) or not code.strip():
            raise _PanelDbInvalid(f"{where}.industry_code 缺失")
        if not isinstance(name, str) or not name.strip():
            raise _PanelDbInvalid(f"{where}.industry_name 缺失")
        mode = row.get("mode")
        if mode not in ("A", "L"):
            raise _PanelDbInvalid(f"{where}.mode={mode!r} 非 L/A")
        if mode != ymeta.get("mode"):
            raise _PanelDbInvalid(
                f"{where}.mode={mode!r} 与 year_meta_json[{year_key}].mode 不一致"
            )
        if row.get("taxonomy") != ymeta.get("taxonomy"):
            raise _PanelDbInvalid(
                f"{where}.taxonomy 与 year_meta_json[{year_key}].taxonomy 不一致"
            )
        if _as_of_text(row.get("as_of")) != str(ymeta.get("as_of")):
            raise _PanelDbInvalid(f"{where}.as_of 与 year_meta_json[{year_key}].as_of 不一致")
        cell_key = (year_key, code, metric)
        if cell_key in seen:
            raise _PanelDbInvalid(f"{where} 重复 cell: {cell_key}")
        seen.add(cell_key)
        identity_fields = (
            name,
            _optional_nonneg_int(row.get("n_stocks"), f"{where}.n_stocks"),
            _optional_nonneg_int(
                row.get("n_financial_valid"), f"{where}.n_financial_valid"
            ),
            _optional_nonneg_int(row.get("n_price_valid"), f"{where}.n_price_valid"),
            row.get("taxonomy_version"),
            row.get("mode"),
        )
        industry_key = (year_key, code)
        prior = identity.get(industry_key)
        if prior is None:
            identity[industry_key] = identity_fields
        elif prior != identity_fields:
            raise _PanelDbInvalid(f"{where} 同一行业各行身份字段不一致: {industry_key}")
        year_groups.setdefault(year_key, {}).setdefault(code, []).append(row)

    actual_rows_total = sum(len(groups) for groups in year_groups.values())
    if actual_rows_total != declared_rows:
        raise _PanelDbInvalid(
            f"manifest.industry_rows_total={declared_rows} 与 history 行业行数 "
            f"{actual_rows_total} 不一致"
        )

    years: dict[str, Any] = {}
    for year_key in year_key_order:
        ymeta = year_meta[year_key]
        if not isinstance(ymeta, dict):
            raise _PanelDbInvalid(f"year_meta_json[{year_key}] 不是对象")
        if ymeta.get("target_year") != int(year_key):
            raise _PanelDbInvalid(f"year_meta_json[{year_key}].target_year 与键不一致")
        groups = year_groups.get(year_key, {})
        if not groups:
            raise _PanelDbInvalid(f"year_meta_json[{year_key}] 在 history 表没有任何行业行")
        declared_n = ymeta.get("n_industries")
        if isinstance(declared_n, int) and declared_n != len(groups):
            raise _PanelDbInvalid(
                f"year_meta_json[{year_key}].n_industries={declared_n} 与 history 行业数 "
                f"{len(groups)} 不一致"
            )
        industries: list[dict[str, Any]] = []
        for code in sorted(groups):
            cell_rows = groups[code]
            present_metrics = {str(item["metric"]) for item in cell_rows}
            if present_metrics != catalog_metrics:
                missing_metrics = sorted(catalog_metrics - present_metrics)
                extra_metrics = sorted(present_metrics - catalog_metrics)
                raise _PanelDbInvalid(
                    f"year {year_key} industry {code} cells 与 catalog 不一致: "
                    f"missing={missing_metrics} extra={extra_metrics}"
                )
            first = cell_rows[0]
            cells: dict[str, Any] = {}
            for item in cell_rows:
                cells[str(item["metric"])] = {
                    "metric": item["metric"],
                    "value": item["value"],
                    "unit": item["unit"],
                    "n_effective": item["n_effective"],
                    "n_total": item["n_total"],
                    "null_reason": item["null_reason"],
                    "status": item["status"],
                    "formula_version": item.get("formula_version"),
                }
            n_stocks = identity[(year_key, code)][1]
            n_fin = identity[(year_key, code)][2]
            n_price = identity[(year_key, code)][3]
            industry_row: dict[str, Any] = {
                "industry_code": code,
                "industry_name": first["industry_name"],
                "taxonomy": first["taxonomy"],
                "taxonomy_version": first.get("taxonomy_version"),
                "mode": first["mode"],
                "backtest_eligible": False,
                "n_stocks": n_stocks,
                "n_financial_valid": n_fin,
                "n_price_valid": n_price,
                "metrics": cells,
                "formula_version": ymeta.get("formula_version"),
            }
            if isinstance(scope, dict) and isinstance(scope.get("level"), str):
                industry_row["level"] = scope["level"]
            if (
                isinstance(n_stocks, int)
                and n_stocks > 0
                and isinstance(n_fin, int)
                and isinstance(n_price, int)
            ):
                # 与 artifact 行 coverage 同源的确定性换算（真实 133 行逐值相等，probe_equiv）。
                industry_row["coverage"] = {
                    "annual_report": n_fin / n_stocks,
                    "annual_period_eligible": n_fin / n_stocks,
                    "price_and_shares": n_price / n_stocks,
                }
            industries.append(industry_row)
        year_obj = dict(ymeta)
        year_obj["industries"] = industries
        years[year_key] = year_obj

    artifact = {
        "schema_version": manifest["artifact_schema_version"],
        "kind": manifest["artifact_kind"],
        "artifact_id": artifact_id,
        "generated_at": generated_at,
        "trust": trust,
        "scope": scope,
        "metrics_catalog": catalog,
        "not_covered": not_covered,
        "limitations": limitations,
        "provenance": provenance,
        "coverage": coverage,
        "years": years,
    }
    try:
        industry_screen.validate_artifact(artifact)
    except industry_screen.ScreenError as exc:
        raise _PanelDbInvalid(f"由 DB 重建的 artifact 未通过校验: {exc}") from exc
    return artifact


def _load_from_db(
    industry_screen: Any, request: Request | None
) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    db_path, store = _resolve_panel_db(industry_screen, request)
    if not db_path.is_file():
        raise _PanelDbUnavailable(
            "industry_db_not_found",
            "行业面板数据库尚未就绪：未找到正式库文件；请检查数据库路径配置，"
            "或先导入行业面板数据后刷新页面",
            error=f"db_path={db_path}",
        )
    manifest: dict[str, str] = {}
    history_rows: list[dict[str, Any]] = []
    with _panel_db_runner(db_path, store) as run:
        table_rows = run(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_schema = 'backtest' "
            "AND table_name IN ('industry_panel_history', 'industry_panel_manifest')"
        )
        present = {
            str(row.get("table_name")): str(row.get("table_type")) for row in table_rows
        }
        missing_tables = [
            name
            for name in ("industry_panel_history", "industry_panel_manifest")
            if name not in present
        ]
        if missing_tables:
            raise _PanelDbUnavailable(
                "industry_db_tables_missing",
                "行业面板尚未导入正式库：缺少回测库行业面板表；请先运行行业面板导入后重试",
                error=f"missing tables={missing_tables}; db_path={db_path}",
            )
        not_base = {name: kind for name, kind in present.items() if kind != "BASE TABLE"}
        if not_base:
            raise _PanelDbInvalid(f"面板表不是基础表: {not_base}")
        column_rows = run(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'backtest' AND table_name = 'industry_panel_history'"
        )
        columns = {str(row.get("column_name")) for row in column_rows}
        missing_columns = [name for name in _DB_HISTORY_REQUIRED_COLUMNS if name not in columns]
        if missing_columns:
            raise _PanelDbInvalid(f"history 表缺少契约列: {missing_columns}")
        manifest_column_rows = run(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'backtest' AND table_name = 'industry_panel_manifest'"
        )
        manifest_columns = {str(row.get("column_name")) for row in manifest_column_rows}
        missing_manifest_columns = [
            name for name in ("key", "value") if name not in manifest_columns
        ]
        if missing_manifest_columns:
            # 表结构坏不是「DB 不可用」：必须 422 拒绝展示，auto 也不得静默回退 artifact。
            raise _PanelDbInvalid(f"manifest 表缺少契约列: {missing_manifest_columns}")
        manifest_rows = run("SELECT key, value FROM backtest.industry_panel_manifest")
        history_rows = run(
            "SELECT * FROM backtest.industry_panel_history "
            "ORDER BY target_year, industry_code, metric"
        )
    for item in manifest_rows:
        key = item.get("key")
        value = item.get("value")
        if not isinstance(key, str) or not isinstance(value, str):
            raise _PanelDbInvalid("manifest 行 key/value 不是字符串")
        if key in manifest:
            raise _PanelDbInvalid(f"manifest 重复 key: {key}")
        manifest[key] = value
    artifact = _build_artifact_from_db(industry_screen, manifest, history_rows)

    matched: dict[str, Any] | None = None
    matched_path: Path | None = None
    reason: str | None = None
    artifact_path = _artifact_path(industry_screen)
    if artifact_path.is_file():
        try:
            if _sha256_file(artifact_path) == manifest.get("artifact_sha256"):
                matched = industry_screen.load_artifact(artifact_path)
                matched_path = artifact_path
            else:
                reason = "sha_mismatch"
        except (OSError, industry_screen.ScreenError) as exc:
            reason = f"unreadable_or_invalid: {type(exc).__name__}"
    else:
        reason = "not_found"
    if matched is not None:
        serving = matched
        meta_path = matched_path if matched_path is not None else artifact_path
        matched_used = True
    else:
        serving = artifact
        meta_path = db_path
        matched_used = False
    data_source: dict[str, Any] = {
        "mode": "db",
        "db_path": str(db_path),
        "history_table": DB_HISTORY_TABLE,
        "manifest_table": DB_MANIFEST_TABLE,
        "imported_at": manifest.get("imported_at"),
        "artifact_sha256": manifest.get("artifact_sha256"),
        "cell_count": len(history_rows),
        "core_rebuilt_from_db": True,
        "matched_artifact_used": matched_used,
        "matched_artifact_path": str(matched_path) if matched_used else None,
        "matched_artifact_reason": None if matched_used else reason,
        "omitted_fields": [] if matched_used else list(_DB_ONLY_OMITTED_FIELDS),
    }
    return serving, meta_path, data_source


def _load_panel(
    request: Request,
) -> tuple[dict[str, Any], Path, dict[str, Any] | None]:
    """按数据源模式取 artifact；DB 模式返回 data_source 元信息，artifact 模式返回 None。"""
    industry_screen = _industry_screen()
    mode = _resolve_source_mode()
    if mode in ("auto", "db"):
        try:
            return _load_from_db(industry_screen, request)
        except _PanelDbUnavailable as exc:
            if mode == "db":
                raise _http_exception(503, exc.reason, exc.message, error=exc.error) from exc
        except _PanelDbInvalid as exc:
            raise _http_exception(
                422, "industry_db_invalid", _DB_INVALID_MESSAGE, error=exc.error
            ) from exc
    artifact, path = _load_artifact_from_file(industry_screen)
    return artifact, path, None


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
    industry_screen: Any,
    artifact: dict[str, Any],
    artifact_path: Path,
    result: dict[str, Any],
    data_source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """与 CLI `--json` 相同的顶层结构（信任横幅/声明/artifact 元信息 + 查询结果）。"""
    payload = {
        "schema_version": industry_screen.QUERY_SCHEMA_VERSION,
        "trust_banner": industry_screen.TRUST_BANNER,
        "trust": dict(artifact["trust"]),
        "artifact": industry_screen._artifact_meta(artifact, artifact_path),
        **result,
    }
    if data_source is not None:
        payload["data_source"] = data_source
    return payload


def _run_query(
    industry_screen: Any,
    artifact: dict[str, Any],
    artifact_path: Path,
    args: SimpleNamespace,
    data_source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行 CLI 的同一分发入口；ScreenError（含未知指标/年份/行业等）→ 422 + message。"""
    try:
        result = industry_screen._dispatch_query(artifact, artifact_path, args)
    except industry_screen.ScreenError as exc:
        raise _http_exception(422, "invalid_query", str(exc)) from exc
    return _query_envelope(industry_screen, artifact, artifact_path, result, data_source)


@router.get("/overview")
def get_overview(request: Request) -> dict[str, Any]:
    """面板总览：信任横幅/声明、mode A 说明、年份、25 指标目录、覆盖与局限。"""
    artifact, artifact_path, data_source = _load_panel(request)
    industry_screen = _industry_screen()
    result = industry_screen.query_overview(artifact, artifact_path)
    return _query_envelope(industry_screen, artifact, artifact_path, result, data_source)


@router.get("/year/{target_year}")
def get_year(request: Request, target_year: int) -> dict[str, Any]:
    """指定目标财年的全行业面板行（含每格 value/n_effective/n_total/null_reason）。"""
    artifact, artifact_path, data_source = _load_panel(request)
    industry_screen = _industry_screen()
    args = _query_args(year=str(target_year))
    return _run_query(industry_screen, artifact, artifact_path, args, data_source)


@router.get("/query")
def get_query(
    request: Request,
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
    DB 数据源模式下响应追加顶层 `data_source`；artifact 模式保持 CLI 同结构不追加。
    """
    artifact, artifact_path, data_source = _load_panel(request)
    industry_screen = _industry_screen()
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
    return _run_query(industry_screen, artifact, artifact_path, args, data_source)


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
