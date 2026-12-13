"""数据状态页 API (PRD §15)

只读展示：更新时间、覆盖状态、回填状态、重试/缺失摘要。
不提供写操作（PRD DS3）。

写竞争降级：自动更新持有 DuckDB 写锁期间，逐股提交间隙读查询仍会被
串行化拖慢（实测 summary 可达 60s+）。这里在写锁存在时直接返回最近一次
成功计算的结果缓存并标注 stale=true，避免界面被读阻塞；轮询不再重复触发
全量聚合。缓存 60s 有效，无锁时每 60s 重算一次。
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, Request

from app.core.financial_period import CN_TZ
from app.core.missing_conditions import actionable_missing_condition
from app.core.quality.null_reasons import DOMAINS, reason_distribution
from app.core.update_health import load_business_health, read_watchdog_latest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/data-status", tags=["data-status"])

# 空闲态摘要无需每分钟全量重建：正式库一次 build_data_quality_status
# 要扫描 4300 万行 source_audit，约 20-80s。改为 5 分钟 TTL；自动更新
# 结束时前端会主动拉取一次新摘要，因此不会出现“更新已完成但页面仍
# stale”。
_SUMMARY_TTL_SECONDS = 300

# "可行动缺失"口径（禁用字段清单 + SQL 片段）已下沉到 app/core：
# core 需要同一口径的 actionable_missing_count()，此前靠
# `from app.web.api.data_status import _actionable_missing_condition`
# 惰性导入绕环，是本仓唯一一处 core→web 层反转。现在真源只有一个方向：
# web → core（`app/core/missing_conditions.py`）。
#
# 2026-11-19 删：这里原本还有 `_ACTIONABLE_MISSING_SQL = ACTIONABLE_MISSING_SQL`
# 的"向后兼容别名"，注释称"历史测试/脚本仍可照旧导入" —— 但全仓 grep 零个导入方。
# 它与同时删掉的 `_DISABLED_MISSING_FIELDS` 完全同形（import 一个 core 常量 →
# 模块内包一层同名私有别名），存在的唯一效果是让测试能断言一个名字。
# 删除后 `ACTIONABLE_MISSING_SQL` 的 import 也随之失效（F401），一并去掉；
# 真源仍在 `app/core/missing_conditions.py`，`actionable_missing_condition()` 照常用。

_SUMMARY_CACHE: dict[str, dict[str, object]] = {}
_SUMMARY_CACHE_LOCK = threading.Lock()
_SUMMARY_REFRESH_LOCK = threading.Lock()
_SUMMARY_REFRESHING: set[str] = set()

# 指标快照重算任务（页面按钮触发；pending 股票由数据修复脚本登记）
_INDICATOR_RECOMPUTE_KEY = "snapshot_recompute_pending"
_INDICATOR_RECOMPUTE_STATE: dict[str, object] = {
    "status": "idle",
    "pending_codes": [],
    "result": None,
    "error": None,
    "started_at": None,
    "finished_at": None,
}
_INDICATOR_RECOMPUTE_LOCK = threading.Lock()


def _pending_snapshot_codes(sqlite) -> list[str]:
    try:
        rows = sqlite.query(
            "SELECT value FROM data_refresh_state WHERE key = ?",
            [_INDICATOR_RECOMPUTE_KEY],
        )
        if not rows:
            return []
        value = json.loads(rows[0]["value"])
        return [str(code) for code in value if str(code).strip()]
    except Exception:
        return []


def _set_pending_snapshot_codes(sqlite, codes: list[str]) -> None:
    unique = sorted(set(str(code).strip() for code in codes if str(code).strip()))
    sqlite.execute(
        "INSERT INTO data_refresh_state (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
        [_INDICATOR_RECOMPUTE_KEY, json.dumps(unique, ensure_ascii=False)],
    )


def _clear_pending_snapshot_codes(sqlite) -> None:
    with contextlib.suppress(Exception):
        sqlite.execute("DELETE FROM data_refresh_state WHERE key = ?", [_INDICATOR_RECOMPUTE_KEY])


def _recompute_worker(state, duck, sqlite, codes: list[str] | None) -> None:
    try:
        from app.core.indicators.calculator import IndicatorCalculator
        from app.core.storage.update_lock import UpdateLockError, exclusive_update

        # 2026-08-28 提速计划：指标重算与自动更新互斥。复用同一把跨进程
        # 增量更新锁，任何一方先持锁，另一方（自动更新或手动重算）立即让路，
        # 避免 DuckDB 写连接竞争把价格更新拖到 5-8 只/分。
        try:
            with exclusive_update(duck.db_path):
                calc = IndicatorCalculator(duck=duck, sqlite=sqlite)
                result = (
                    calc.compute_snapshot_for_codes(codes)
                    if codes
                    else calc.compute_snapshot_for_all()
                )
        except UpdateLockError:
            result = {"status": "skipped", "reason": "another_update_running"}
        state["result"] = result
        if result.get("status") == "success":
            state["status"] = "success"
            if codes:
                _clear_pending_snapshot_codes(sqlite)
        elif result.get("status") == "skipped":
            state["status"] = "skipped"
            state["error"] = "自动更新正在运行，本次指标重算已让路"
        else:
            state["status"] = "failed"
            state["error"] = result.get("reason") or result.get("gate")
    except Exception as error:
        state["error"] = str(error)
        state["status"] = "failed"
    finally:
        state["finished_at"] = datetime.now(UTC).isoformat()


def _update_write_lock_active(duck) -> bool:
    """任意写锁存在即认为正在写入（保守：宁愿命中缓存也不要卡读）。

    2026-08-14 红队 P2-1：此前只查 `.value-dashboard.update.lock`，
    维护/回填/发布类 CLI 写操作（.duckdb.write.lock）窗口被误判为空闲，
    stale 缓存降级与筛选快照口径标注双双失效。现统一为
    any_write_lock_active（update 锁 OR duckdb 写锁）。
    """
    try:
        from app.core.storage.update_lock import any_write_lock_active

        return any_write_lock_active(duck.db_path)
    except OSError:
        return False


def _summary_cache_key(request: Request) -> str:
    app = getattr(request, "app", request)
    return f"{app.state.duck.db_path}|{app.state.sqlite.db_path}"


def _cached_summary(request: Request, *, allow_stale: bool = False) -> tuple[dict | None, float | None]:
    with _SUMMARY_CACHE_LOCK:
        entry = _SUMMARY_CACHE.get(_summary_cache_key(request))
        if not entry:
            return None, None
        data = entry.get("data")
        if data is None:
            return None, None
        at = float(entry["at"])
        age = time.monotonic() - at
        if not allow_stale and age > _SUMMARY_TTL_SECONDS:
            return None, age
        return (dict(data) if isinstance(data, dict) else None), age


def _store_summary(request: Request, summary: dict) -> None:
    stored = dict(summary)
    stored.setdefault("summary_as_of", datetime.now(UTC).isoformat())
    with _SUMMARY_CACHE_LOCK:
        _SUMMARY_CACHE[_summary_cache_key(request)] = {
            "at": time.monotonic(),
            "data": stored,
        }


# 向后兼容别名：真源在 `app/core/missing_conditions.py`（core 也用它，
# 不能再反过来 import 本模块）。
_actionable_missing_condition = actionable_missing_condition


def _with_operational_health(summary: dict, sqlite) -> dict:
    """Overlay fresh durable/watchdog facts on both fresh and cached summaries."""
    result = dict(summary)
    result["data_health"] = load_business_health(sqlite)
    result["watchdog"] = read_watchdog_latest()
    return result


def _freshness_ages(duck, *, now: datetime | None = None) -> dict:
    """Return price/data staleness ages for the data-status summary.

    ``price_age_days`` = 今天 − 价格表最新交易日；``data_age_days`` =
    价格表最新交易日 − 快照 ``latest_price_date``。后者与 ``calculated_at``
    无关，因此"只刷时间戳"的维护步骤无法把它伪造成 0。

    ``now`` 可注入以便测试（默认取北京时区当前时间）。日期差必须按
    **CN_TZ** 计算：北京 00:00~08:00 期间 UTC 还在前一天，用 UTC 会少算 1 天。
    """
    ages = duck.read_query(
        """SELECT (SELECT MAX(trade_date) FROM price_daily_raw) AS price_latest_date,
                  (SELECT MAX(latest_price_date) FROM indicator_snapshot)
                      AS snapshot_latest_price_date"""
    )[0]
    price_latest = ages.get("price_latest_date")
    snapshot_latest = ages.get("snapshot_latest_price_date")
    today = (now or datetime.now(CN_TZ)).astimezone(CN_TZ).date()
    return {
        "price_latest_date": str(price_latest) if price_latest else None,
        "snapshot_latest_price_date": str(snapshot_latest) if snapshot_latest else None,
        "price_age_days": (today - price_latest).days if price_latest else None,
        "data_age_days": (
            (price_latest - snapshot_latest).days
            if price_latest and snapshot_latest
            else None
        ),
    }


@router.get("/indicator-recompute")
def get_indicator_recompute(request: Request) -> dict:
    """查询指标快照重算任务状态与待处理股票。"""
    with _INDICATOR_RECOMPUTE_LOCK:
        state = dict(_INDICATOR_RECOMPUTE_STATE)
    state["pending_codes"] = _pending_snapshot_codes(request.app.state.sqlite)
    return state


@router.post("/indicator-recompute")
def start_indicator_recompute(request: Request) -> dict:
    """启动指标快照重算任务（有 pending 股票时只算 pending，否则全量）。

    运维级写操作：要求 x-vd-admin-token（不通过未鉴权 /api/session 下发），
    防止任意本机进程反复触发正式库全市场重算（2026-09-08 红队修复）。
    """
    admin_token = getattr(request.app.state, "admin_token", None)
    if not admin_token or request.headers.get("x-vd-admin-token") != admin_token:
        raise HTTPException(status_code=403, detail="admin token required for indicator recompute")
    try:
        stage_rows = request.app.state.sqlite.query(
            "SELECT current_stage FROM auto_update_state WHERE id = 1"
        )
        if stage_rows and stage_rows[0].get("current_stage") == "running":
            raise HTTPException(status_code=409, detail="自动更新正在运行，请等待更新完成后再重算指标快照")
        from app.core.storage.update_lock import update_lock_active

        # 跨进程防护：CLI/另一服务进程持锁时，持久化 current_stage 可能尚未同步，
        # 以锁文件为准直接拒绝，避免重算线程创建后才发现冲突。
        if update_lock_active(request.app.state.duck.db_path):
            raise HTTPException(status_code=409, detail="另一更新任务正在运行，请稍后再重算指标快照")
    except HTTPException:
        raise
    except OSError:
        # 只吞文件系统级探测失败（锁文件不可 stat/不可读），此时"没有锁"
        # 是无证据的乐观推断，如实记日志后放行。
        logger.warning(
            "指标重算前的更新锁探测失败（OSError），按未持锁放行；并发写风险需人工确认",
            exc_info=True,
        )
    # 注意：其余异常**不再**吞掉。此前这里是 `except Exception: pass`，
    # 锁探测一抛错（导入失败/DB 句柄失效/锁文件格式异常）409 守卫就整体
    # 失效，重算线程仍会创建并与更新子进程并发写正式库。宁可 500。
    with _INDICATOR_RECOMPUTE_LOCK:
        if _INDICATOR_RECOMPUTE_STATE.get("status") == "running":
            return dict(_INDICATOR_RECOMPUTE_STATE)
        codes = _pending_snapshot_codes(request.app.state.sqlite) or None
        _INDICATOR_RECOMPUTE_STATE.update({
            "status": "running",
            "pending_codes": codes or [],
            "result": None,
            "error": None,
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None,
        })
        state = dict(_INDICATOR_RECOMPUTE_STATE)
    threading.Thread(
        target=_recompute_worker,
        args=(_INDICATOR_RECOMPUTE_STATE, request.app.state.duck, request.app.state.sqlite, codes),
        name="vd-indicator-recompute",
        daemon=True,
    ).start()
    return state


@router.get("/summary")
def get_summary(request: Request) -> dict:
    """数据状态摘要 (PRD §15 DS2)，stale-while-revalidate。

    同步全量构建（build_data_quality_status）在正式库上需 20s+，
    绝不能阻塞请求线程（曾致前端 15s 超时）。任何情况下都立即返回
    最近缓存（含过期值）或轻量占位，刷新由单例后台线程完成。
    """
    startup_readiness = getattr(request.app.state, "startup_readiness", None)
    write_lock_active = _update_write_lock_active(request.app.state.duck)
    cached, age = _cached_summary(request, allow_stale=True)
    if (
        cached is not None
        and cached.get("checking")
        and isinstance(startup_readiness, dict)
        and not startup_readiness.get("checking")
    ):
        cached = None
    if cached is None:
        cached = _lightweight_summary(request)
        _store_summary(request, cached)
        age = 0.0
    else:
        cached = dict(cached)
        if write_lock_active:
            cached["stale"] = True
            cached["stale_reason"] = "auto_update_active"
            cached["updating"] = True
    # 写锁刚结束但缓存是在更新开始前生成的：即使 TTL 未到也必须后台重建。
    # 短更新（<5 分钟）以前会直接返回旧缓存且无 stale 标记，状态页显示
    # 旧 last_update/覆盖数直到 TTL 到期（2026-09-08 红队修复）。
    update_just_finished = bool(cached.get("updating")) and not write_lock_active
    if update_just_finished:
        cached["stale_reason"] = "summary_refreshing_after_update"
    needs_refresh = (
        (age is None or age > _SUMMARY_TTL_SECONDS or bool(cached.get("checking")) or update_just_finished)
        and not write_lock_active
    )
    if needs_refresh:
        _ensure_summary_refresh(request)
    return _with_operational_health(cached, request.app.state.sqlite)


def _ensure_summary_refresh(request: Request) -> None:
    """Start a single-flight background refresh; never blocks the request."""
    key = _summary_cache_key(request)
    with _SUMMARY_REFRESH_LOCK:
        if key in _SUMMARY_REFRESHING:
            return
        _SUMMARY_REFRESHING.add(key)
    threading.Thread(
        target=_refresh_summary_worker,
        args=(request.app.state, key),
        name="vd-summary-refresh",
        daemon=True,
    ).start()


def _refresh_summary_worker(state, key: str) -> None:
    """Rebuild the summary off the request path and publish it atomically.

    Skips while the auto-update writer lock is active: the background build
    would otherwise open the DuckDB file concurrently with the update's own
    connections (Windows race, see duckdb_store.read_connection), and a stale
    cache is exactly what the writer-active contract already promises.
    """
    try:
        if _update_write_lock_active(state.duck):
            return
        # 后台全量核对是 DuckDB 内存消耗大户。连接配置已在 database.*
        # 统一为 8GB/2线程/preserve=false；不能再调用 memory_limit()
        # 制造差异配置——同一进程内不同配置并发连接会被 DuckDB 拒绝，
        # 普通 K 线/详情/自选查询会重试约 28s 后 500（2026-09-02 实测）。
        summary = _build_summary_from_state(state)
        summary.setdefault("summary_as_of", datetime.now(UTC).isoformat())
        with _SUMMARY_CACHE_LOCK:
            _SUMMARY_CACHE[key] = {"at": time.monotonic(), "data": dict(summary)}
    except Exception as error:
        logger.warning("后台 summary 刷新失败: %s", error)
    finally:
        with _SUMMARY_REFRESH_LOCK:
            _SUMMARY_REFRESHING.discard(key)


def _expensive_health_placeholder(request: Request) -> dict:
    """状态页占位摘要里的 `asset_health` 片段（保持载荷形状一致）。

    2026-11-14（reports/122 §2.4 J10）：体检分两档 —— 状态页只跑 cheap
    （<5s），expensive（归档交叉核验 ~35s）只由 `vd data doctor` 全量或每日
    定时跑。没有缓存时必须显式标 `not_run`，**不能留空/undefined**：
    前端无法区分"从未跑过"和"字段还没实现"。
    """
    from app.core.quality.asset_health import DEFAULT_SCHEDULE, load_expensive_summary

    # 兼容两种入参：FastAPI Request（.app.state）与裸 app.state。
    sqlite = None
    try:
        sqlite = request.app.state.sqlite
    except Exception:  # noqa: BLE001 - 占位摘要绝不能被状态库缺失打挂
        sqlite = getattr(request, "sqlite", None)
    return {
        "tier": "cheap",
        "schedule": dict(DEFAULT_SCHEDULE),
        "findings": [],
        "p1_codes": [],
        "expensive": load_expensive_summary(sqlite),
    }


def _iso_date_or_none(value: object) -> str | None:
    """DuckDB 的 DATE/DATETIME → ISO 字符串；空值 → None。"""
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    return str(value) or None


def _lightweight_dates(request: Request) -> dict:
    """占位摘要里的 `dates` 片段：**一条** SQL 拿四个单列 MAX（毫秒级）。

    reports/199 §3：这里原本是 `dates: {}`，前端取不到值就把「价格截至 —，
    财报报告期截至 —」当成事实渲染 —— 请求是 200，页面上没有任何错误提示。

    口径只求**方向正确**：占位摘要只在"缓存冷启动 / 自动更新持锁"这几秒出现，
    `latest_complete` 直接取 `MAX(report_date)`，不跑完整摘要里那套"关键字段
    非空"的 FILTER；完整口径仍由后台刷新 `_build_summary_from_state()` 给出。
    因此这里 `latest_record` 与 `latest_complete` 同值，只为保持载荷形状与完整
    摘要一致（前端按同一形状解析，不该按摘要来源分叉）。

    任何异常（表缺失、写锁未释放、duck 句柄失效……）都必须吞掉退回 `{}`：
    占位摘要存在的全部意义是"宁可少信息，绝不把状态页打成 500"。
    """
    sql = """SELECT (SELECT MAX(trade_date) FROM price_daily_raw) AS price_latest,
                  (SELECT MAX(report_date) FROM balance_sheet) AS balance_latest,
                  (SELECT MAX(report_date) FROM income_statement) AS income_latest,
                  (SELECT MAX(report_date) FROM cash_flow) AS cash_flow_latest"""
    try:
        row = request.app.state.duck.read_query(sql)[0]
        return {
            "price": _iso_date_or_none(row.get("price_latest")),
            "balance_sheet": {
                "latest_record": _iso_date_or_none(row.get("balance_latest")),
                "latest_complete": _iso_date_or_none(row.get("balance_latest")),
            },
            "income_statement": {
                "latest_record": _iso_date_or_none(row.get("income_latest")),
                "latest_complete": _iso_date_or_none(row.get("income_latest")),
            },
            "cash_flow": {
                "latest_record": _iso_date_or_none(row.get("cash_flow_latest")),
                "latest_complete": _iso_date_or_none(row.get("cash_flow_latest")),
            },
        }
    except Exception:  # noqa: BLE001 - 查日期失败也不许把占位摘要打成 500
        return {}


def _lightweight_summary(request: Request) -> dict:
    """Return a minimal summary when the writer lock is active and no cache exists.

    Mirrors the checking placeholder shape so the frontend renders
    "正在核对数据/自动更新中" instead of timing out. Carries the last
    successful job time so the page never falls back to "尚未初始化".
    """
    startup_readiness = getattr(request.app.state, "startup_readiness", None)
    if not isinstance(startup_readiness, dict):
        from app.core.data_quality import checking_data_readiness

        startup_readiness = checking_data_readiness()
    # reports/199 §3：这里原本原样复制 `startup_readiness`，而启动预热跑完后它是
    # `checking=False, ready=True` —— 与顶层 `checking=True` 自相矛盾，前端因此走
    # "数据可研究"分支，把取不到的日期渲染成「—」当成事实。占位摘要期间必须说
    # "正在核对"：显式置 `checking=True`，`ready` 保留原值（它是"上一次已知的判断"，
    # 不代表这次的摘要已经算完）。代价是预热结束到首次摘要算完之间，页面显示
    # "核对中"而不是"可研究" —— 这比显示一个破折号更接近真相。
    readiness = dict(startup_readiness)
    readiness["checking"] = True
    last_update: str | None = None
    try:
        rows = request.app.state.sqlite.query(
            "SELECT finished_at FROM job_logs "
            "WHERE status = 'success' ORDER BY finished_at DESC LIMIT 1"
        )
        if rows and rows[0].get("finished_at"):
            last_update = str(rows[0]["finished_at"])
    except Exception:
        last_update = None
    # reports/199 §3：占位摘要不再交白卷（`dates: {}` 会被前端渲染成「—」）。
    dates = _lightweight_dates(request)
    summary = {
        "data_quality": {
            "minimum_data_readiness": readiness,
            "dates": dates,
            "dividends": {},
            "lineage": {},
            "code_identity": {},
            "operations": {},
            "warning_codes": [],
            # 占位摘要同样要带 asset_health（含 expensive 上次运行摘要）
            "asset_health": _expensive_health_placeholder(request),
        },
        "minimum_data_readiness": readiness,
        "stock_count": 0,
        "price_raw_count": 0,
        "price_qfq_count": 0,
        "retry_count": 0,
        "missing_count": 0,
        "last_update": last_update,
        "recent_jobs": [],
        "stale": True,
        "stale_reason": "auto_update_active_no_cache",
        "checking": True,
    }
    return _with_operational_health(summary, request.app.state.sqlite)


def _build_summary_from_state(state) -> dict:
    """Full summary build off the request path (background refresh)."""
    duck = state.duck
    sqlite = state.sqlite

    from app.core.data_quality import build_data_quality_status_cached

    startup_readiness = getattr(state, "startup_readiness", None)
    if isinstance(startup_readiness, dict) and startup_readiness.get("checking"):
        return _with_operational_health({
            "data_quality": {
                "minimum_data_readiness": dict(startup_readiness),
                "dates": {},
                "dividends": {},
                "lineage": {},
                "code_identity": {},
                "operations": {},
                "warning_codes": [],
                "asset_health": _expensive_health_placeholder(state),
            },
            "minimum_data_readiness": dict(startup_readiness),
            "checking": True,
        }, sqlite)

    try:
        summary: dict = {"data_quality": build_data_quality_status_cached(duck, sqlite)}
    except Exception as error:
        raise HTTPException(status_code=503, detail="data quality status is unavailable") from error
    errors: list[str] = []
    # Status is a live read; startup state is only a historical initialization result.
    summary["minimum_data_readiness"] = summary["data_quality"]["minimum_data_readiness"]

    # 股票覆盖
    try:
        row = duck.read_query("SELECT COUNT(*) as cnt FROM stock_meta WHERE is_listed IS TRUE")
        summary["stock_count"] = row[0]["cnt"]
    except Exception:
        summary["stock_count"] = 0
        errors.append("stock_count")

    # 价格覆盖
    try:
        row = duck.read_query(
            """SELECT COUNT(DISTINCT price.stock_code) as cnt FROM price_daily_raw price
               JOIN stock_meta stock ON stock.stock_code = price.stock_code
               WHERE stock.is_listed IS TRUE"""
        )
        summary["price_raw_count"] = row[0]["cnt"]
    except Exception:
        summary["price_raw_count"] = 0
        errors.append("price_raw_count")

    try:
        row = duck.read_query(
            """SELECT COUNT(DISTINCT price.stock_code) as cnt FROM price_daily_qfq price
               JOIN stock_meta stock ON stock.stock_code = price.stock_code
               WHERE stock.is_listed IS TRUE"""
        )
        summary["price_qfq_count"] = row[0]["cnt"]
    except Exception:
        summary["price_qfq_count"] = 0
        errors.append("price_qfq_count")

    try:
        target_rows = sqlite.query(
            """SELECT MAX(trade_date) AS target_date FROM trading_dates
               WHERE trade_date <= CASE
                 WHEN time('now', 'localtime') < '15:30:00'
                 THEN date('now', 'localtime', '-1 day')
                 ELSE date('now', 'localtime')
               END"""
        )
        target_date = target_rows[0]["target_date"] if target_rows else None
        freshness = duck.read_query(
            """WITH raw AS (
                 SELECT stock_code, MAX(trade_date) AS latest FROM price_daily_raw GROUP BY stock_code
               ), qfq AS (
                 SELECT stock_code, MAX(trade_date) AS latest FROM price_daily_qfq GROUP BY stock_code
               )
               SELECT COUNT(*) AS active_count,
                      COUNT(*) FILTER (WHERE raw.latest >= ?) AS raw_current_count,
                      COUNT(*) FILTER (WHERE qfq.latest >= ?) AS qfq_current_count,
                      COUNT(*) FILTER (WHERE raw.latest >= ? AND qfq.latest >= ?) AS complete_count
               FROM stock_meta stock
               LEFT JOIN raw ON raw.stock_code = stock.stock_code
               LEFT JOIN qfq ON qfq.stock_code = stock.stock_code
               WHERE stock.is_listed IS TRUE
                 AND COALESCE(stock.is_suspended, FALSE) IS FALSE""",
            [target_date, target_date, target_date, target_date],
        )[0]
        summary["price_freshness"] = {"target_date": target_date, **freshness}
    except Exception:
        summary["price_freshness"] = None
        errors.append("price_freshness")

    # 2026-11-12 P2（契约 §6）：陈旧度不能只看 calculated_at。
    # refresh_treasury_spreads 每次成功都会把全表 calculated_at 刷成当天，
    # 于是 snapshot_age_days 永远是 0，14 天的真实价格陈旧被伪装修复。
    # 这里额外暴露 data_age_days = 价格表最新交易日 − 快照 latest_price_date，
    # 它只由数值本身决定，任何"只刷时间戳"的步骤都改不动它。
    # 2026-11-13 P2 时区回归：口径统一到 CN_TZ（与
    # stock_detail.build_freshness_metadata 一致）。用 UTC 时，北京 00:00~08:00
    # 期间 UTC 仍是前一天，price_age_days 会少算 1 天。
    try:
        summary["freshness"] = _freshness_ages(duck)
        if isinstance(summary.get("price_freshness"), dict):
            summary["price_freshness"].update(summary["freshness"])
    except Exception:
        summary["freshness"] = None
        if isinstance(summary.get("price_freshness"), dict):
            summary["price_freshness"].update({
                "price_age_days": None, "data_age_days": None,
            })
        errors.append("freshness")

    # 价格回填状态 (PRD §6.1 D4: 上市以来全部可得数据)
    try:
        row = duck.read_query(
            "SELECT MIN(trade_date) as earliest, MAX(trade_date) as latest, "
            "COUNT(DISTINCT stock_code) as stocks, COUNT(*) as total_rows "
            "FROM price_daily_raw"
        )
        # 真实回填缺口: 对比每只股票的最早价格日 vs 上市日
        gap_row = duck.read_query(
            """
            SELECT
                COUNT(CASE WHEN p.earliest_price IS NULL THEN 1 END) as no_price,
                COUNT(CASE WHEN p.earliest_price IS NOT NULL
                             AND s.listing_date IS NOT NULL
                             AND p.earliest_price > s.listing_date + INTERVAL '30 days' THEN 1 END) as incomplete,
                COUNT(CASE WHEN p.earliest_price IS NOT NULL
                             AND s.listing_date IS NULL THEN 1 END) as unknown_listing_date,
                COUNT(CASE WHEN p.earliest_price IS NOT NULL
                             AND s.listing_date IS NOT NULL
                             AND p.earliest_price <= s.listing_date + INTERVAL '30 days' THEN 1 END) as complete
            FROM stock_meta s
            LEFT JOIN (
                SELECT stock_code, MIN(trade_date) as earliest_price
                FROM price_daily_raw GROUP BY stock_code
            ) p ON s.stock_code = p.stock_code
            WHERE s.is_listed IS TRUE
            """
        )
        summary["price_backfill"] = {
            "earliest_date": str(row[0]["earliest"]) if row[0]["earliest"] else None,
            "latest_date": str(row[0]["latest"]) if row[0]["latest"] else None,
            "stock_count": row[0]["stocks"],
            "total_rows": row[0]["total_rows"],
            "gap": {
                "no_price": gap_row[0]["no_price"],
                "incomplete": gap_row[0]["incomplete"],
                "unknown_listing_date": gap_row[0]["unknown_listing_date"],
                "complete": gap_row[0]["complete"],
            },
        }
    except Exception:
        summary["price_backfill"] = None
        errors.append("price_backfill")

    # 分红回填状态 (PRD §6.4: 分红/送股/转增/配股)
    try:
        div_row = duck.read_query(
            """
            SELECT
                COUNT(*) as total_rows,
                COUNT(DISTINCT stock_code) as stocks,
                MIN(ex_date) as earliest,
                MAX(ex_date) as latest,
                COUNT(stock_dividend) as has_stock_div,
                COUNT(transfer_share) as has_transfer,
                COUNT(rights_issue) as has_rights
            FROM dividends
            """
        )
        summary["dividends"] = {
            "total_rows": div_row[0]["total_rows"],
            "stocks": div_row[0]["stocks"],
            "earliest": str(div_row[0]["earliest"]) if div_row[0]["earliest"] else None,
            "latest": str(div_row[0]["latest"]) if div_row[0]["latest"] else None,
            "stock_dividend_filled": div_row[0]["has_stock_div"],
            "transfer_share_filled": div_row[0]["has_transfer"],
            "rights_issue_filled": div_row[0]["has_rights"],
        }
    except Exception:
        summary["dividends"] = None
        errors.append("dividends")

    # xdxr 状态
    try:
        xdxr_row = duck.read_query(
            "SELECT COUNT(*) as total_rows, COUNT(DISTINCT stock_code) as stocks, "
            "MIN(event_date) as earliest, MAX(event_date) as latest "
            "FROM xdxr"
        )
        summary["xdxr"] = {
            "total_rows": xdxr_row[0]["total_rows"],
            "stocks": xdxr_row[0]["stocks"],
            "earliest": str(xdxr_row[0]["earliest"]) if xdxr_row[0]["earliest"] else None,
            "latest": str(xdxr_row[0]["latest"]) if xdxr_row[0]["latest"] else None,
        }
    except Exception:
        summary["xdxr"] = None
        errors.append("xdxr")

    # 财务覆盖
    for table in ["balance_sheet", "income_statement", "cash_flow"]:
        try:
            row = duck.read_query(
                f"SELECT COUNT(DISTINCT stock_code) as cnt, "
                f"MIN(report_date) as earliest, MAX(report_date) as latest "
                f"FROM {table}"
            )
            summary[f"{table}_count"] = row[0]["cnt"]
            summary[f"{table}_range"] = {
                "earliest": str(row[0]["earliest"]) if row[0]["earliest"] else None,
                "latest": str(row[0]["latest"]) if row[0]["latest"] else None,
            }
        except Exception:
            summary[f"{table}_count"] = 0
            summary[f"{table}_range"] = None
            errors.append(table)

    # 指标快照覆盖
    try:
        row = duck.read_query(
            "SELECT COUNT(*) as cnt, MIN(report_date) as earliest, MAX(report_date) as latest "
            "FROM indicator_snapshot"
        )
        summary["indicator_snapshot_count"] = row[0]["cnt"]
        summary["indicator_snapshot_range"] = {
            "earliest": str(row[0]["earliest"]) if row[0]["earliest"] else None,
            "latest": str(row[0]["latest"]) if row[0]["latest"] else None,
        }
    except Exception:
        summary["indicator_snapshot_count"] = 0
        summary["indicator_snapshot_range"] = None
        errors.append("indicator_snapshot")

    # 最近一次更新执行时间（success/partial/failed 都记录），
    # 避免 partial 更新实际推进了数据、但 UI 仍显示几天前的“成功时间”。
    try:
        row = sqlite.query(
            "SELECT finished_at, job_type, status FROM job_logs "
            "WHERE finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 5"
        )
        summary["recent_jobs"] = row
        summary["last_update"] = row[0]["finished_at"] if row else None
        summary["last_update_status"] = row[0]["status"] if row else None
    except Exception:
        summary["recent_jobs"] = []
        summary["last_update"] = None
        summary["last_update_status"] = None
        errors.append("recent_jobs")

    # 最近一次完全成功的完整更新（仍保留，用于区分 partial/failed）。
    try:
        success_row = sqlite.query(
            "SELECT finished_at FROM job_logs "
            "WHERE status='success' ORDER BY finished_at DESC LIMIT 1"
        )
        summary["last_full_success_at"] = success_row[0]["finished_at"] if success_row else None
    except Exception:
        summary["last_full_success_at"] = None
        errors.append("last_full_success_at")

    # 重试/缺失摘要
    try:
        row = sqlite.query("SELECT COUNT(*) as cnt FROM retry_list")
        summary["retry_count"] = row[0]["cnt"]
    except Exception:
        summary["retry_count"] = 0
        errors.append("retry_count")

    try:
        # 2026-11-12 P1（契约 §3）：missing_count 只能有一个口径——
        # resolved_at IS NULL 且可行动，与 CLI / update.py 共用同一函数，
        # 禁止再在这里内联 COUNT(*)。
        from app.core.data_quality import actionable_missing_count

        summary["missing_count"] = actionable_missing_count(sqlite)
    except Exception:
        summary["missing_count"] = 0
        errors.append("missing_count")

    # PDF解析失败任务摘要
    try:
        row = sqlite.query(
            "SELECT COUNT(*) as cnt, "
            "COUNT(CASE WHEN status='pending' THEN 1 END) as pending "
            "FROM pdf_tasks"
        )
        summary["pdf_tasks"] = row[0] if row else {"cnt": 0, "pending": 0}
    except Exception:
        summary["pdf_tasks"] = {"cnt": 0, "pending": 0}
        errors.append("pdf_tasks")

    # 备份摘要
    try:
        row = sqlite.query(
            "SELECT COUNT(*) as cnt, "
            "MAX(created_at) as latest, "
            "SUM(CASE WHEN type='full' THEN 1 ELSE 0 END) as full_count "
            "FROM backup_registry"
        )
        summary["backup"] = row[0] if row else {"cnt": 0, "latest": None, "full_count": 0}
    except Exception:
        summary["backup"] = {"cnt": 0, "latest": None, "full_count": 0}
        errors.append("backup")

    # CSRC 行业覆盖
    try:
        row = duck.read_query(
            "SELECT COUNT(*) as cnt FROM stock_meta WHERE csrc_l1 IS NOT NULL"
        )
        summary["csrc_industry_count"] = row[0]["cnt"]
    except Exception:
        summary["csrc_industry_count"] = 0
        errors.append("csrc_industry_count")

    # PRD §6.4/§15: 各数据域最新日期（股本/上市名单/除权/CSRC 刷新）
    try:
        meta_row = duck.read_query(
            """SELECT
                   COUNT(*) AS total,
                   COUNT(total_shares) AS with_shares,
                   COUNT(circ_shares) AS with_circ_shares,
                   MAX(updated_at) AS latest_updated
               FROM stock_meta"""
        )
        summary["share_capital"] = {
            "latest_updated": str(meta_row[0]["latest_updated"]) if meta_row[0]["latest_updated"] else None,
            "with_shares": meta_row[0]["with_shares"],
            "with_circ_shares": meta_row[0]["with_circ_shares"],
        }
    except Exception:
        summary["share_capital"] = None
        errors.append("share_capital")

    try:
        refresh_rows = {
            row["key"]: row["value"]
            for row in sqlite.query(
                """SELECT key, value FROM data_refresh_state
                   WHERE key IN ('stock_list_last_refresh', 'listing_info_last_refresh',
                                  'csrc_industry_last_refresh', 'price_update_last_rate')"""
            )
        }
        summary["listing_info"] = {
            "stock_list_refreshed_at": refresh_rows.get("stock_list_last_refresh"),
            "listing_info_refreshed_at": refresh_rows.get("listing_info_last_refresh"),
        }
        summary["csrc_industry_refresh"] = {
            "last_refresh": refresh_rows.get("csrc_industry_last_refresh"),
        }
        rate_value = refresh_rows.get("price_update_last_rate")
        summary["price_update_rate"] = json.loads(rate_value) if rate_value else None
    except Exception:
        summary["listing_info"] = None
        summary["csrc_industry_refresh"] = None
        summary["price_update_rate"] = None
        errors.append("data_refresh_state")

    if errors:
        raise HTTPException(status_code=503, detail={"error": "data status is partially unavailable", "fields": errors})

    return _with_operational_health(summary, sqlite)


@router.post("/auto-update/trigger")
def trigger_auto_update(request: Request) -> dict:
    """手动/start.bat 触发一轮自动更新（使用运维令牌）。

    服务长期运行时，start.bat 再次打开会检测到已有实例；此端点让
    已有实例无需重启即可启动更新子进程（2026-09-08 修复）。
    """
    admin_token = getattr(request.app.state, "admin_token", None)
    if not admin_token or request.headers.get("x-vd-admin-token") != admin_token:
        raise HTTPException(status_code=403, detail="admin token required")
    try:
        from app.web.main import (
            auto_update_child_is_active,
            auto_update_is_due,
            recover_interrupted_auto_update,
        )

        # 进程内子进程标记优先：子进程刚 spawn、尚未写出锁文件时也不能重复启动。
        if auto_update_child_is_active():
            return {"triggered": False, "reason": "already_running"}
        from app.core.storage.update_lock import any_write_lock_active

        if any_write_lock_active(request.app.state.duck.db_path):
            return {"triggered": False, "reason": "another_update_running"}
        stage_rows = request.app.state.sqlite.query(
            "SELECT current_stage FROM auto_update_state WHERE id = 1"
        )
        if stage_rows and stage_rows[0].get("current_stage") == "running":
            # 没有活跃子进程/锁，却仍持久化为 running：典型是原生崩溃
            # （2026-10-29 0xc0000409）或控制台被关闭。必须先结算悬挂
            # job/状态，否则 start.bat 的 trigger 会永远 already_running。
            logger.warning("发现无属主的 running 自动更新标记，执行崩溃恢复")
            recover_interrupted_auto_update(
                request.app.state.duck,
                request.app.state.sqlite,
                reason="stale_running_marker_recovered",
            )
        # 价格已经覆盖最近一个应收盘交易日时，无需为"再次打开 start.bat"
        # 启动一整轮无意义更新；到期的 retry 任务仍会由调度器触发。
        if not auto_update_is_due(request.app.state.duck, request.app.state.sqlite):
            return {"triggered": False, "reason": "already_up_to_date"}
    except HTTPException:
        raise
    except Exception:
        pass

    threading.Thread(
        target=_run_auto_update_child_in_process,
        args=(request.app.state.duck, request.app.state.sqlite),
        name="vd-triggered-auto-update",
        daemon=True,
    ).start()
    return {"triggered": True}


def _run_auto_update_child_in_process(duck, sqlite) -> None:
    from app.web.main import run_auto_update_child

    run_auto_update_child(duck, sqlite)


@router.get("/auto-update")
def get_auto_update_status(request: Request) -> dict:
    """自动更新状态（PRD §15 只读展示）"""
    sqlite = request.app.state.sqlite

    try:
        table_exists = sqlite.query(
            "SELECT 1 AS present FROM sqlite_master WHERE type = 'table' AND name = 'auto_update_state'"
        )
        if not table_exists:
            return {
                "state": "enabled", "enabled": True, "paused": False,
                "current_stage": "idle", "progress": {}, "last_error": None,
                "last_success_at": None, "last_result": None,
                "last_skip_reason": None, "updated_at": None,
            }
        rows = sqlite.query(
            """SELECT state, paused, current_stage, progress_json, last_error,
                      last_success_at, updated_at
               FROM auto_update_state WHERE id = 1"""
        )
        if not rows:
            return {
                "state": "enabled", "enabled": True, "paused": False,
                "current_stage": "idle", "progress": {}, "last_error": None,
                "last_success_at": None, "last_result": None,
                "last_skip_reason": None, "updated_at": None,
            }
        row = rows[0]
        try:
            progress = json.loads(row.get("progress_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            progress = {}
        state = row.get("state") or "enabled"
        paused = bool(row.get("paused"))
        latest_job = None
        try:
            job_rows = sqlite.query(
                """SELECT id, status, started_at, finished_at
                   FROM job_logs WHERE job_type = 'incremental_update'
                   ORDER BY id DESC LIMIT 1"""
            )
            if job_rows:
                latest_job = job_rows[0]
        except Exception:
            latest_job = None
        return {
            "state": "paused" if paused and state == "enabled" else state,
            "enabled": state != "disabled",
            "paused": paused,
            "current_stage": row.get("current_stage") or "idle",
            "progress": progress,
            "last_error": row.get("last_error"),
            "last_success_at": row.get("last_success_at"),
            "last_result": progress.get("status"),
            "last_skip_reason": progress.get("reason"),
            "updated_at": row.get("updated_at"),
            # 控制器状态可能因进程重启而先显示 finished/idle，
            # 但 job_logs 里仍有 running 作业；前端据此显示“后台仍在推进”。
            "latest_job": latest_job,
        }
    except Exception as error:
        raise HTTPException(status_code=503, detail=f"auto update status is unavailable: {error}") from error


@router.get("/retry-list")
def get_retry_list(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    data_type: str | None = Query(None, description="按 data_type 过滤（如 treasury_yield_curve）"),
) -> dict:
    """重试列表摘要（D-4：支持按数据域过滤，区分国债/股本等低频域条目）"""
    sqlite = request.app.state.sqlite
    try:
        if data_type:
            rows = sqlite.query(
                "SELECT stock_code, data_type, adapter, error, retry_count "
                "FROM retry_list WHERE data_type = ? LIMIT ?",
                [data_type, limit],
            )
        else:
            rows = sqlite.query(
                "SELECT stock_code, data_type, adapter, error, retry_count "
                "FROM retry_list LIMIT ?",
                [limit],
            )
        return {"count": len(rows), "items": rows}
    except Exception as error:
        raise HTTPException(status_code=503, detail="retry list is unavailable") from error


@router.get("/missing-list")
def get_missing_list(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    field_prefix: str | None = Query(None, description="按 field_name 前缀过滤（如 treasury_curve）"),
) -> dict:
    """缺失列表摘要（D-4：支持按字段前缀过滤）"""
    sqlite = request.app.state.sqlite
    try:
        condition, disabled = _actionable_missing_condition()
        if field_prefix:
            rows = sqlite.query(
                f"SELECT stock_code, field_name, reason_code "
                f"FROM missing_list WHERE resolved_at IS NULL "
                f"AND field_name LIKE ? AND {condition} LIMIT ?",
                [f"{field_prefix}%", *disabled, limit],
            )
            total = sqlite.query(
                f"SELECT COUNT(*) AS c FROM missing_list "
                f"WHERE resolved_at IS NULL AND field_name LIKE ? AND {condition}",
                [f"{field_prefix}%", *disabled],
            )
        else:
            rows = sqlite.query(
                f"SELECT stock_code, field_name, reason_code "
                f"FROM missing_list WHERE resolved_at IS NULL "
                f"AND {condition} LIMIT ?",
                [*disabled, limit],
            )
            total = sqlite.query(
                f"SELECT COUNT(*) AS c FROM missing_list "
                f"WHERE resolved_at IS NULL AND {condition}",
                disabled,
            )
        count = total[0]["c"] if total else len(rows)
        return {"count": count, "items": rows}
    except Exception as error:
        raise HTTPException(status_code=503, detail="missing list is unavailable") from error


@router.get("/null-reasons")
def get_null_reasons(
    request: Request,
    report_date: str | None = Query(
        None,
        description="报告期 YYYY-MM-DD；缺省取最近一次清扫的报告期",
    ),
    domain: str | None = Query(
        None,
        description=(
            "指标域：snapshot | ext | income | balance | cashflow；缺省返回全部"
        ),
    ),
) -> dict:
    """指标 NULL 原因分布（只读，reports/119 §5 P2-1）。

    背景：`indicator_snapshot` / `indicator_ext` 的 NULL 混了 6 种含义
    （源缺失 / 不适用 / 分母无效 / 没去抓 / 被遮蔽 / 该算没算），前端却统一
    画成「—」，用户无法区分「没有」和「坏了」。本端点把清扫器
    （`scripts/classify_null_reasons.py`）写入的稀疏表
    `indicator_null_reason` 按字段聚合成 `{field: {reason: count}}`，
    让状态页能看出「哪个指标为什么空」。

    只读：一条聚合查询扫的是稀疏表（万级行），不碰指标表，因此不参与
    写竞争降级，写锁存在时直接读最近一次落库的结果。
    """
    if domain is not None and domain not in DOMAINS:
        raise HTTPException(
            status_code=400,
            detail=f"unknown domain {domain!r}, expected one of {list(DOMAINS)}",
        )
    parsed_date = None
    if report_date:
        try:
            parsed_date = datetime.strptime(report_date, "%Y-%m-%d").date()
        except ValueError as error:
            raise HTTPException(
                status_code=400, detail=f"report_date must be YYYY-MM-DD, got {report_date!r}"
            ) from error
    try:
        return reason_distribution(
            request.app.state.duck, report_date=parsed_date, domain=domain
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(
            status_code=503, detail=f"null reason distribution is unavailable: {error}"
        ) from error
