"""日志治理：子进程日志的按大小轮转 + 已知第三方噪音抑制。

背景：``data/logs/auto-update-child.log`` 是自动更新子进程 stdout/stderr 的
重定向目标，父进程只能"打开文件交给 Popen"，写入全在子进程侧。实测 39 天
长到 108.9 MB / 142 万行，其中 41% 是价格类逐请求 INFO（见
``app/core/adapters/manager.py`` 的降级）。本模块只管三件事：轮转那个文件、
压掉已知噪音、给"日志链路静默死亡"装一条心跳守护（见 ``start_log_watchdog``，
reports/199 §1）；不改任何业务口径。
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import threading
import time
import warnings
from pathlib import Path
from typing import TextIO

logger = logging.getLogger(__name__)

#: pandas 的 SettingWithCopyWarning 文案前缀（来自 akshare 内部，非本项目代码）。
_PANDAS_COPY_WARNING = r"A value is being set on a copy of a slice"

#: 逐请求噪音的 logger 名单：INFO 级别下的每个 HTTP 请求都会留一行。
_NOISY_THIRD_PARTY_LOGGERS = ("httpx", "httpcore")


def _backup_path(path: Path, index: int) -> Path:
    """备份文件名：``<name>.1``（最近一份）… ``<name>.N``（最旧一份）。"""
    return path.with_name(f"{path.name}.{index}")


def _rotate_if_oversized(path: Path, *, max_bytes: int, backups: int) -> bool:
    """``path`` 超过 ``max_bytes`` 时滚动成 ``.1 … .backups``；真的转了返回 True。

    Windows 上删除/改名正被别的进程占用的文件会抛 ``OSError``（PermissionError
    是子类），比如上一轮子进程留下的僵尸句柄还开着旧文件。这里整段吞掉：轮转是
    尽力而为的清理，失败的最坏结果是日志继续变长，绝不能因此让更新子进程起不来。
    """
    try:
        if not path.is_file() or path.stat().st_size <= max_bytes:
            return False
        keep = max(int(backups), 0)
        if keep == 0:
            path.unlink()
            return True
        oldest = _backup_path(path, keep)
        if oldest.exists():
            oldest.unlink()
        for index in range(keep - 1, 0, -1):
            source = _backup_path(path, index)
            if source.exists():
                source.replace(_backup_path(path, index + 1))
        path.replace(_backup_path(path, 1))
        return True
    except OSError:
        return False


def open_child_log(
    path: Path,
    *,
    max_bytes: int = 50 * 1024 * 1024,
    backups: int = 3,
) -> TextIO:
    """打开子进程日志（UTF-8 追加），打开前先按文件大小做一次轮转。

    为什么不用 ``logging.handlers.RotatingFileHandler``：这个文件不是 logging
    handler 的输出目标，而是 ``subprocess.Popen(stdout=...)`` 的重定向目标——
    每一行都由子进程直接写进文件描述符，父进程的 handler 既看不到也不计数；
    handler 的 ``maxBytes`` 只在"父进程自己写日志"时才判一次，对子进程的
    stdout 完全无效。所以只能"打开前按文件大小判断"这种进程外可见的轮转。

    轮转规则：``path`` 超过 ``max_bytes`` 时 ``path.1 ← path``、``path.2 ←
    path.1`` … 依次滚动，只保留 ``backups`` 份，最旧的删除；随后重建空文件。
    轮转的任何 ``OSError`` 都会被吞掉并继续追加（见 ``_rotate_if_oversized``）。

    返回的文件对象用于 ``with`` 块，语义与 ``path.open("a", encoding="utf-8")``
    一致。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_if_oversized(path, max_bytes=max_bytes, backups=backups)
    return path.open("a", encoding="utf-8")


def _has_copy_warning_filter() -> bool:
    """``warnings.filters`` 里是否已有我们那条 ignore 过滤器（幂等判据）。"""
    for entry in warnings.filters:
        if entry[0] != "ignore":
            continue
        if getattr(entry[1], "pattern", None) == _PANDAS_COPY_WARNING:
            return True
    return False


def silence_known_noise() -> None:
    """压掉已知的第三方噪音（幂等：重复调用不会叠加过滤器）。

    - pandas ``SettingWithCopyWarning``：实测 14456 条，全部来自 akshare 内部
      （``akshare/stock_fundamental/stock_gbjg_em.py``），不是本项目代码。
      **故意不 import pandas**——启动路径上导入 pandas 太重，而按 warning
      message 过滤根本不需要那个模块。
    - ``httpx`` / ``httpcore``：INFO 级别下每个请求打一行
      ``HTTP Request: GET https://... "HTTP/1.1 200 OK"``，降到 WARNING 后只会
      剩下真正的异常。

    **副作用只允许是这两类**：``warnings.filters`` 和 ``httpx`` / ``httpcore``
    的 logger 级别。绝对不 print / echo / 写 stdout —— 调用方之一是 CLI
    （``app/cli/main.py``），它的 **stdout 是 JSON 协议通道**（OpenCode 按
    ``make_response`` 的结构解析），自动更新子进程的 stdout 又被重定向成运维
    日志；这里多打一个字都是脏数据。（2026-11-30 reports/197 §4 复核：本函数
    没有任何输出语句。）
    """
    if not _has_copy_warning_filter():
        warnings.filterwarnings("ignore", message=_PANDAS_COPY_WARNING)
    for name in _NOISY_THIRD_PARTY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


# ─────────────────────────────────────────────────────────────────────────────
# 3) 日志链路守护（reports/199 §1：Web 进程 22:59:38 之后日志静默死亡 75 分钟）
# ─────────────────────────────────────────────────────────────────────────────

#: 项目统一的日志行格式：与 ``app/web/main.py::run_server()`` 的 ``basicConfig``
#: 同一份。兜底 handler 必须用它，否则故障期间的日志和别的文件对不上时间线。
_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

#: 兜底文件的轮转上限：单文件 20 MB、留 2 份历史。``app-fallback.log`` 只在主链路
#: 已经死掉时才有写入（量很小），上限只是防"主链路死了很久没人管"把它撑爆。
_FALLBACK_MAX_BYTES = 20 * 1024 * 1024
_FALLBACK_BACKUP_COUNT = 2

#: 链路持续失效时的复报间隔（秒）：每 30 分钟最多再报一次"仍未恢复"，不刷屏。
_UNRECOVERED_NOTICE_INTERVAL = 30 * 60

#: 守护线程名：事故现场靠 ``threading.enumerate()`` 认人，必须稳定。
_WATCHDOG_THREAD_NAME = "vd-log-watchdog"

# 守护线程的模块级状态，全部由 ``_watchdog_lock`` 保护：
# - ``_watchdog_thread``：线程对象，非空且 alive 就说明"已经启动过"（幂等判据）；
# - ``_watchdog_stop``：本轮停止信号（每轮新建，避免上一轮的 set 状态漏到下一轮）；
# - ``_watchdog_fallback_handler``：兜底 handler，**非空就是"已装过"的模块级标志**；
# - ``_watchdog_last_notice``：上次报警的 ``time.monotonic()``（None = 还没报过）。
_watchdog_lock = threading.Lock()
_watchdog_thread: threading.Thread | None = None
_watchdog_stop: threading.Event | None = None
_watchdog_fallback_handler: logging.Handler | None = None
_watchdog_last_notice: float | None = None


def _current_log_size(path: Path) -> int:
    """``path`` 当前字节数；文件不存在/读不到一律按 0 处理。

    守护线程只判断"这一轮心跳有没有让它变大"，所以"不存在"与"空文件"不必区分
    ——两者都等于"stderr 这条链路没把字节落到磁盘上"。``OSError`` 也吞掉：文件
    被移走、权限变化本身就是链路故障的表现，不能让它把线程打挂。
    """
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _flush_root_handlers() -> None:
    """逐个 flush root 上的 handler，**每个都单独 try/except**。

    判据是"文件字节数有没有增长"，而 ``StreamHandler`` 写 stderr 时是带缓冲的：
    "``logger.info()`` 返回了"不等于"字节已经落盘"。心跳之后不显式 flush，正常的
    链路也会被误判成已死，所以这一步是判据的组成部分，不是可选优化。
    """
    for handler in list(logging.getLogger().handlers):
        try:
            handler.flush()
        except Exception as error:  # 单个 handler 坏了不能影响其它 handler 落盘
            logger.debug("flush 日志 handler 失败(已忽略): %s", error)


def _install_fallback_handler(fallback_path: Path) -> str:
    """把兜底的 ``RotatingFileHandler`` 装到 **root logger**（只装一次）。

    返回三种结果，调用方据此决定报警措辞：``"installed"``（本次装上了）、
    ``"present"``（之前已经装过）、``"failed"``（装不上，下一轮心跳再试）。
    """
    global _watchdog_fallback_handler
    with _watchdog_lock:
        if _watchdog_fallback_handler is not None:
            return "present"
        try:
            fallback_path.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                fallback_path,
                maxBytes=_FALLBACK_MAX_BYTES,
                backupCount=_FALLBACK_BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter(_LOG_FORMAT))
            logging.getLogger().addHandler(handler)
        except Exception as error:  # 装不上也要让线程继续跑，绝不外抛
            logger.debug("安装兜底日志 handler 失败(已忽略): %s", error)
            return "failed"
        _watchdog_fallback_handler = handler
        return "installed"


def _report_dead_link(
    start_log_path: Path, fallback_path: Path, before: int, after: int
) -> None:
    """判定"stderr→文件"这条链路已死之后的处置：装兜底 handler + 报警。

    报警有上限：首次立即报，之后每 ``_UNRECOVERED_NOTICE_INTERVAL``（30 分钟）
    **最多**再报一次——心跳每 5 分钟一轮，不设上限就是自己造刷屏。
    """
    global _watchdog_last_notice
    outcome = _install_fallback_handler(fallback_path)
    now = time.monotonic()
    with _watchdog_lock:
        last = _watchdog_last_notice
        if last is not None and now - last < _UNRECOVERED_NOTICE_INTERVAL:
            return
        _watchdog_last_notice = now
    if outcome == "installed":
        logger.warning(
            "[日志链路失效] stderr 重定向在 %s 之后不再增长（before=%s after=%s），"
            "已切换到 %s 继续记录；请检查 fd 2 是否被关闭",
            start_log_path, before, after, fallback_path,
        )
    elif outcome == "present":
        logger.warning(
            "[日志链路仍未恢复] %s 仍无增长（before=%s after=%s），日志继续写入 %s；"
            "请检查 fd 2 是否被关闭",
            start_log_path, before, after, fallback_path,
        )
    else:
        logger.warning(
            "[日志链路失效] stderr 重定向在 %s 之后不再增长（before=%s after=%s），"
            "且兜底日志 %s 打不开，本轮仍然无处落盘；请检查 fd 2 与日志目录权限",
            start_log_path, before, after, fallback_path,
        )


def _log_watchdog_loop(
    start_log_path: Path,
    interval: float,
    fallback_path: Path,
    stop_event: threading.Event,
) -> None:
    """守护线程主体：心跳 → flush → 比对字节数 → 必要时切兜底。

    每一轮整体包在 ``try/except`` 里：磁盘满、路径被删、handler 抛异常都只记
    ``logger.debug``。线程一旦死掉，就正好回到 reports/199 §1 那个"日志静默死亡、
    进程还在服务"的现场——宁可这一轮什么都不做，也不能让线程退出。
    """
    while not stop_event.is_set():
        try:
            before = _current_log_size(start_log_path)
            logger.info(
                "[heartbeat] pid=%s threads=%s 运行中",
                os.getpid(),
                threading.active_count(),
            )
            _flush_root_handlers()
            after = _current_log_size(start_log_path)
            if after <= before:
                _report_dead_link(start_log_path, fallback_path, before, after)
        except Exception as error:  # 守护线程绝不许死：任何异常都吞掉
            logger.debug("日志链路守护心跳失败(已忽略): %s", error)
        if stop_event.wait(interval):
            break


def start_log_watchdog(
    start_log_path: Path,
    *,
    interval: float = 300.0,
    fallback_path: Path | None = None,
) -> None:
    """启动"日志链路守护"daemon 线程（**幂等**：重复调用只会有 1 个线程）。

    为什么需要它（reports/199 §1）：服务用 ``start.bat`` 的
    ``2>>data\\logs\\start.log`` 把 stderr 重定向到文件，而 logging 对"写不进去"
    是**静默失败**的。2026-12-01 实测 Web 进程从 22:59:38 起 75 分钟、跨 150 次
    HTTP 请求一个字节都没写，``/api/health`` 却一直 200——故障完全无声。

    判据：每 ``interval`` 秒打一行心跳，flush 后比对 ``start_log_path`` 的字节数，
    **``after <= before`` 即判定"stderr→文件"这条链路已死**（心跳没让它变长）。
    此时把 ``RotatingFileHandler(fallback_path)`` 装到 root logger（只装一次），
    报警并继续跑：后续心跳落到兜底文件，"日志死了"这件事本身仍然可观测。

    参数：
    - ``start_log_path``：stderr 重定向目标（``data/logs/start.log``）；
    - ``interval``：心跳间隔秒数，默认 300（5 分钟）；
    - ``fallback_path``：兜底文件，默认与 ``start_log_path`` 同目录的
      ``app-fallback.log``。

    **绝不抛异常**：启动阶段任何问题都只记 ``logger.debug``——调用方是
    ``run_server()``，守护装不上不能拖累服务启动。
    """
    global _watchdog_thread, _watchdog_stop
    try:
        target = Path(start_log_path)
        fallback = (
            Path(fallback_path)
            if fallback_path is not None
            else target.with_name("app-fallback.log")
        )
        period = float(interval)
        if not period > 0:  # NaN / 0 / 负数都回落到默认 5 分钟，别把 CPU 打满
            period = 300.0
        with _watchdog_lock:
            if _watchdog_thread is not None and _watchdog_thread.is_alive():
                return
            stop_event = threading.Event()
            thread = threading.Thread(
                target=_log_watchdog_loop,
                args=(target, period, fallback, stop_event),
                name=_WATCHDOG_THREAD_NAME,
                daemon=True,
            )
            _watchdog_thread = thread
            _watchdog_stop = stop_event
            thread.start()
        logger.info("日志链路守护已启动：心跳每 %ss，失效时切换 %s", period, fallback)
    except Exception as error:  # 启动失败只降级，绝不影响主服务
        logger.debug("日志链路守护启动失败(已忽略): %s", error)


def _stop_log_watchdog(*, timeout: float = 5.0) -> None:
    """停掉守护线程并复位模块级状态（**测试专用**；生产里线程活到进程退出）。

    顺手摘掉守护线程装上的兜底 handler 并关闭句柄：否则后续用例的日志会继续写进
    上一个 ``tmp_path``，Windows 上还会让临时目录删不掉。
    """
    global _watchdog_fallback_handler, _watchdog_last_notice
    global _watchdog_stop, _watchdog_thread
    with _watchdog_lock:
        thread = _watchdog_thread
        stop_event = _watchdog_stop
        _watchdog_thread = None
        _watchdog_stop = None
        _watchdog_last_notice = None
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    with _watchdog_lock:
        handler = _watchdog_fallback_handler
        _watchdog_fallback_handler = None
    if handler is not None:
        try:
            logging.getLogger().removeHandler(handler)
            handler.close()
        except Exception as error:  # 清理失败只记 debug，别污染用例结果
            logger.debug("摘除兜底日志 handler 失败(已忽略): %s", error)
