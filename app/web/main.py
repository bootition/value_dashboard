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
from datetime import UTC, datetime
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
from app.core.update_parts import calendar as trading_calendar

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


def _update_child_interpreter() -> tuple[str, dict[str, str]]:
    r"""更新子进程该用哪个解释器 + 需要补的环境变量（2026-12-04，reports/203 §6）。

    **不能在 venv 里直接用 `sys.executable` 起子进程**：uv 生成的
    `.venv\Scripts\python.exe` 只是个 47 KB 的 **trampoline 存根**，它会用
    `CREATE_NEW_CONSOLE` 再拉起真正的解释器 —— 于是子进程拿到一个**新控制台**，
    而本机默认终端是 Windows Terminal，屏幕上就多出一个可见的 Terminal 窗口
    （实测：服务 13:22:26 起一轮更新，同一秒出现
    `WindowsTerminal.exe` + `OpenConsole.exe`，标题就是 `.venv\Scripts\python.exe`）。

    `DETACHED_PROCESS` 也挡不住这一点：实测同一个 stub 加 DETACHED 启动，
    stub 本身没有控制台，但它 re-exec 出来的真正解释器**有** conhost。

    所以这里改用 `sys._base_executable`（真正的解释器）并显式补上 venv 的
    site-packages —— 实测该组合能正常 `import duckdb, pydantic, app`，且
    `DETACHED_PROCESS` 下 conhost 数为 **0**。
    """
    base = getattr(sys, "_base_executable", None)
    frozen = is_frozen_runtime()
    if frozen or not base or sys.prefix == sys.base_prefix:
        return sys.executable, {}
    if not Path(base).is_file():
        return sys.executable, {}
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    env: dict[str, str] = {"VIRTUAL_ENV": sys.prefix}
    if site_packages.is_dir():
        existing = os.environ.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{site_packages}{os.pathsep}{existing}" if existing else str(site_packages)
        )
    return base, env


def _auto_update_command(*, qfq_only: bool = False) -> tuple[list[str], Path, dict[str, str]]:
    """更新子进程命令行（``qfq_only=True`` 时追加 ``--qfq-only``）。

    2026-12-08：raw 已覆盖目标日、只差源侧 qfq 发布时，整轮会把 5,575 只的
    raw **再重抓一遍**（≈18 分钟白烧）。``--qfq-only`` 让同一份 CLI/子进程骨架
    只补 qfq：命令名 ``data auto-update run`` 与既有参数一个都不变，只多一个
    默认关闭的开关（解析/透传失败时 CLI 自己回落整轮）。
    """
    project_root = Path(__file__).resolve().parent.parent.parent
    if is_frozen_runtime():
        cmd = [sys.executable, "data", "auto-update", "run"]
        return_cwd: Path = Path(sys.executable).resolve().parent
        return_env: dict[str, str] = {}
    else:
        interpreter, return_env = _update_child_interpreter()
        cmd = [interpreter, "-m", "app.cli.main", "data", "auto-update", "run"]
        return_cwd = project_root
    if qfq_only:
        cmd.append("--qfq-only")
    return cmd, return_cwd, return_env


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


# ── 更新子进程 wait() 的硬上限与心跳（2026-12-02 audit H1）──────────────
# 事故：调度器用 `_auto_update_spawn_lock` 把整个无 timeout 的
# `process.wait()` 包住。子进程"活着但不动"时 wait() 永不返回 → 锁永不释放 →
# 调度器不再 tick、`_auto_update_child_active` 永远 True、全程零日志。
# 现在：wait 有硬上限（2.5h，比实测最长一轮 52 分钟留足余量），期间每 2 分钟
# 一行 INFO 心跳；超限强杀并走既有的"刚 reap 到的 pid"回收路径。
_AUTO_UPDATE_CHILD_MAX_SECONDS = 9000.0  # 2.5 小时
_AUTO_UPDATE_CHILD_HEARTBEAT_SECONDS = 120.0  # 2 分钟
_AUTO_UPDATE_CHILD_KILL_GRACE_SECONDS = 30.0
# 强杀后的可辨识 returncode：负值不可能是子进程真实退出码，日志/回收 reason 里
# 一眼能看出"这一轮是被父进程杀掉的"。
_AUTO_UPDATE_CHILD_KILLED_RETURNCODE = -9


def _kill_auto_update_child(process: Any, *, pid: int) -> int:
    """强杀子进程并回收，返回可辨识的 returncode。"""
    try:
        process.kill()
    except Exception as error:  # noqa: BLE001 - 已经要强杀了，杀不掉只能记一笔
        logger.warning("强杀自动更新子进程 pid=%s 失败(非致命): %s", pid, error)
    try:
        returncode = process.wait(timeout=_AUTO_UPDATE_CHILD_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning(
            "强杀后等待自动更新子进程 pid=%s 回收超过 %.0f 秒，放弃等待",
            pid,
            _AUTO_UPDATE_CHILD_KILL_GRACE_SECONDS,
        )
        return _AUTO_UPDATE_CHILD_KILLED_RETURNCODE
    if returncode is None:
        return _AUTO_UPDATE_CHILD_KILLED_RETURNCODE
    return int(returncode)


def _wait_auto_update_child(process: Any, *, pid: int) -> tuple[int, bool]:
    """等子进程退出：硬上限 + 心跳，返回 `(returncode, 是否被强杀)`。

    心跳跑在独立 daemon 线程里：就算 `process.wait()` 一整个心跳间隔都不返回
    （正常的长任务就是这样），"更新子进程运行中"也必须按时落日志——这正是
    2026-12-02 事故里缺失的那条时间线。
    """
    started = time.monotonic()
    stop_beat = threading.Event()

    def _heartbeat() -> None:
        while not stop_beat.wait(_AUTO_UPDATE_CHILD_HEARTBEAT_SECONDS):
            logger.info(
                "更新子进程运行中: pid=%s 已运行 %d 秒（上限 %d 秒）",
                pid,
                int(time.monotonic() - started),
                int(_AUTO_UPDATE_CHILD_MAX_SECONDS),
            )

    thread = threading.Thread(
        target=_heartbeat, name="vd-auto-update-child-heartbeat", daemon=True
    )
    thread.start()
    # 启动即落一行：既是心跳起点，也让"起完就没动静"与"压根没起"可区分。
    logger.info(
        "更新子进程运行中: pid=%s 已运行 0 秒（上限 %d 秒）",
        pid,
        int(_AUTO_UPDATE_CHILD_MAX_SECONDS),
    )
    try:
        while True:
            remaining = _AUTO_UPDATE_CHILD_MAX_SECONDS - (time.monotonic() - started)
            if remaining <= 0:
                logger.warning(
                    "自动更新子进程 pid=%s 已运行 %.0f 秒，超过上限 %.0f 秒被强杀",
                    pid,
                    time.monotonic() - started,
                    _AUTO_UPDATE_CHILD_MAX_SECONDS,
                )
                return _kill_auto_update_child(process, pid=pid), True
            try:
                returncode = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                # 真进程只会在 remaining 用尽时走到这里；假 Popen/异常实现可能
                # 立刻抛，睡一小会儿避免忙等。
                time.sleep(min(0.05, max(remaining, 0.0)))
                continue
            return (0 if returncode is None else int(returncode)), False
    finally:
        stop_beat.set()


def run_auto_update_child(
    duck: DuckDBStore, sqlite: SQLiteStore, *, qfq_only: bool = False,
) -> bool:
    """Launch the isolated auto-update child when no other update is running.

    Used by startup maintenance, the post-close scheduler and the trigger API.
    Returns False when another update already owns the lock or when this web
    process already has a child in flight. The in-process guard closes the gap
    between spawning the child and it acquiring the cross-process lock file.

    ``qfq_only=True``（2026-12-08）：子进程带 ``--qfq-only``，本轮只补 qfq
    （不重抓已 99.9% 达标的 raw、不跑股票全集/公告/ETF/指数估值等外围步骤）。
    默认 False = 旧行为一字不变。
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

    process: Any = None
    try:
        IncrementalUpdater(duck=duck, sqlite=sqlite)._reconcile_crashed_incremental_jobs()
        cmd, project_root, extra_env = _auto_update_command(qfq_only=qfq_only)
        log_path = Path(os.environ.get("VD_LOG_DIR", "data/logs")) / "auto-update-child.log"
        logger.info(
            "启动自动更新子进程（PRD §7.3, mode=%s）...",
            "qfq-only" if qfq_only else "full",
        )
        try:
            # 打开前按大小轮转：该文件是子进程 stdout 的重定向目标，logging
            # handler 的计数看不到子进程的写入，只能用文件大小判断。
            with open_child_log(log_path) as child_log:
                # Popen（而不是 subprocess.run）+ 有上限的 wait：我们要拿到子进程
                # pid，这样它异常退出时能用"刚被我 wait 到的 pid"作证据回收僵尸锁，
                # 不再靠 _pid_exists 猜死活（reports/152）。
                # 2026-12-02 audit H1：`_auto_update_spawn_lock` 只包 Popen
                # 起进程这一小段（"是否已有子进程"的判重由上面的
                # `_auto_update_child_lock` 负责，且两者都**绝不跨 wait()**）——
                # 旧实现由调度器持这把锁把整个 wait() 包住，子进程一挂死锁就
                # 永不释放，调度器再也不 tick。
                with _auto_update_spawn_lock:
                    process = subprocess.Popen(
                        cmd,
                        cwd=project_root,
                        env={**os.environ, **extra_env},
                        stdout=child_log,
                        stderr=subprocess.STDOUT,
                        # 2026-12-02（reports/203）：这里要的是"**一点控制台都不要**"。
                        # `CREATE_NO_WINDOW` 只是"分配控制台但不显示窗口"；在**默认终端
                        # 应用 = Windows Terminal** 的机器上，系统仍会为这次控制台分配
                        # 拉起一个**可见的 Terminal 窗口**（同一天实测：计划任务里的
                        # pythonw 每 5 分钟就弹一个 CASCADIA_HOSTING_WINDOW_CLASS
                        # title='Terminal'，属主正是该进程）。子进程 stdout/stderr 已经
                        # 重定向到 child_log、根本不需要控制台，所以改用
                        # `DETACHED_PROCESS`：完全不分配控制台。
                        creationflags=(
                            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                            if os.name == "nt"
                            else 0
                        ),
                    )
                logger.info("自动更新子进程已启动: pid=%s", process.pid)
            returncode, killed = _wait_auto_update_child(process, pid=process.pid)
            if killed:
                logger.warning(
                    "自动更新子进程 pid=%s 超过上限 %.0f 秒被强杀，returncode=%s",
                    process.pid,
                    _AUTO_UPDATE_CHILD_MAX_SECONDS,
                    returncode,
                )
            else:
                logger.info("自动更新子进程完成 exit=%s", returncode)
            if returncode != 0:
                # 原生崩溃/被强杀不会执行子进程内的 finally，SQLite 会留下
                # running 标记；父进程是唯一可靠的回收点。
                # 但"证据模式"回收（expected_owner_pid）只有在**确认进程已退出**
                # 时才成立：kill() 失败 + wait(30s) 也超时时子进程可能还活着，
                # 此时删它写的锁会制造两个写者。poll() 非 None = 已 reap。
                poll = getattr(process, "poll", None)
                if poll is not None and poll() is None:
                    logger.error(
                        "自动更新子进程 pid=%s 仍在运行，跳过僵尸锁回收（绝不抢活锁）",
                        process.pid,
                    )
                else:
                    try:
                        recover_interrupted_auto_update(
                            duck,
                            sqlite,
                            reason=f"update_child_exit_{returncode}",
                            expected_owner_pid=process.pid,
                        )
                    except Exception as recovery_error:  # noqa: BLE001 - 回收失败不许拖垮复位
                        logger.warning("回收更新子进程残留失败(非致命): %s", recovery_error)
            return True
        except Exception as error:
            logger.warning("自动更新子进程启动失败(非致命): %s", error)
            if process is not None:
                poll = getattr(process, "poll", None)
                if poll is None or poll() is None:
                    _kill_auto_update_child(process, pid=process.pid)
            try:
                recover_interrupted_auto_update(
                    duck,
                    sqlite,
                    reason=f"update_child_launch_failed: {error}",
                )
            except Exception as recovery_error:  # noqa: BLE001 - 回收失败不许拖垮复位
                logger.warning("回收更新子进程残留失败(非致命): %s", recovery_error)
            return False
    finally:
        with _auto_update_child_lock:
            _auto_update_child_active = False
        logger.info(
            "自动更新子进程标志已复位: active=False pid=%s",
            None if process is None else process.pid,
        )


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


def _auto_update_price_coverage(
    target_date: str, duck: DuckDBStore,
) -> tuple[int, int, int, str | None] | None:
    """目标交易日 (raw 覆盖数, qfq 覆盖数, 上市数, 本地最新 raw 日)。

    三张表都在 DuckDB 侧，合成一条 SELECT 只来回一次（第 4 列 `latest_raw` 也是
    同一个查询里的标量子查询 —— 它只用于"日历陈旧 vs 真缺数据"的区分，**不产生
    第二次往返**，`fallback_calls == 0` 的既有契约不变）；`trade_date` 参数按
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
               (SELECT COUNT(*) FROM stock_meta WHERE is_listed IS TRUE) AS listed_codes,
               (SELECT MAX(trade_date) FROM price_daily_raw) AS latest_raw""",
        [target_date, target_date],
    )
    if not rows:
        return None
    row = rows[0]
    latest_raw = row.get("latest_raw")
    return (
        int(row.get("raw_codes") or 0),
        int(row.get("qfq_codes") or 0),
        int(row.get("listed_codes") or 0),
        str(latest_raw)[:10] if latest_raw else None,
    )


def auto_update_due_reason(duck: DuckDBStore, sqlite: SQLiteStore) -> str:
    """返回**为什么该跑**（``""`` = 不该跑），供调度/启动触发分流。

    2026-12-02（reports/200 §7）：旧 `auto_update_is_due()` 把"raw 没抓"和
    "qfq 没发布"压成同一个 True，调度器只能一律起整轮 —— 实测 run2
    15:31:59→16:24:31（52.5 分钟, partial）、run4 16:35:09→17:20:42（45.6 分钟,
    `成功 5430, 失败 1`），两轮都在重抓 5,430 只 raw+qfq，而 qfq 覆盖率只有 51%
    且**源侧还没发布**。拆成原因串后调用方可以对 ``"qfq"`` 退避等源侧，而不是
    每 5 分钟再白跑一轮整轮。

    取值（顺序即优先级，与旧判据一一对应，不可互换）：
    * ``"retry"`` —— `retry_list` 有到期任务（**最高优先**，有到期重试就必须跑）；
    * ``"raw"`` —— 目标交易日 raw 覆盖不足 / 旧判据显示 raw 没到目标日（跑整轮）；
    * ``"qfq"`` —— raw 已覆盖但 qfq 覆盖不足（源侧 qfq 未发布，只等源侧）；
    * ``""`` —— 今天已经更新完了 / 更新已关闭或暂停 / 有写锁。

    触发条件（顺序即语义，不可互换）：
    1. `retry_list` 中存在已到下次重试时间的失败任务 → **直接 "retry"**，
       不受下面的价格门禁影响（有到期重试就必须启动下一轮）；
    2. 目标交易日的价格没有落地完（每日收盘后）。

    收盘前（<15:30 本地）价格期望目标是上一交易日；收盘后自动切到今日，
    服务无需重启即可在首个调度周期抓取当天数据。

    价格判据的最终形态（2026-11-30，reports/197 §3）——**raw + qfq 双表覆盖率**：
    * 取 `price_daily_raw` 与 `price_daily_qfq` 在 `target_date` 上各自覆盖的
      股票数，与 `stock_meta` 里 `is_listed IS TRUE` 的总数对比；
    * 两张表覆盖率**都 ≥ 95%** → return ""（今天已经更新完了）；
    * raw 覆盖率 < 95% → return "raw"（跑整轮）；raw 达标而 qfq 覆盖率 < 95%
      → return "qfq"（源侧还没发布，只等源侧）。qfq 未发布时 raw 即便 100%
      也不算更新完 —— 这正是 2026-11-30 丢掉 3,431 只指标重算的那条路径；
    * 覆盖率分母为 0（空库/测试库）→ 保持旧行为，用
      `MAX(price_daily_raw.trade_date)` 与 `target_date` 比较；
    * **兜底**：本地时间 ≥ 21:30 时，即使 qfq 覆盖率不达标也放行 —— 否则源侧
      整天不发布 qfq 就永远不更新（此时不再因 qfq 覆盖率不足而返回 "qfq"，
      而是回落到按日期判断）；
    * 覆盖率的每个查询都有 try/except：任何异常都回落到
      `MAX(price_daily_raw)` 判据，绝不因为门禁自身出错而卡住更新。
    """
    try:
        from app.core.storage.update_lock import any_write_lock_active

        if any_write_lock_active(duck.db_path):
            return ""
        state_rows = sqlite.query(
            "SELECT state, paused FROM auto_update_state WHERE id = 1"
        )
        if not state_rows or state_rows[0].get("state") != "enabled" or state_rows[0].get("paused"):
            return ""
        try:
            retry_rows = sqlite.query(
                """SELECT COUNT(*) AS due
                   FROM retry_list
                   WHERE retry_count < max_retries
                     AND (next_retry_at IS NULL OR next_retry_at <= CURRENT_TIMESTAMP)"""
            )
            if retry_rows and int(retry_rows[0].get("due") or 0) > 0:
                return "retry"
        except Exception:
            # 旧库/极早期启动可能还没有 retry_list；价格判定仍可独立工作。
            pass
        now = cn_now()
        # 目标交易日**只有一份算法**：`update_parts.calendar`（同一个函数
        # `IncrementalUpdater._latest_expected_trading_date` 也调它）。2026-12-10 P0
        # 就是这里与核心各算一份、字面量漂移导致的"两边口径打架"。
        target_date = trading_calendar.latest_expected_trading_date(
            sqlite, today=now.strftime("%Y-%m-%d"), now=now, logger=logger,
        )
        if not target_date:
            return ""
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
                raw_codes, qfq_codes, listed_codes, latest_raw = coverage
                # 分母为 0（空库/测试库）→ 走下面的旧判据。
                if listed_codes > 0:
                    raw_ratio = raw_codes / listed_codes
                    qfq_ratio = qfq_codes / listed_codes
                    if (
                        raw_ratio >= _AUTO_UPDATE_PRICE_COVERAGE_MIN
                        and qfq_ratio >= _AUTO_UPDATE_PRICE_COVERAGE_MIN
                    ):
                        return ""  # raw/qfq 都到位 → 今天已经更新完了
                    if raw_ratio < _AUTO_UPDATE_PRICE_COVERAGE_MIN:
                        # 2026-12-10：目标日**早于**本地最新 raw = 日历陈旧，不是缺
                        # 数据（核心侧 `flow.target_date_price_gap` 同一条边界）。
                        # 少了这道闸，日历落后一天就会每 5 分钟起一轮整轮。
                        if latest_raw is not None and latest_raw > target_day:
                            logger.info(
                                "自动更新到期(raw)：目标交易日 %s 早于本地最新 raw %s"
                                "（日历陈旧）→ 不判到期",
                                target_day, latest_raw,
                            )
                            return ""
                        logger.info(
                            "自动更新到期(raw)：%s 覆盖率 raw=%.1f%% qfq=%.1f%%"
                            "（上市 %d 只，门槛 %.0f%%，该跑整轮）",
                            target_day,
                            raw_ratio * 100,
                            qfq_ratio * 100,
                            listed_codes,
                            _AUTO_UPDATE_PRICE_COVERAGE_MIN * 100,
                        )
                        return "raw"
                    logger.info(
                        "自动更新到期(qfq)：%s raw=%.1f%% 已达标，qfq=%.1f%% 未达标"
                        "（上市 %d 只，门槛 %.0f%%）→ 源侧 qfq 未发布，等待源侧",
                        target_day,
                        raw_ratio * 100,
                        qfq_ratio * 100,
                        listed_codes,
                        _AUTO_UPDATE_PRICE_COVERAGE_MIN * 100,
                    )
                    return "qfq"
        # 旧判据 / 分母为 0 / 覆盖率查询失败 / ≥21:30 兜底：只看 raw 的 MAX(trade_date)。
        # 唯一 SQL 在 `update_parts.calendar.latest_raw_trade_date`（与核心共用）。
        latest = trading_calendar.latest_raw_trade_date(duck, strict=True)
        return "raw" if latest is None or latest < target_day else ""
    except Exception as error:
        # 未知错误不是"今天已更新完"。若返回空原因，调度器直接 continue，
        # `_startup_update_mode` 宣称的异常 -> full 兜底也永远接不到异常。
        # 沿既有 raw 原因退回整轮，不伪造 qfq-only 或 retry 的具体事实。
        logger.warning("自动更新到期检查失败，保守回落整轮(raw): %s", error)
        return "raw"


def auto_update_is_due(duck: DuckDBStore, sqlite: SQLiteStore) -> bool:
    """调度器是否该起下一轮（旧签名与旧语义一字不变）。

    唯一实现是 :func:`auto_update_due_reason`：``bool(reason)`` —— 所以
    ``"retry"``/``"raw"``/``"qfq"`` 三个原因对外都仍是 True，只有"今天已经更新完
    了 / 已关闭暂停 / 有写锁"才是 False。分流（``"qfq"`` 时只等源侧）由调用方
    自己做，判据一个都不许在调用方复制。
    """
    return bool(auto_update_due_reason(duck, sqlite))


def _startup_update_mode(
    duck: DuckDBStore, sqlite: SQLiteStore, controller: Any,
) -> str:
    """启动触发该起**哪一种**一轮：``"full"``（整轮）/ ``"qfq"``（只补 qfq）/ ``""``（不起）。

    2026-12-02（reports/200 §6）：旧行为只要 ``enabled and not paused`` 就**无条件**
    ``run_auto_update_child()``。实测（12-02 10:00:57 为上线日志守护重启 →
    10:01:54 立刻起了一轮）那一轮白跑 **13.9 分钟**：`价格更新完成: 成功 2,
    失败 0`，增量检查只发现 2 只过期，其余时间全花在外围全流程（5,582 只股票
    全集、上市元数据、CSRC 行业、公告、ETF、指数估值、指标重算）。

    2026-12-08：原因 ``"qfq"``（raw 已覆盖目标日、只差源侧 qfq 发布）**不再等**，
    而是起一轮 ``--qfq-only`` 子进程 —— 不重抓**已达标**的 raw、只重算受影响
    股票的指标（raw 真有缺口或血缘缺失的股票它照样补 raw，见
    ``prices_step.fetch_one``）。旧做法"整轮"会把已 99.9% 达标的 raw 再重抓一遍
    （≈18 分钟白烧）。

    决策（判据一个都不在这里复制，全部来自 :func:`auto_update_due_reason`）：

    * 关闭或暂停 → ``""``（连判据都不问）；
    * 原因 ``""``（今天已经更新完）→ ``""``；
    * 原因 ``"qfq"``（raw 已齐、只差源侧 qfq）→ ``"qfq"``（起 qfq-only 子进程）；
    * 其余（``"raw"`` 没抓够 / ``"retry"`` 有到期重试）→ ``"full"``；
    * **判据自身抛异常 → ``"full"``**：宁可多跑一轮，也绝不因为判据出错而不再更新。
    """
    try:
        status = controller.status()
        if not status.get("enabled") or status.get("paused"):
            return ""
        reason = auto_update_due_reason(duck, sqlite)
        if reason == "qfq":
            logger.info(
                "启动触发：raw 已覆盖目标日、qfq 未发布（源侧滞后）→ 只起一轮 qfq-only"
                "补采（不重抓 raw、不跑外围步骤）"
            )
            return "qfq"
        return "full" if reason else ""
    except Exception as error:  # noqa: BLE001 - 判据出错不许把启动更新也关掉
        logger.warning("启动更新到期判据失败，回落到旧行为(跑一轮): %s", error)
        return "full"


def _should_run_startup_update(
    duck: DuckDBStore, sqlite: SQLiteStore, controller: Any,
) -> bool:
    """兼容壳：启动触发是否该起**整轮**（= ``_startup_update_mode() == "full"``）。

    2026-12-08 起，启动触发的**唯一决策**是 :func:`_startup_update_mode`
    （``"full"`` / ``"qfq"`` / ``""``）。本函数只为既有调用点与回归保留旧语义：
    原因 ``"qfq"`` 返回 ``False`` —— 它现在**不等于**"不起子进程"，而是"不起
    整轮"，那一档改由 ``run_auto_update_child(..., qfq_only=True)`` 起 qfq-only
    补采。**新代码请直接调 `_startup_update_mode()`**，否则会漏掉 qfq-only 那一档。
    """
    return _startup_update_mode(duck, sqlite, controller) == "full"


_AUTO_UPDATE_SCHEDULER_INTERVAL_SECONDS = 300
# ── qfq-only 退避（2026-12-02，reports/200 §7）──────────────────────────────
# 现场：收盘后 raw 已齐、源侧 qfq 还没发布时，qfq 覆盖率停在 51% 不动，
# `auto_update_is_due()` 只能一律判 True → 5 分钟后又起一轮**整轮**（重抓 5,430 只
# raw+qfq，实测 45.6 分钟），整晚白跑 2~4 轮。
# 已经找到的既有"只补 qfq"入口是 `prices_step._plan_price_scope()` +
# `defer_qfq_source_lag()`（qfq<raw 的候选按"当日同水位已尝试 N 次"延迟），但它
# 只存在于子进程的整轮流程里：要从这里只跑那一段，得同时改 `data auto-update run`
# 的 CLI、AutoUpdateController.run_once 与 update_parts/flow 的步骤编排 —— 不属于
# "一小段"。故选**退避路线**：reason == "qfq" 时本轮不跑整轮，按
# 15 → 30 → 60 分钟递增退避再重试源侧（固定 15 分钟没用：一轮整轮就要 45 分钟，
# 退避永远咬不住）。退避上限 60 分钟，保证 qfq 源侧一旦发布，最多一小时内就有
# 一轮去把它抓回来；下一交易日的 "raw" 轮还会无条件再补一次。
#
# 2026-12-08：退避保持不变，但**放行的那一轮改成 `--qfq-only`**（CLI 已支持：
# 不重抓**已达标**的 raw + 只重算受影响股票的指标，外围步骤一个都不跑）。于是
# "补 qfq"不再需要一整轮 45 分钟去重抓 5,430 只 raw+qfq —— 少一半请求、raw 零
# 重复写入（raw 真有缺口/血缘缺失的股票它照样补 raw，见 prices_step.fetch_one）。
# 补采自身失败（CLI 解析/透传失败）时 CLI 会回落整轮并打 WARNING，绝不让
# qfq 补不上。
_AUTO_UPDATE_QFQ_ONLY_BACKOFF_SECONDS = 900
_AUTO_UPDATE_QFQ_ONLY_BACKOFF_MAX_SECONDS = 3600
_auto_update_qfq_backoff_until = 0.0
_auto_update_qfq_backoff_seconds = _AUTO_UPDATE_QFQ_ONLY_BACKOFF_SECONDS
_auto_update_spawn_lock = threading.Lock()
_auto_update_scheduler_started = False


def _auto_update_scheduler_loop(duck: DuckDBStore, sqlite: SQLiteStore) -> None:
    global _auto_update_qfq_backoff_until, _auto_update_qfq_backoff_seconds
    while True:
        time.sleep(_AUTO_UPDATE_SCHEDULER_INTERVAL_SECONDS)
        try:
            reason = auto_update_due_reason(duck, sqlite)
            if not reason:
                # 数据齐了 / 关闭暂停 / 有写锁 → 退避状态复位（下一个 qfq 缺口重新
                # 从 15 分钟算起，不能拿昨天升级过的 60 分钟惩罚今天）。
                _auto_update_qfq_backoff_until = 0.0
                _auto_update_qfq_backoff_seconds = _AUTO_UPDATE_QFQ_ONLY_BACKOFF_SECONDS
                continue
            if reason == "qfq":
                remaining = _auto_update_qfq_backoff_until - time.monotonic()
                if remaining > 0:
                    logger.info(
                        "qfq 未发布（raw 已覆盖目标日，源侧未发布）：等待源侧，不跑整轮"
                        "（退避中，%d 秒后再试一轮）",
                        int(remaining),
                    )
                    continue
                logger.warning(
                    "qfq 未发布（raw 已覆盖目标日，源侧未发布）：等待源侧；"
                    "放行一轮 **qfq-only** 补采（只补 qfq，不重抓 raw；当前退避 %d 分钟）",
                    _auto_update_qfq_backoff_seconds // 60,
                )
            # 2026-12-02 audit H1：这里不再持 `_auto_update_spawn_lock` ——
            # 那把锁现在只包 `run_auto_update_child()` 里 Popen 那一小段，
            # 绝不包 wait()；否则子进程一挂死，调度线程就被锁死到永远。
            if auto_update_is_due(duck, sqlite):
                # 2026-12-08：reason == "qfq" 时给子进程传 `--qfq-only` ——
                # 整轮会把已 99.9% 达标的 raw 再重抓一遍（≈18 分钟白烧），
                # 而 qfq 覆盖率一分不涨。raw/retry 轮一个字节都不变。
                run_auto_update_child(duck, sqlite, qfq_only=(reason == "qfq"))
            if reason == "qfq":
                # 只有"因为 qfq 才跑"的这一轮会加长退避；raw/retry 轮永远走原样。
                _auto_update_qfq_backoff_until = (
                    time.monotonic() + _auto_update_qfq_backoff_seconds
                )
                _auto_update_qfq_backoff_seconds = min(
                    _auto_update_qfq_backoff_seconds * 2,
                    _AUTO_UPDATE_QFQ_ONLY_BACKOFF_MAX_SECONDS,
                )
            else:
                _auto_update_qfq_backoff_until = 0.0
                _auto_update_qfq_backoff_seconds = _AUTO_UPDATE_QFQ_ONLY_BACKOFF_SECONDS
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


def _merge_initialization_readiness(
    current: dict,
    initialization_report: dict | None,
    initialization_error: str | None,
) -> dict:
    """Keep an initialization conflict fatal across every readiness refresh."""
    if initialization_report is not None:
        current["initialization"] = initialization_report
    if initialization_error:
        current.setdefault("missing", {})["initialization"] = [initialization_error]
        current.setdefault("missing_counts", {})["initialization"] = 1
        current["ready"] = False
    return current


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
            from app.core.storage.update_lock import exclusive_update

            logger.info("检测到空数据库，后台开始最小可用初始化...")
            # CLI 已在 _with_update_lock 外层持有同一把锁；这里是 Web 的最外层。
            # 整段而非单条 SQL 互斥，且冲突先于 job_logs / 网络抓取等任何写入抛出。
            with exclusive_update(duck.db_path):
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
        current = (
            prewarmed_readiness
            if prewarmed_readiness is not None
            else readiness_with_low_memory()
        )
        if prewarmed_readiness is not None:
            # 如实标注这份 readiness 与被筛选门禁复用的是**同一次**体检。
            current["screening_readiness_prewarmed"] = True
        current = _merge_initialization_readiness(
            current, initialization_report, initialization_error,
        )
        current = store_cached_data_readiness(sqlite, current)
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
            # 2026-12-02（reports/200 §6）：启动触发**必须先问到不到期**。
            # 2026-12-08：到期原因 `"qfq"` 不再"整轮重抓 raw"，而是起一轮
            # `--qfq-only` 补采。决策与理由全部收在 `_startup_update_mode()`
            # （`"full"` / `"qfq"` / `""`）；这里只负责按模式起子进程并落痕。
            startup_mode = _startup_update_mode(duck, sqlite, controller)
            if startup_mode:
                run_auto_update_child(
                    duck, sqlite, qfq_only=(startup_mode == "qfq"),
                )
            else:
                logger.info("启动时不跑更新子进程（未到期 / 已关闭或暂停）")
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
        current = (
            post_update_readiness
            if post_update_readiness is not None
            else readiness_with_low_memory()
        )
        current = _merge_initialization_readiness(
            current, initialization_report, initialization_error,
        )
        current = store_cached_data_readiness(sqlite, current)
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
    def readiness_probe(request: Request) -> JSONResponse:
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
    def health_check(request: Request) -> dict:
        """Liveness probe: 进程能应答就 200，业务降级只写进响应体。

        2026-12-02 实测：更新子进程持 DuckDB 写锁期间，这里的双库探针抛
        "Cannot open file ... already open in PID"，于是整条探活返回 503。
        外部守护/负载均衡/人都把 503 读成"服务不可用"，"正在正常更新"与
        "进程真的挂了"因此不可区分（用户原话："现在进程卡死运行一天你都
        不知道"）。现在把两件事拆开：

        * **存活**：只要进程还能构造这个响应就 200；``status`` 取
          ``ok`` / ``degraded``，``status="ok"`` ⇔ ``degraded_reasons`` 为空；
        * **降级原因**（``degraded_reasons``，全部毫秒级来源，不新建表、
          不做重查询）：
          - ``auto_update_running`` ← 已有更新锁文件
            ``update_lock_active()``（stat + 读锁文件）/ 本进程子进程内存标志
            ``auto_update_child_is_active()`` / ``job_logs`` 里最新一条
            ``job_type='incremental_update' AND status='running'`` 的行；
          - ``db_locked`` ← ``duckdb_write_lock_active()``（``.duckdb.write.lock``）
            或 DuckDB 探针抛 ``DuckDBReadLockedError``；
          - ``readiness_checking`` ← ``app.state.startup_readiness["checking"]``
            （没有已发布的核对结论 = 后台核对还没跑完）；
        * ``auto_update.elapsed_seconds`` ← 上面那条 running 作业行的
          ``started_at`` 字段（UTC ISO；解析不了一律 0，不猜负数）；
        * **真故障**：双库探针读不出来、且没有任何写窗口可以解释（库文件
          损坏 / 权限 / 磁盘掉线）才沿用旧的 503 + ``detail.status=
          "unavailable"``，status_code 不变，不新增失败面。

        写窗口内**不做** DuckDB 探针：读连接起不来时它要退避重试约 5s 才
        抛（``duckdb_store`` 的锁退避），会把健康检查从毫秒拖成秒级；
        "现在还能不能读"由 ``/api/ready`` 回答，health 只回答"进程还活着吗"。
        """
        duck = request.app.state.duck
        sqlite = request.app.state.sqlite
        degraded_reasons: list[str] = []

        def _write_window() -> tuple[bool, bool]:
            """(自动更新锁, DuckDB 写锁) —— 只 stat + 读锁文件，毫秒级。"""
            try:
                from app.core.storage.update_lock import (
                    duckdb_write_lock_active,
                    update_lock_active,
                )

                return (
                    update_lock_active(duck.db_path),
                    duckdb_write_lock_active(duck.db_path),
                )
            except Exception as error:  # noqa: BLE001 - 探测失败不得把 health 变成 500
                logger.warning("/api/health 写锁探测失败(按无锁处理): %s", error)
                return False, False

        # ① 写窗口：跨进程更新锁 + 本进程子进程标志（内存读，无 IO）。
        update_lock, duck_write_lock = _write_window()
        auto_update_running = update_lock or auto_update_child_is_active()

        # ② running 作业行：单行主键倒序（job_logs.id 是 INTEGER PRIMARY KEY
        #    AUTOINCREMENT，倒序扫一遍即命中），只取 started_at 算 elapsed。
        #    作业行"stale 未结算"也如实显示 —— 那正是"更新卡死一天"要暴露的
        #    信号（同 /api/data-status/auto-update 的 latest_job 口径）。
        job_started_at: Any = None
        try:
            job_rows = sqlite.query(
                """SELECT started_at FROM job_logs
                   WHERE job_type = 'incremental_update' AND status = 'running'
                   ORDER BY id DESC LIMIT 1"""
            )
        except Exception as error:  # noqa: BLE001 - 读不到作业行不影响探活
            logger.warning("/api/health 读取 running 作业行失败(非致命): %s", error)
            job_rows = []
        if job_rows:
            auto_update_running = True
            job_started_at = job_rows[0].get("started_at")

        # ③ 库探针：写窗口内跳过 DuckDB（见 docstring），SQLite 走 WAL 照测。
        db_locked = duck_write_lock
        if not auto_update_running and not duck_write_lock:
            try:
                duck.read_query("SELECT 1 AS ready")
            except DuckDBReadLockedError:
                db_locked = True
            except Exception as error:
                # 唯一合理例外：写窗口恰好在探测期间打开（2026-12-02 现场）。
                # 只有"没有任何写窗口解释"的读失败才沿用旧的 503。
                update_lock, duck_write_lock = _write_window()
                if update_lock or duck_write_lock:
                    auto_update_running = auto_update_running or update_lock
                    db_locked = True
                else:
                    raise HTTPException(
                        status_code=503,
                        detail={"status": "unavailable", "error": str(error)},
                    ) from error
        try:
            sqlite.query("SELECT 1 AS ready")
        except Exception as error:
            raise HTTPException(
                status_code=503,
                detail={"status": "unavailable", "error": str(error)},
            ) from error

        if auto_update_running:
            degraded_reasons.append("auto_update_running")
        if db_locked:
            degraded_reasons.append("db_locked")
        readiness = getattr(request.app.state, "startup_readiness", None)
        if not isinstance(readiness, dict) or bool(readiness.get("checking")):
            degraded_reasons.append("readiness_checking")

        elapsed_seconds: int | None = None
        if auto_update_running:
            elapsed_seconds = 0
            if job_started_at:
                try:
                    started = datetime.fromisoformat(str(job_started_at))
                    if started.tzinfo is None:
                        # job_logs.started_at 的 schema 默认 CURRENT_TIMESTAMP 是 UTC
                        started = started.replace(tzinfo=UTC)
                    elapsed_seconds = int(
                        max((datetime.now(UTC) - started).total_seconds(), 0.0)
                    )
                except (TypeError, ValueError) as error:
                    logger.warning("/api/health 解析作业 started_at 失败: %s", error)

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
        # 兼容：version/config_loaded/frontend_build 的字段名与取值都不变，
        # status 从"恒 ok"扩成 ok/degraded，新增两个只增不改的字段。
        return {
            "status": "degraded" if degraded_reasons else "ok",
            "version": "0.1.0",
            "config_loaded": True,
            "frontend_build": frontend_build,
            "degraded_reasons": degraded_reasons,
            "auto_update": {
                "running": bool(auto_update_running),
                "elapsed_seconds": elapsed_seconds,
            },
        }

    # ─── 数据库状态 ──────────────────────────────────────────────
    @app.get("/api/db/status")
    def db_status(request: Request) -> dict:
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
