"""Web 服务入口 - FastAPI 服务器"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse

from app.core.config import Config, is_frozen_runtime
from app.core.financial_period import cn_now
from app.core.storage.duckdb_store import DuckDBReadLockedError, DuckDBStore
from app.core.storage.path_policy import (
    DatabasePathSet,
    PathIsolationError,
    resolve_and_validate_paths,
)
from app.core.storage.schema import init_all_schema
from app.core.storage.sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)

# P1-6修复: 模块级互斥, 保证每个 app 实例的启动维护至多一个在运行
_STARTUP_MAINTENANCE_LOCK = threading.Lock()
# 契约 §6：ready=False 时启动日志每类缺口展示的股票代码数。
_MISSING_CODE_PREVIEW = 5
# `/api/ready` 的 readiness 缓存陈旧阈值：**只披露不翻状态**。
# 应用空闲时 readiness 缓存本来几小时不刷新，按陈旧度翻 503 会制造假红；
# 真正决定 200/503 的是「库现在能读吗」+「快照值是否被 mask」两道闸。
READINESS_STALE_AFTER_SECONDS = 30 * 60


def _admin_token(sqlite_path: Path) -> str:
    """Load or create the operator token for maintenance-grade write endpoints.

    普通浏览器写操作使用 /api/session 的 write_token；指标快照全市场重算
    属于运维级写操作，不能由未鉴权 GET 接口下发凭据（2026-09-08 红队）。
    令牌持久化在数据库同目录，本地个人工具可在启动日志/文件中查看。
    """
    env_token = os.environ.get("VD_ADMIN_TOKEN")
    if env_token:
        return env_token
    token_path = sqlite_path.parent / ".vd-admin-token"
    try:
        existing = token_path.read_text(encoding="ascii").strip()
        if len(existing) >= 16:
            return existing
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    try:
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(token + "\n", encoding="ascii")
    except OSError:
        logger.warning("无法持久化运维令牌到 %s，本次进程内临时生效", token_path)
    return token


def _server_host(server_config: dict) -> str:
    """The unauthenticated research service is always loopback-only."""
    if is_frozen_runtime():
        return "127.0.0.1"
    host = server_config.get("host", "127.0.0.1")
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise PathIsolationError("server.host must be a loopback address")
    return host


def _auto_update_command() -> tuple[list[str], Path]:
    project_root = Path(__file__).resolve().parent.parent.parent
    if is_frozen_runtime():
        return [sys.executable, "data", "auto-update", "run"], Path(sys.executable).resolve().parent
    return [sys.executable, "-m", "app.cli.main", "data", "auto-update", "run"], project_root


_auto_update_child_lock = threading.Lock()
_auto_update_child_active = False


def auto_update_child_is_active() -> bool:
    """True while this web process is waiting for its auto-update subprocess."""
    with _auto_update_child_lock:
        return _auto_update_child_active


def recover_interrupted_auto_update(
    duck: DuckDBStore,
    sqlite: SQLiteStore,
    *,
    reason: str,
    expected_owner_pid: int | None = None,
) -> bool:
    """Clear jobs/state left behind by a crashed update child.

    The update lock is the liveness authority: if it is still owned by a live
    process we must not touch anything. Once the lock owner is dead, the
    ``job_logs`` row and ``auto_update_state.current_stage`` are stale and used
    to block the trigger endpoint with ``already_running`` until the whole web
    service was restarted. Reconciliation here makes the next scheduler tick or
    ``start.bat`` trigger able to launch a fresh child without a restart.

    ``expected_owner_pid`` is the **proof** form: the caller just reaped that
    child (``Popen.wait()`` returned), so the lock it left behind is a zombie by
    construction and is reclaimed without trusting ``_pid_exists`` (which can
    report "alive" for a reaped child on Windows). 2026-11-20 reports/152:
    没有这条路径时，子进程一崩就留下僵尸锁，父进程放弃结算，下一条更新才把它
    写成 ``dead_update_lock_owner`` —— 连续多轮"更新没跑完"的直接机制。
    """
    from app.core.storage.update_lock import any_write_lock_active, reclaim_update_lock

    reclaimed = False
    if expected_owner_pid is not None:
        reclaimed = reclaim_update_lock(duck.db_path, owner_pid=expected_owner_pid)
        if reclaimed:
            logger.warning(
                "已回收刚退出的更新子进程 (%s) 留下的僵尸锁", expected_owner_pid,
            )
    if not reclaimed and any_write_lock_active(duck.db_path):
        return False
    from app.core.update import IncrementalUpdater

    try:
        IncrementalUpdater(
            duck=duck, sqlite=sqlite
        )._reconcile_crashed_incremental_jobs()
    except Exception as error:
        logger.warning("结算悬挂更新作业失败(非致命): %s", error)
    from app.core.auto_update import AutoUpdateController

    try:
        AutoUpdateController(
            duck=duck, sqlite=sqlite
        ).recover_interrupted_run(reason=reason)
    except Exception as error:
        logger.warning("恢复中断的自动更新状态失败(非致命): %s", error)
    return True


def run_auto_update_child(duck: DuckDBStore, sqlite: SQLiteStore) -> bool:
    """Launch the isolated auto-update child when no other update is running.

    Used by startup maintenance, the post-close scheduler and the trigger API.
    Returns False when another update already owns the lock or when this web
    process already has a child in flight. The in-process guard closes the gap
    between spawning the child and it acquiring the cross-process lock file.
    """
    global _auto_update_child_active

    from app.core.storage.update_lock import any_write_lock_active

    with _auto_update_child_lock:
        if _auto_update_child_active:
            logger.info("已有自动更新子进程在运行，本次触发让路")
            return False
        if any_write_lock_active(duck.db_path):
            logger.info("已有更新任务持锁，自动更新触发让路")
            return False
        _auto_update_child_active = True

    from app.core.log_setup import open_child_log
    from app.core.update import IncrementalUpdater

    try:
        IncrementalUpdater(duck=duck, sqlite=sqlite)._reconcile_crashed_incremental_jobs()
        cmd, project_root = _auto_update_command()
        log_path = Path(os.environ.get("VD_LOG_DIR", "data/logs")) / "auto-update-child.log"
        logger.info("启动自动更新子进程（PRD §7.3）...")
        try:
            # 打开前按大小轮转：该文件是子进程 stdout 的重定向目标，logging
            # handler 的计数看不到子进程的写入，只能用文件大小判断。
            with open_child_log(log_path) as child_log:
                # Popen（而不是 subprocess.run）+ wait：我们要拿到子进程 pid，
                # 这样它异常退出时能用"刚被我 wait 到的 pid"作证据回收僵尸锁，
                # 不再靠 _pid_exists 猜死活（reports/152）。
                process = subprocess.Popen(
                    cmd,
                    cwd=project_root,
                    env=os.environ.copy(),
                    stdout=child_log,
                    stderr=subprocess.STDOUT,
                )
                logger.info("自动更新子进程已启动: pid=%s", process.pid)
                returncode = process.wait()
            logger.info("自动更新子进程完成 exit=%s", returncode)
            if returncode != 0:
                # 原生崩溃/被强杀不会执行子进程内的 finally，SQLite 会留下
                # running 标记；父进程是唯一可靠的回收点。
                recover_interrupted_auto_update(
                    duck,
                    sqlite,
                    reason=f"update_child_exit_{returncode}",
                    expected_owner_pid=process.pid,
                )
            return True
        except Exception as error:
            logger.warning("自动更新子进程启动失败(非致命): %s", error)
            recover_interrupted_auto_update(
                duck,
                sqlite,
                reason=f"update_child_launch_failed: {error}",
            )
            return False
    finally:
        with _auto_update_child_lock:
            _auto_update_child_active = False


# ── 到期判据的价格门禁（2026-11-30，reports/197 §3）────────────────────
# 旧判据只看 `MAX(price_daily_raw.trade_date)`，于是 15:38 收盘后启动时：
# raw 已到（只缺 3 只）而 **qfq 未到 5,434 只** → 全市场 qfq 滞后 → 待重算名单
# 被 2,000 上限截断、丢弃 3,431 只（这些股票的指标停在旧复权价上，且不会自愈）。
# 现在要求 raw 与 qfq 在目标交易日的**覆盖率都达标**才算"今天已经更新完"。
_AUTO_UPDATE_PRICE_COVERAGE_MIN = 0.95
# 兜底放行时刻（本地时间）：≥21:30 即使 qfq 覆盖率不达标也不再拦截，
# 回到"raw 到没到目标日"的旧判据。理由：源侧若整天不发布 qfq，覆盖率永远
# 不达标，门禁会把自动更新**永久卡死**；"晚点算"远好于"一个都不跑"。
_AUTO_UPDATE_COVERAGE_BYPASS_HHMM = "21:30"


def _auto_update_price_coverage(target_date: str, duck: DuckDBStore) -> tuple[int, int, int] | None:
    """目标交易日 (raw 覆盖股票数, qfq 覆盖股票数, 上市股票数)。

    三张表都在 DuckDB 侧，合成一条 SELECT 只来回一次；`trade_date` 参数按
    「字符串 → DATE」显式 CAST（与 `app/core/financial_guards.py` 同形）。
    **不吞异常**：调用方负责把这些计数查询的任何失败回落成旧判据 —— 门禁
    自身出错绝不能卡住更新。
    """
    rows = duck.read_query(
        """SELECT
               (SELECT COUNT(DISTINCT stock_code) FROM price_daily_raw
                 WHERE trade_date = CAST(? AS DATE)) AS raw_codes,
               (SELECT COUNT(DISTINCT stock_code) FROM price_daily_qfq
                 WHERE trade_date = CAST(? AS DATE)) AS qfq_codes,
               (SELECT COUNT(*) FROM stock_meta WHERE is_listed IS TRUE) AS listed_codes""",
        [target_date, target_date],
    )
    if not rows:
        return None
    row = rows[0]
    return (
        int(row.get("raw_codes") or 0),
        int(row.get("qfq_codes") or 0),
        int(row.get("listed_codes") or 0),
    )


def auto_update_is_due(duck: DuckDBStore, sqlite: SQLiteStore) -> bool:
    """Return True when the scheduler should launch another update cycle.

    触发条件（顺序即语义，不可互换）：
    1. `retry_list` 中存在已到下次重试时间的失败任务 → **直接 True**，
       不受下面的价格门禁影响（有到期重试就必须启动下一轮）；
    2. 目标交易日的价格没有落地完（每日收盘后）。

    收盘前（<15:30 本地）价格期望目标是上一交易日；收盘后自动切到今日，
    服务无需重启即可在首个调度周期抓取当天数据。

    价格判据的最终形态（2026-11-30，reports/197 §3）——**raw + qfq 双表覆盖率**：
    * 取 `price_daily_raw` 与 `price_daily_qfq` 在 `target_date` 上各自覆盖的
      股票数，与 `stock_meta` 里 `is_listed IS TRUE` 的总数对比；
    * 两张表覆盖率**都 ≥ 95%** → return False（今天已经更新完了）；
    * 任一表覆盖率 < 95% → return True（该跑）。qfq 未发布时 raw 即便 100%
      也不算更新完 —— 这正是 2026-11-30 丢掉 3,431 只指标重算的那条路径；
    * 覆盖率分母为 0（空库/测试库）→ 保持旧行为，用
      `MAX(price_daily_raw.trade_date)` 与 `target_date` 比较；
    * **兜底**：本地时间 ≥ 21:30 时，即使 qfq 覆盖率不达标也放行 —— 否则源侧
      整天不发布 qfq 就永远不更新（此时不再因 qfq 覆盖率不足而 return True，
      而是回落到按日期判断）；
    * 覆盖率的每个查询都有 try/except：任何异常都回落到
      `MAX(price_daily_raw)` 判据，绝不因为门禁自身出错而卡住更新。
    """
    try:
        from app.core.storage.update_lock import any_write_lock_active

        if any_write_lock_active(duck.db_path):
            return False
        state_rows = sqlite.query(
            "SELECT state, paused FROM auto_update_state WHERE id = 1"
        )
        if not state_rows or state_rows[0].get("state") != "enabled" or state_rows[0].get("paused"):
            return False
        try:
            retry_rows = sqlite.query(
                """SELECT COUNT(*) AS due
                   FROM retry_list
                   WHERE retry_count < max_retries
                     AND (next_retry_at IS NULL OR next_retry_at <= CURRENT_TIMESTAMP)"""
            )
            if retry_rows and int(retry_rows[0].get("due") or 0) > 0:
                return True
        except Exception:
            # 旧库/极早期启动可能还没有 retry_list；价格判定仍可独立工作。
            pass
        now = cn_now()
        cutoff = now.date() - timedelta(days=1) if now.strftime("%H:%M") < "15:30" else now.date()
        rows = sqlite.query(
            "SELECT MAX(trade_date) AS target_date FROM trading_dates WHERE trade_date <= ?",
            [cutoff.isoformat()],
        )
        target_date = rows[0].get("target_date") if rows else None
        if not target_date:
            return False
        target_day = str(target_date)[:10]
        # 兜底放行（docstring 第 4 条）：≥21:30 直接跳过覆盖率门禁，
        # 让下面的旧判据决定；否则源侧整天不发 qfq 时会永久不更新。
        if now.strftime("%H:%M") < _AUTO_UPDATE_COVERAGE_BYPASS_HHMM:
            try:
                coverage = _auto_update_price_coverage(target_day, duck)
            except Exception as error:
                # 门禁自身出错不得卡住更新：回落旧判据（docstring 第 4 条）。
                logger.warning(
                    "自动更新 raw/qfq 覆盖率探测失败，回落 MAX(price_daily_raw) 判据: %s", error
                )
                coverage = None
            if coverage is not None:
                raw_codes, qfq_codes, listed_codes = coverage
                # 分母为 0（空库/测试库）→ 走下面的旧判据。
                if listed_codes > 0:
                    raw_ratio = raw_codes / listed_codes
                    qfq_ratio = qfq_codes / listed_codes
                    both_covered = (
                        raw_ratio >= _AUTO_UPDATE_PRICE_COVERAGE_MIN
                        and qfq_ratio >= _AUTO_UPDATE_PRICE_COVERAGE_MIN
                    )
                    if both_covered:
                        return False  # raw/qfq 都到位 → 今天已经更新完了
                    logger.info(
                        "自动更新到期：%s 覆盖率 raw=%.1f%% qfq=%.1f%%（上市 %d 只，门槛 %.0f%%，该跑）",
                        target_day,
                        raw_ratio * 100,
                        qfq_ratio * 100,
                        listed_codes,
                        _AUTO_UPDATE_PRICE_COVERAGE_MIN * 100,
                    )
                    return True
        # 旧判据 / 分母为 0 / 覆盖率查询失败 / ≥21:30 兜底：只看 raw 的 MAX(trade_date)。
        price_rows = duck.read_query(
            "SELECT MAX(trade_date) AS latest FROM price_daily_raw"
        )
        latest = str(price_rows[0].get("latest") or "")[:10]
        return latest < target_day
    except Exception as error:
        logger.warning("自动更新到期检查失败: %s", error)
        return False


_AUTO_UPDATE_SCHEDULER_INTERVAL_SECONDS = 300
_auto_update_spawn_lock = threading.Lock()
_auto_update_scheduler_started = False


def _auto_update_scheduler_loop(duck: DuckDBStore, sqlite: SQLiteStore) -> None:
    while True:
        time.sleep(_AUTO_UPDATE_SCHEDULER_INTERVAL_SECONDS)
        try:
            if not auto_update_is_due(duck, sqlite):
                continue
            with _auto_update_spawn_lock:
                if auto_update_is_due(duck, sqlite):
                    run_auto_update_child(duck, sqlite)
        except Exception as error:
            logger.warning("自动更新调度器执行失败(非致命): %s", error)


def _start_auto_update_scheduler(duck: DuckDBStore, sqlite: SQLiteStore) -> None:
    """Start a low-frequency post-close scheduler so the long-running web service
    catches the current trading day without a manual restart.
    """
    global _auto_update_scheduler_started
    if _auto_update_scheduler_started:
        return
    _auto_update_scheduler_started = True
    threading.Thread(
        target=_auto_update_scheduler_loop,
        args=(duck, sqlite),
        name="vd-auto-update-scheduler",
        daemon=True,
    ).start()
    logger.info("自动更新收盘后调度器已启动（每 %s 秒检查一次）", _AUTO_UPDATE_SCHEDULER_INTERVAL_SECONDS)


def _with_quality_warning_codes(
    current: dict, duck: DuckDBStore, sqlite: SQLiteStore,
) -> dict:
    """Attach the quality warning vocabulary to a readiness payload.

    2026-11-12 P1（契约 §6）：启动日志此前只打 ``ready=%s``，把 payload 里
    已经算好的 ``missing_counts`` / ``warning_codes`` 全丢掉，运维无法从日志
    判断"到底是哪些股票、哪类缺口"卡住门禁。

    ``read_warning_codes`` 走缓存/持久化结果并在后台单飞重建，不会把启动
    核对变成第二次 20-80s 全库扫描。
    """
    if current.get("warning_codes") is not None:
        return current
    try:
        from app.core.data_quality import read_warning_codes

        current["warning_codes"] = [str(code) for code in read_warning_codes(duck, sqlite)]
    except Exception as error:
        logger.warning("启动核对 warning_codes 读取失败(非致命): %s", error)
        current["warning_codes"] = []
    return current


def _safe_count(value: Any) -> int:
    """Coerce a readiness counter without raising (cached JSON may be anything)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def format_readiness_log(current: dict) -> tuple[int, str]:
    """Render one truthful startup readiness log line (contract §6).

    ready=True → INFO。ready=False → WARNING，并逐类附上前 5 个股票代码，
    让运维不必手跑全库扫描就知道是哪几只卡住了门禁。
    """
    ready = bool(current.get("ready"))
    raw_counts = current.get("missing_counts") or {}
    missing_counts = {str(key): _safe_count(value) for key, value in raw_counts.items()}
    warning_codes = [str(code) for code in (current.get("warning_codes") or [])]
    message = (
        "后台数据就绪核对完成: "
        f"ready={ready}, checking={bool(current.get('checking'))}, "
        f"stock_count={current.get('stock_count')}, "
        f"warning_codes={warning_codes}, missing_counts={missing_counts}"
    )
    if ready:
        return logging.INFO, message
    previews: list[str] = []
    for key, codes in sorted((current.get("missing") or {}).items()):
        if not codes:
            continue
        if isinstance(codes, str):
            codes = [codes]
        code_list = [str(code) for code in codes]
        previews.append(
            f"{key}[{missing_counts.get(str(key), len(code_list))}]="
            f"{code_list[:_MISSING_CODE_PREVIEW]}"
        )
    if previews:
        message += " | 缺口明细(每类前 5): " + "; ".join(previews)
    return logging.WARNING, message


def _prewarm_screening_readiness(
    duck: DuckDBStore, sqlite: SQLiteStore, *, reason: str,
) -> dict | None:
    """启动预热筛选体检（2026-11-21，用户点名的第 2 件事）。

    放在启动维护线程里、**自动更新之前**跑：等服务起完、用户第一次点
    「运行筛选」时，门禁要的那份 `screening_readiness()` 决策已经在
    `data_refresh_state["screening_readiness_cache"]` 里，直接命中
    （副本实测：改前 40.5s → 改后 0.4s）。

    纪律（缺一条就叫假绿/拖垮启动）：
      * 绝不抛异常：预热失败只 log，HTTP 早已可用；第一次筛选照旧冷算。
      * 写锁窗口不抢：`warm_screening_readiness_cache()` 内部先查
        `any_write_lock_active`，活跃就 skipped 返回 None。
      * 返回值里的 `readiness` 直接当启动核对结果用，避免同一份全库体检
        再算一遍 `minimum_data_readiness()`（旧代码就是算了两遍）。
    """
    from app.core.data_quality import warm_screening_readiness_cache

    started = time.perf_counter()
    logger.info("筛选就绪体检预热开始: reason=%s", reason)
    try:
        decision = warm_screening_readiness_cache(duck, sqlite, reason=reason)
    except Exception as error:  # noqa: BLE001 - 预热失败绝不能让启动失败
        logger.warning(
            "筛选就绪体检预热异常(非致命，第一次筛选将走冷算): reason=%s 耗时=%.2fs 错误=%s",
            reason, time.perf_counter() - started, error,
        )
        return None
    elapsed = time.perf_counter() - started
    if not isinstance(decision, dict):
        logger.warning(
            "筛选就绪体检未完成(非致命，第一次筛选将走冷算): reason=%s 耗时=%.2fs",
            reason, elapsed,
        )
        return None
    logger.info(
        "筛选就绪体检已就绪: reason=%s 耗时=%.2fs ready=%s blocking=%s disclosed=%s",
        reason, elapsed, decision.get("ready"), decision.get("warning_codes") or [],
        decision.get("disclosed_warnings") or [],
    )
    return decision


def _readiness_from_screening_decision(decision: dict | None) -> dict | None:
    """把筛选决策里的 `readiness` 取出来当启动核对结果（同一次计算，不重算）。"""
    readiness = (decision or {}).get("readiness")
    if isinstance(readiness, dict) and "ready" in readiness:
        return dict(readiness)
    return None


def _run_startup_maintenance(
    duck: DuckDBStore,
    sqlite: SQLiteStore,
    startup_readiness: dict,
    readiness_cb=None,
) -> dict:
    """Run network-backed first-start work after the local web server binds."""
    from app.core.data_quality import minimum_data_readiness, store_cached_data_readiness

    def readiness_with_low_memory():
        # 启动核对与后台 summary 同类：全库质量扫描。
        # 连接配置已在 database.* 统一为 8GB/2线程/preserve=false；
        # 此处不能再使用 memory_limit() 创建差异配置，否则会与并发进来的
        # 普通查询触发 DuckDB different-configuration 连接错误。
        return minimum_data_readiness(duck, sqlite)

    current = startup_readiness
    initialization_error: str | None = None
    initialization_report: dict | None = None
    try:
        try:
            stock_rows = duck.read_query(
                "SELECT COUNT(*) AS count FROM stock_meta WHERE is_listed IS TRUE"
            )
            stock_count = int(stock_rows[0]["count"]) if stock_rows else 0
        except Exception:
            stock_count = 0
        if stock_count == 0:
            from app.core.init import DataInitializer

            logger.info("检测到空数据库，后台开始最小可用初始化...")
            initialization_report = DataInitializer(duck=duck, sqlite=sqlite).run_full_init()
            current = readiness_with_low_memory()
            current["initialization"] = initialization_report
    except Exception as error:
        initialization_error = str(error)
        current = {
            "ready": False,
            "stock_count": 0,
            "missing": {"initialization": [str(error)]},
            "missing_counts": {"initialization": 1},
        }
        logger.warning("后台最小初始化失败: %s", error)

    # 2026-11-21（用户点名的第 2 件事）：**先预热筛选体检，再干别的**。
    # 旧顺序把这件事排在「启动自动更新子进程」之后（可能几小时后），等于对
    # "重启后第一次筛选"毫无帮助；而且在同一份全库体检上叠了两次计算
    # （minimum_data_readiness 一次 + screening_readiness 一次）。
    # 现在：这次预热算出来的 readiness 就是启动核对结论（合并，只算一遍），
    # 第一次筛选直接命中缓存。预热不成就退回原来的同步核对（冷算路径不变）。
    prewarm_decision = _prewarm_screening_readiness(duck, sqlite, reason="startup")
    prewarmed_readiness = _readiness_from_screening_decision(prewarm_decision)

    try:
        current = store_cached_data_readiness(
            sqlite,
            prewarmed_readiness
            if prewarmed_readiness is not None
            else readiness_with_low_memory(),
        )
        if prewarmed_readiness is not None:
            # 如实标注这份 readiness 与被筛选门禁复用的是**同一次**体检。
            current["screening_readiness_prewarmed"] = True
        if initialization_report is not None:
            current["initialization"] = initialization_report
        if initialization_error:
            current.setdefault("missing", {})["initialization"] = [initialization_error]
            current.setdefault("missing_counts", {})["initialization"] = 1
            current["ready"] = False
        current = _with_quality_warning_codes(current, duck, sqlite)
        if readiness_cb is not None:
            readiness_cb(current)
        log_level, log_message = format_readiness_log(current)
        logger.log(log_level, log_message)
    except Exception as error:
        current = {
            **current,
            "checking": False,
            "readiness_error": str(error),
        }
        logger.warning("后台数据就绪核对失败: %s", error)
    try:
        logger.info("自动更新前预热指数/ETF 只读缓存，避免更新期间详情页 500")
        from app.web.api.etf_strategy import warm_etf_read_cache
        from app.web.api.index_dashboard import warm_index_read_cache

        warm_index_read_cache(duck)
        warm_etf_read_cache(duck, sqlite)
    except Exception as error:
        logger.warning("只读缓存预热失败(非致命): %s", error)

    # 先启动常驻调度器，再执行可能阻塞数小时的首次更新子进程。
    # 旧顺序把 scheduler 放在 subprocess.run 之后：子进程一旦原生崩溃/挂死，
    # 这个启动线程永远走不到启动调度器那一步，只能靠人工重启整个服务。
    _start_auto_update_scheduler(duck, sqlite)
    try:
        from app.core.auto_update import AutoUpdateController

        controller = AutoUpdateController(duck=duck, sqlite=sqlite)
        if controller.status().get("enabled") and not controller.status().get("paused"):
            # 进程被直接关闭时 job_logs 会残留 running 行；启动先结算它们，
            # 避免“重开一次就多一个 running 任务”的观感与错误统计。
            # 必须 only_if_owner_dead：服务重启时子进程可能还活着（本机实测
            # 2026-11-20 20:05），无条件结算会把**正在跑**的作业写成 failed。
            from app.core.update import IncrementalUpdater
            IncrementalUpdater(
                duck=duck, sqlite=sqlite
            )._reconcile_crashed_incremental_jobs(only_if_owner_dead=True)
            run_auto_update_child(duck, sqlite)
        else:
            logger.info("自动更新已关闭或暂停，跳过")
    except Exception as error:
        logger.warning("后台自动更新失败(非致命): %s", error)

    # 2026-11-21：更新跑完之后数据变了（content_epoch +1 → 指纹变），这里必须
    # **重算同一份**筛选体检：既当"更新后数据就绪复核"，也把新指纹的决策存好，
    # 让更新后的第一次筛选照旧命中缓存。仍然是合并（一次计算两用）。
    post_update_decision = _prewarm_screening_readiness(
        duck, sqlite, reason="post_update",
    )
    post_update_readiness = _readiness_from_screening_decision(post_update_decision)
    try:
        current = store_cached_data_readiness(
            sqlite,
            post_update_readiness
            if post_update_readiness is not None
            else readiness_with_low_memory(),
        )
        if initialization_report is not None:
            current["initialization"] = initialization_report
        current = _with_quality_warning_codes(current, duck, sqlite)
        if post_update_readiness is not None:
            current["screening_readiness_prewarmed"] = True
        if readiness_cb is not None:
            readiness_cb(current)
    except Exception as error:
        logger.warning("自动更新后数据就绪复核失败(非致命): %s", error)

    # C8/C16修复(报告41): 启动时对有界操作表做 GC（过期 plan / 旧 job_logs /
    # 已解析 missing_list），幂等、保守、不涉及审计记录。
    try:
        from app.core.housekeeping import gc_operational_tables

        gc_operational_tables(sqlite)
    except Exception as error:
        logger.warning("运维清理失败(非致命): %s", error)

    # 2026-12-01 reports/199 §1：`release_memory()` 是日志中断时刻唯一的时间嫌疑点
    # （隔离复现正常、真实环境复现不出）；且它在本项目永远只能 `checkpoint_skipped`
    # （Web 进程持有只读连接时拿不到写锁），实际只剩一次 `gc.collect()`，收益接近零。
    # 为**隔离变量**先摘掉调用点，方法本身保留（`DuckDBStore.release_memory`）供
    # 手动/CLI 使用。下次更新若日志仍中断，嫌疑即排除，可再装回。
    import gc

    gc.collect()
    return current


def _backfill_screening_snapshot(duck: DuckDBStore) -> None:
    """启动时补一次「筛选快照」（2026-11-20，reports/151）。

    写锁窗口里 `/api/screening/run` 回放 miss 时靠这份独立快照库照常真跑
    任何条件；它缺失/过旧就等于用户换个条件只能 409。快照已新鲜时这一步是
    一次读 meta 的常数开销（`ensure_screening_snapshot` 自己判过期）。
    失败必须**非致命**：慢/坏只能记日志，绝不能挡住服务起来。
    """
    try:
        from app.core.storage import screening_snapshot

        screening_snapshot.ensure_screening_snapshot(duck, reason="startup_backfill")
    except Exception as error:  # noqa: BLE001 - 补建失败不影响服务可用性
        logger.warning("启动补建筛选快照失败(非致命): %s", error)


def _start_startup_maintenance(
    app: FastAPI, duck: DuckDBStore, sqlite: SQLiteStore, startup_readiness: dict,
) -> None:
    """Publish an immediately responsive server before slow remote work begins."""
    def worker() -> None:
        # 先补筛选快照（写锁窗口里的第二数据源），再做慢启动维护。
        _backfill_screening_snapshot(duck)
        try:
            current = _run_startup_maintenance(
                duck,
                sqlite,
                startup_readiness,
                readiness_cb=lambda readiness: setattr(
                    app.state, "startup_readiness", readiness,
                ),
            )
        except Exception as error:
            logger.warning("启动维护线程失败: %s", error)
            app.state.startup_maintenance = {"status": "failed", "error": str(error)}
            return
        app.state.startup_readiness = current
        init_errors = current.get("missing", {}).get("initialization", [])
        if init_errors:
            app.state.startup_maintenance = {
                "status": "failed", "error": "; ".join(str(item) for item in init_errors),
            }
        else:
            app.state.startup_maintenance = {"status": "done", "error": None}

    with _STARTUP_MAINTENANCE_LOCK:
        state = getattr(app.state, "startup_maintenance", None) or {}
        if state.get("status") == "running":
            logger.info("启动维护已在运行，跳过重复启动")
            return
        app.state.startup_maintenance = {"status": "running", "error": None}
        threading.Thread(target=worker, name="vd-startup-maintenance", daemon=True).start()


def create_app(
    *,
    paths: DatabasePathSet | None = None,
    config: Config | None = None,
    duck: DuckDBStore | None = None,
    sqlite: SQLiteStore | None = None,
    startup_readiness: dict | None = None,
    start_maintenance_on_lifespan: bool = False,
) -> FastAPI:
    """创建 FastAPI 应用实例"""
    if paths is None:
        if config is not None or duck is not None or sqlite is not None:
            raise PathIsolationError("Injected web dependencies require explicit paths")
        paths = resolve_and_validate_paths()
    validated = paths.validate()
    cfg = config or Config.load_with_paths(paths)
    duck_store = duck or DuckDBStore(paths=paths)
    sqlite_store = sqlite or SQLiteStore(paths=paths)

    if cfg.get_path("database", "duckdb_path") != validated.duckdb_path:
        raise PathIsolationError("Web config DuckDB path does not match injected paths")
    if cfg.get_path("database", "sqlite_path") != validated.sqlite_path:
        raise PathIsolationError("Web config SQLite path does not match injected paths")
    if duck_store.db_path != validated.duckdb_path:
        raise PathIsolationError("Web DuckDB store does not match injected paths")
    if sqlite_store.db_path != validated.sqlite_path:
        raise PathIsolationError("Web SQLite store does not match injected paths")

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        if start_maintenance_on_lifespan:
            current = app_instance.state.startup_readiness
            _start_startup_maintenance(
                app_instance,
                app_instance.state.duck,
                app_instance.state.sqlite,
                current,
            )
        yield

    app = FastAPI(
        title="Value Dashboard",
        description="A股价值投资研究与筛选工具",
        version="0.1.0",
        lifespan=lifespan,
    )
    # Loopback binding is not an origin boundary: reject hostile Host headers
    # and require this per-launch token for every browser-originated mutation.
    allowed_hosts = ["127.0.0.1", "localhost", "[::1]"]
    if validated.env.value in {"test", "staging"}:
        allowed_hosts.append("testserver")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.state.paths = paths
    app.state.config = cfg
    app.state.duck = duck_store
    app.state.sqlite = sqlite_store
    app.state.startup_readiness = startup_readiness
    app.state.startup_maintenance = {"status": "idle", "error": None}
    app.state.write_token = secrets.token_urlsafe(32)
    app.state.admin_token = _admin_token(validated.sqlite_path)

    @app.exception_handler(DuckDBReadLockedError)
    async def duckdb_read_locked_handler(
        _request: Request, _error: DuckDBReadLockedError
    ) -> JSONResponse:
        """外部写进程持锁时统一降级为明确的 503，而不是裸 500。

        2026-09-17 线上：自动更新子进程运行期间未单独捕获该异常的只读接口
        （个股详情/搜索等）直接 500，用户体感为"整个服务坏了"。
        """
        return JSONResponse(
            status_code=503,
            content={
                "detail": "数据正在自动更新中，请稍后刷新",
                "reason_code": "duckdb_read_locked",
            },
        )

    @app.middleware("http")
    async def require_local_write_token(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/"):
            # 运维级触发端点只认 x-vd-admin-token；普通浏览器写操作继续用
            # /api/session 下发的 x-vd-write-token。两条路径互不混用。
            if request.url.path == "/api/data-status/auto-update/trigger":
                if request.headers.get("x-vd-admin-token") != request.app.state.admin_token:
                    return JSONResponse(status_code=403, content={"detail": "admin token required"})
                return await call_next(request)
            origin = request.headers.get("origin")
            if origin:
                parsed_origin = urlsplit(origin)
                if parsed_origin.scheme != "http" or parsed_origin.netloc != request.headers.get("host", ""):
                    return JSONResponse(status_code=403, content={"detail": "cross-origin API write rejected"})
            if request.headers.get("x-vd-write-token") != request.app.state.write_token:
                return JSONResponse(status_code=403, content={"detail": "local write token required"})
        return await call_next(request)

    @app.get("/api/session")
    async def session_token(request: Request) -> dict[str, str | bool]:
        # C3(报告41): 暴露运行形态（打包版/开发版），前端据此显示正确 CLI 前缀
        return {
            "write_token": request.app.state.write_token,
            "packaged": is_frozen_runtime(),
        }

    # ─── 注册 API 路由 ──────────────────────────────────────────────
    from app.web.api.blacklist import router as blacklist_router
    from app.web.api.data_status import router as data_status_router
    from app.web.api.dsl import router as dsl_router
    from app.web.api.etf_strategy import router as etf_strategy_router
    from app.web.api.index_dashboard import router as index_dashboard_router
    from app.web.api.research import router as research_router
    from app.web.api.screening import router as screening_router
    from app.web.api.stock_detail import router as stock_detail_router
    from app.web.api.watchlist import router as watchlist_router
    app.include_router(data_status_router)
    app.include_router(screening_router)
    app.include_router(stock_detail_router)
    app.include_router(watchlist_router)
    app.include_router(blacklist_router)
    app.include_router(dsl_router)
    app.include_router(index_dashboard_router)
    app.include_router(etf_strategy_router)
    # 研究域只读 API（reports/119 §5 D 类）：时点可见性 + 公告时间线
    app.include_router(research_router)

    # ─── 数据可筛性探针 ────────────────────────────────────────────
    @app.get("/api/ready")
    async def readiness_probe(request: Request) -> JSONResponse:
        """Report whether the database can actually be served AND trusted (§6).

        2026-11-12 初版：只有 readiness 缓存结论，于是复刻了同一个人为缺陷。
        2026-11-13 P0（生产实测）：应用持 DuckDB 写锁时同一秒
        ``/api/ready`` 返回 200（13 小时前的全绿缓存），而
        ``/api/health`` / ``/api/stock/…/indicators`` 全部 503。
        现在改成三道闸，任一不过即 503：

        1. **可用性**：真读一次 ``SELECT 1``（不是新鲜度，是"现在能读吗"）；
        2. **实时遮蔽态**：用实时 ``warning_codes`` 跑 ``indicator_trust``，
           ``untrusted_all`` 为真 → 库能读但所有快照数值都被 mask
           （11-03~11-11 事故形态），必须 503；
        3. **陈旧度只披露不翻状态**：``checked_at_age_seconds`` / ``stale``
           仅作观测——空闲时 readiness 缓存本来几小时不刷新，按陈旧度翻
           503 会制造假红。

        ``/api/health`` 的探活语义保持不变（只验证连接与版本）。
        """
        duck = request.app.state.duck
        sqlite = request.app.state.sqlite
        from app.core.data_quality import (
            indicator_trust,
            read_cached_data_readiness,
            read_warning_codes,
        )

        # 闸 1（可用性）：更新进程持写锁 / 文件被独占时这里就抛。
        db_available = True
        db_error: str | None = None
        try:
            duck.read_query("SELECT 1 AS ready")
        except Exception as error:
            db_available = False
            db_error = str(error)
            logger.warning("/api/ready 数据库可用性探测失败: %s", error)

        readiness: dict = {}
        try:
            readiness = read_cached_data_readiness(sqlite) or {}
        except Exception as error:
            logger.warning("/api/ready 读取 readiness 缓存失败: %s", error)
        if not readiness:
            cached_state = getattr(request.app.state, "startup_readiness", None)
            readiness = dict(cached_state) if isinstance(cached_state, dict) else {}
        # 现算失败时保留核对快照里的 warning_codes 作为回退值。
        warning_codes = readiness.get("warning_codes")
        try:
            warning_codes = [str(code) for code in read_warning_codes(duck, sqlite)]
        except Exception as error:
            logger.warning("/api/ready 读取 warning_codes 失败，回退到核对快照: %s", error)
        warning_codes = [str(code) for code in (warning_codes or [])]
        # 闸 2（实时遮蔽态）：与只读接口共用同一 trust 判定，杜绝"探针全绿、
        # 页面全 null"。
        trust = indicator_trust(warning_codes)

        checked_at_age_seconds: int | None = None
        stale: bool | None = None
        checked_at = readiness.get("checked_at")
        if checked_at:
            try:
                checked = datetime.fromisoformat(str(checked_at))
                if checked.tzinfo is None:
                    checked = checked.astimezone()
                age = (datetime.now(checked.tzinfo) - checked).total_seconds()
                checked_at_age_seconds = int(max(age, 0))
                stale = checked_at_age_seconds > READINESS_STALE_AFTER_SECONDS
            except (TypeError, ValueError) as error:
                logger.warning("/api/ready 解析 checked_at 失败: %s", error)

        reason: str | None = None
        if not db_available:
            reason = "database_unavailable"
        elif trust["untrusted_all"]:
            reason = "snapshot_values_masked"
        elif not readiness:
            reason = "readiness_unavailable"
        elif not readiness.get("ready"):
            reason = str(readiness.get("reason") or "minimum_data_not_ready")
        ready = reason is None

        payload = {
            "ready": ready,
            "reason": reason,
            "checked_at": checked_at,
            "checked_at_age_seconds": checked_at_age_seconds,
            "stale": stale,
            "warning_codes": warning_codes,
            "missing_counts": readiness.get("missing_counts") or {},
            "stock_count": readiness.get("stock_count"),
            "db_available": db_available,
            "untrusted_all": bool(trust["untrusted_all"]),
        }
        if db_error is not None:
            payload["error"] = db_error
        return JSONResponse(status_code=200 if ready else 503, content=payload)

    # ─── 健康检查 ──────────────────────────────────────────────────
    @app.get("/api/health")
    async def health_check(request: Request) -> dict:
        """Report ready only after both profile databases accept a read probe."""
        try:
            request.app.state.duck.read_query("SELECT 1 AS ready")
            request.app.state.sqlite.query("SELECT 1 AS ready")
        except Exception as error:
            raise HTTPException(
                status_code=503,
                detail={"status": "unavailable", "error": str(error)},
            ) from error
        # 前端构建指纹（与页面右下角 VD build 标记一致），便于远程比对版本。
        frontend_build = None
        try:
            index_path = static_dir / "index.html"
            if index_path.exists():
                frontend_build = hashlib.sha256(
                    index_path.read_text(encoding="utf-8").encode("utf-8")
                ).hexdigest()[:8]
        except OSError:
            frontend_build = None
        return {
            "status": "ok",
            "version": "0.1.0",
            "config_loaded": True,
            "frontend_build": frontend_build,
        }

    # ─── 数据库状态 ──────────────────────────────────────────────
    @app.get("/api/db/status")
    async def db_status(request: Request) -> dict:
        duck = request.app.state.duck
        sqlite = request.app.state.sqlite

        duck_ok = False
        sqlite_ok = False
        duck_tables: list[str] = []
        sqlite_tables: list[str] = []

        try:
            tables = duck.read_query(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
            )
            duck_tables = [t["table_name"] for t in tables]
            duck_ok = True
        except Exception as e:
            logger.warning(f"DuckDB 状态检查失败: {e}")

        try:
            tables = sqlite.query(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
            sqlite_tables = [t["name"] for t in tables]
            sqlite_ok = True
        except Exception as e:
            logger.warning(f"SQLite 状态检查失败: {e}")

        payload = {
            "duckdb": {
                "connected": duck_ok,
                "path": str(duck.db_path),
                "tables": duck_tables,
            },
            "sqlite": {
                "connected": sqlite_ok,
                "path": str(sqlite.db_path),
                "tables": sqlite_tables,
            },
        }
        if not duck_ok or not sqlite_ok:
            raise HTTPException(status_code=503, detail=payload)
        return payload

    @app.get("/api/readiness")
    def readiness(request: Request) -> dict:
        current = request.app.state.startup_readiness
        if not isinstance(current, dict):
            from app.core.data_quality import checking_data_readiness
            current = checking_data_readiness()
        if not current["ready"]:
            raise HTTPException(status_code=503, detail=current)
        return current

    @app.get("/api/maintenance/status")
    def maintenance_status(request: Request) -> dict:
        """P1-6修复: 暴露启动维护的生命周期状态 (idle/running/done/failed)"""
        return getattr(
            request.app.state, "startup_maintenance", {"status": "idle", "error": None}
        )

    @app.get("/api/maintenance/screening-readiness")
    def screening_readiness_status(request: Request) -> dict:
        """筛选体检预热的状态（2026-11-21，用户点名的第 2 件事）。

        回答"现在点运行筛选用不用等全库体检"：
          * ``prewarmed`` —— 本进程是否已把筛选决策算完/命中缓存；
          * ``prewarm.status`` —— idle/running/done/cache_hit/skipped/failed
            （skipped = 写窗口不抢锁；failed = 只能等下一条启动维护或冷算）；
          * ``prewarm.duration_seconds`` / ``fingerprint`` / ``error``；
          * ``cache`` —— 落盘那一行的元信息（present/updated_at/fingerprint），
            **不**重算指纹，故它只是"库里写了什么"，不是对当前数据的断言。
        """
        from app.core.data_quality import screening_readiness_prewarm_status

        return screening_readiness_prewarm_status(request.app.state.sqlite)

    # ─── 前端静态资源托管 ────────────────────────────────────────
    static_dir = (
        Path(sys._MEIPASS) / "app" / "web" / "static"
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")
        else cfg.project_root / "app" / "web" / "static"
    )
    if static_dir.exists():
        # P2修复: 检查assets目录存在
        _assets_dir = static_dir / "assets"
        if _assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(_assets_dir)), name="assets")

        @app.get("/favicon.svg", include_in_schema=False)
        async def serve_favicon() -> FileResponse:
            favicon_path = static_dir / "favicon.svg"
            if not favicon_path.exists():
                raise HTTPException(status_code=404, detail="favicon not found")
            return FileResponse(favicon_path, media_type="image/svg+xml")

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str) -> HTMLResponse:
            """Serve only client-side routes; missing files must remain 404s."""
            if Path(full_path).suffix:
                raise HTTPException(status_code=404, detail="static resource not found")
            # reports/76 P3-3: 未知 /api/* 必须返回 404 JSON，不得落入 SPA
            # 兜底返回 index.html（前端 fetch 未知接口时避免收到 HTML 200）。
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API endpoint not found")
            index_path = static_dir / "index.html"
            if index_path.exists():
                html = index_path.read_text(encoding="utf-8")
                # 2026-09-10 部署排查：构建标记 = 实际下发 index.html 的内容
                # 哈希（资源名随构建变化 → 每次构建标记必变），用户报出标记
                # 即可远程确认其浏览器是否拿到了最新构建，避免"旧快照 vs
                # 新代码"无法区分的问题反复发作。
                digest = hashlib.sha256(html.encode("utf-8")).hexdigest()[:8]
                marker = (
                    '<div id="vd-build-tag" style="position:fixed;right:8px;bottom:4px;'
                    'z-index:99999;font-size:11px;color:#98a69c;pointer-events:none;'
                    f'font-family:monospace">VD build {digest}</div>'
                )
                if 'id="vd-build-tag"' not in html and "</body>" in html:
                    html = html.replace("</body>", f"{marker}</body>")
                return HTMLResponse(
                    html,
                    headers={"Cache-Control": "no-store"},
                )
            raise HTTPException(status_code=503, detail="frontend static bundle is incomplete")
    else:
        @app.get("/")
        def root() -> HTMLResponse:
            raise HTTPException(status_code=503, detail="frontend static bundle is unavailable")

    return app


def run_server() -> None:
    """启动 Web 服务器（一键启动入口）"""
    paths = resolve_and_validate_paths()
    cfg = Config.load_with_paths(paths)
    # 配置日志
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # 已知噪音抑制（pandas SettingWithCopyWarning / httpx 请求行）+ 日志链路守护。
    # 都放在 basicConfig 之后：前者只调 logger 级别和 warnings 过滤器、不装 handler；
    # 后者要有 handler 装好才有"字节数有没有增长"可判。函数内 import 避免启动期循环导入。
    from app.core.log_setup import silence_known_noise, start_log_watchdog

    silence_known_noise()

    # reports/199 §1：stderr→start.log 这条路会静默死亡（写不进去 logging 也不报错），
    # 每 5 分钟一行心跳 + 字节数比对，判定失效就切 data/logs/app-fallback.log 继续记。
    # VD_LOG_DIR 与上面自动更新子进程日志（auto-update-child.log）用同一个环境变量。
    start_log_watchdog(Path(os.environ.get("VD_LOG_DIR", "data/logs")) / "start.log")

    from app.core.backup.manager import recover_pending_restore

    # A previous process may have been killed between DuckDB and SQLite restore
    # commits. Complete its durable rollback before any schema writer opens.
    recover_pending_restore(paths)

    duck = DuckDBStore(paths=paths)
    sqlite = SQLiteStore(paths=paths)
    logger.info("正在初始化数据库...")
    # reports/79 方案 C：schema 已是最新版本时跳过幂等 DDL（正式库实测省 ~5s）
    init_all_schema(duckdb_store=duck, sqlite_store=sqlite, skip_if_current=True)

    from app.core.data_quality import checking_data_readiness, read_cached_data_readiness

    startup_readiness = read_cached_data_readiness(sqlite) or checking_data_readiness()

    # 启动服务器
    server_cfg = cfg["server"]
    host = _server_host(server_cfg)
    port = server_cfg["port"]

    if server_cfg.get("open_browser", True):
        url = f"http://{host}:{port}"
        logger.info(f"将在浏览器打开 {url}")

        # reports/79 方案 C / U5：等 uvicorn 绑定成功后再打开浏览器，
        # 消除"页面先于服务就绪"的竞态（历史偶发需手动刷新一次）。
        def _open_browser_late() -> None:
            webbrowser.open(url)

        browser_timer = threading.Timer(2.0, _open_browser_late)
        browser_timer.daemon = True
        browser_timer.start()

    logger.info(f"Value Dashboard 启动中... http://{host}:{port}")
    skip_maintenance = (
        paths.env.value in {"test", "staging"}
        and os.environ.get("VD_SKIP_STARTUP_MAINTENANCE") == "1"
    )
    app = create_app(
        paths=paths, config=cfg, duck=duck, sqlite=sqlite,
        startup_readiness=startup_readiness,
        start_maintenance_on_lifespan=not skip_maintenance,
    )
    if skip_maintenance:
        logger.info("隔离 profile 已显式跳过启动维护")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    run_server()
