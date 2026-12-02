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
import sys
import threading
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import TextIO

logger = logging.getLogger(__name__)

#: pandas ``SettingWithCopyWarning`` 的文案前缀（来自 akshare 内部，非本项目代码）。
#: 两种文案都要覆盖，缺一个就等于没过滤：
#:
#: * 现行（pandas 2.x）：``A value is **trying to be** set on a copy of a slice from a
#:   DataFrame.``（``pandas/core/generic.py::_check_setitem_copy``）
#: * 旧版：``A value is **being** set on a copy of a slice ...``
#:
#: 三个细节都是实测踩出来的，缺一个过滤就静默失效：
#:
#: 1. ``warnings.filterwarnings(message=...)`` 是**前缀正则**（``re.match``），
#:    旧写法只认 ``A value is being set ...``，而 pandas 实际抛的是
#:    ``A value is trying to be set ...`` → **从来没匹配上过**（2026-12 实测：一轮更新
#:    stderr 1103 行里有 960 行 = 这条 6 行 ×160 次）；
#: 2. 两种文案都要认 → ``(?:being|trying to be)`` 分支；
#: 3. pandas 的真 message **以换行开头**（``t = "\nA value is trying to be set ..."``），
#:    所以前缀前面必须有 ``\s*``——只把词换成 ``trying to be`` 仍然匹配不上。
_PANDAS_COPY_WARNING = r"\s*A value is (?:being|trying to be) set on a copy of a slice"

#: 第三方库**自己内部**的 FutureWarning 收窄到 akshare：本项目改不了它的调用方式，
#: 但它会按请求数刷屏（每个 ``pd.read_html`` / 字段写入都可能来一条）。
#: ``module=`` 在 ``warnings.warn`` 里匹配的是**发出警告那个模块的 ``__name__``**
#: （实测是 ``akshare.stock_fundamental.stock_gbjg_em``，不是文件路径），所以这里
#: 用点号正则；**不放宽**成"所有 FutureWarning"（那是我们自己的升级信号）。
_AKSHARE_MODULE_PATTERN = r"akshare\..*"

#: 一条要装的 warnings 过滤器：``(message 前缀正则, category, module 正则)``。
#: ``message=""`` = 不限文案，``module=""`` = 不限模块。
_NoiseFilter = tuple[str, type[Warning], str]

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


def _loaded_setting_with_copy_warning() -> type[Warning] | None:
    """从 ``sys.modules`` 里**已经导入**的 pandas 取 ``SettingWithCopyWarning`` 类。

    **刻意不 import pandas**：本模块挂在 CLI / Web 的启动路径上
    （``app/cli/main.py::_configure_update_logging``、``app/web/main.py::run_server``），
    import pandas 要几百毫秒还要连带 numpy / pytz，为了装一条过滤器不值当。

    取舍（写清楚，免得下一个人以为是漏了）：**取不到就不装这条**——pandas 尚未导入时
    这条过滤器不存在，此时靠 :data:`_PANDAS_COPY_WARNING` 那条 message 前缀兜住
    （两种历史文案 + 前导换行都覆盖）。取到就能**连"pandas 又改了措辞"一起免疫**——
    这正是"按 category 过滤"比"猜文案"结实的地方：文案是别人的内部实现细节，
    ``SettingWithCopyWarning`` 这个类名才是稳定契约。
    """
    pandas = sys.modules.get("pandas")
    if pandas is None:
        return None
    errors = getattr(pandas, "errors", None) or sys.modules.get("pandas.errors")
    candidate = getattr(errors, "SettingWithCopyWarning", None)
    if isinstance(candidate, type) and issubclass(candidate, Warning):
        return candidate
    return None


def _noise_filters() -> tuple[_NoiseFilter, ...]:
    """要装的 ``warnings`` 过滤器清单（每次调用现算，因为 category 依赖已加载的模块）。"""
    filters: list[_NoiseFilter] = [
        # 1) 主防线：两种文案 + 前导换行，**不依赖 pandas 是否已加载**。
        (_PANDAS_COPY_WARNING, Warning, ""),
        # 2) akshare 内部的 FutureWarning（第三方弃用提示，改不了但刷屏）。
        ("", FutureWarning, _AKSHARE_MODULE_PATTERN),
    ]
    copy_warning = _loaded_setting_with_copy_warning()
    if copy_warning is not None:
        # 3) 兜底：按 category 认人，pandas 再改文案也不会漏（前提是它已在内存里）。
        filters.append(("", copy_warning, ""))
    return tuple(filters)


def _has_noise_filter(message: str, category: type[Warning], module: str) -> bool:
    """``warnings.filters`` 里是否已有**这一条** ignore 过滤器（幂等判据）。

    比对的是 ``filterwarnings`` 编译后的四条：action / message 正则 / category /
    module 正则。``warnings`` 把**空** message 与**空** module 都存成 ``None``
    （不是空字符串、也不是 ``re.compile("")``），所以两边都归一成 "pattern 或 None" 再比。
    """
    expected_message = message or None
    expected_module = module or None
    for entry in warnings.filters:
        if entry[0] != "ignore" or entry[2] is not category:
            continue
        if getattr(entry[1], "pattern", None) != expected_message:
            continue
        if getattr(entry[3], "pattern", None) != expected_module:
            continue
        return True
    return False


def silence_known_noise() -> None:
    """压掉已知的第三方噪音（幂等：重复调用不会叠加过滤器）。

    - pandas ``SettingWithCopyWarning``：实测 14456 条，全部来自 akshare 内部
      （``akshare/stock_fundamental/stock_gbjg_em.py``），不是本项目代码。
      **故意不 import pandas**——启动路径上导入 pandas 太重，而按 warning
      message 过滤根本不需要那个模块。代价是"按 category 过滤"那条只有在
      pandas 已经在 ``sys.modules`` 里时才装得上（见
      :func:`_loaded_setting_with_copy_warning` 的取舍说明）；message 前缀那条
      永远装得上，两种文案 + 前导换行都覆盖。
    - ``httpx`` / ``httpcore``：INFO 级别下每个请求打一行
      ``HTTP Request: GET https://... "HTTP/1.1 200 OK"``，降到 WARNING 后只会
      剩下真正的异常。

    **副作用只允许是这两类**：``warnings.filters`` 和 ``httpx`` / ``httpcore``
    的 logger 级别。绝对不 print / echo / 写 stdout —— 调用方之一是 CLI
    （``app/cli/main.py``），它的 **stdout 是 JSON 协议通道**（OpenCode 按
    ``make_response`` 的结构解析），自动更新子进程的 stdout 又被重定向成运维
    日志；这里多打一个字都是脏数据。（2026-11-30 reports/197 §4 复核：本函数
    没有任何输出语句。）

    过滤器清单见 :func:`_noise_filters`（message 前缀 / akshare FutureWarning /
    pandas category），幂等判据是**逐条**比对，不是"总条数"——混合清单下按条数
    判断会漏装或重复装。
    """
    for message, category, module in _noise_filters():
        if _has_noise_filter(message, category, module):
            continue
        warnings.filterwarnings(
            "ignore", message=message, category=category, module=module,
        )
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

#: 判活回读的窗口：只看主日志**末尾 256 KB**。心跳一行约 120 字节，256 KB 覆盖约
#: 2000 行，足够覆盖"刚写完立刻读"的距离；主日志动辄几十 MB，绝不整文件读。
_WATCHDOG_READBACK_BYTES = 256 * 1024

#: 第一次回读没看到本轮标记时，再等多久重读一次（秒）。NTFS 上"刚 flush 完、
#: 另开句柄按路径读"偶尔看不到刚写的那一页，单次读空不足以判死。
_WATCHDOG_GRACE_SECONDS = 1.0

#: 判死的两种理由，报警文案必须能分辨是"文件读不到"还是"文件里没有本轮心跳"
#: （2026-12-02 误报复盘：只有一句"不再增长"分不清是链路死了还是读了别人的缓存）。
_DEAD_REASON_READ_FAILED = "判活回读失败"
_DEAD_REASON_NO_CONTENT = "内容未落盘"

#: 心跳前缀：``scripts/watch_service.py`` 按 ``"[heartbeat]"`` 找行、按行首
#: ``YYYY-MM-DD HH:MM:SS`` 解时间戳、按 ``pid=(\d+)`` 取进程号。前缀与 ``pid=``
#: 是与外部守护的契约，改了就判"应用内日志守护没在跑"。
_HEARTBEAT_PREFIX = "[heartbeat]"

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
    """``path`` 当前字节数；文件不存在/读不到一律按 0 处理（**仅作 debug 参考**）。

    2026-12-02 17:27:28 生产实测（pid=140600）：``stat().st_size`` 读"另一个进程
    （cmd.exe 的 ``2>>`` 追加句柄）"写过的文件会滞后一拍 —— 心跳明明落了盘，
    ``before`` 与 ``after`` 却都是 4329755，于是误判一次 ``[日志链路失效]``、
    装了摘不掉的兜底 handler。**尺寸不是证据、内容才是**：判活只看
    ``_probe_heartbeat`` 的回读结果；这个函数现在仅用于在报警里附一行参考尺寸，
    不参与任何判定。``OSError`` 仍吞掉（文件被移走/权限变化本身就是故障表现，
    不能让它把线程打挂）。
    """
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _flush_root_handlers() -> None:
    """逐个 flush root 上的 handler，**每个都单独 try/except**。

    判据是"主日志末尾能不能回读到本轮标记"，而 ``StreamHandler`` 写 stderr 时是
    带缓冲的："``logger.info()`` 返回了"不等于"字节已经落盘"。心跳之后不显式
    flush，正常链路也会被误判成已死，所以这一步是判据的组成部分，不是可选优化。
    """
    for handler in list(logging.getLogger().handlers):
        try:
            handler.flush()
        except Exception as error:  # 单个 handler 坏了不能影响其它 handler 落盘
            logger.debug("flush 日志 handler 失败(已忽略): %s", error)


def _read_log_tail(path: Path, *, max_bytes: int) -> str:
    """回读 ``path`` 末尾 ``max_bytes`` 字节并按 UTF-8 解码。

    ``OSError``（文件不存在 / 被独占 / 权限变了）**故意不吞**：调用方要靠它把
    "读不到文件"（``判活回读失败``）与"文件读得到但没有本轮心跳"（``内容未落盘``）
    分成两种文案。截断点可能落在多字节字符中间，``errors="replace"`` 兜住即可
    —— 判活只找 ASCII 标记，坏掉的那个字符不影响结论。
    """
    limit = max(int(max_bytes), 1)
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - limit))
        raw = handle.read()
    return raw.decode("utf-8", errors="replace")


def _build_heartbeat(seq: int) -> tuple[str, str]:
    """生成一轮心跳：``(整行文案, 本轮唯一标记)``。

    格式（``[heartbeat]`` 前缀与 ``pid=`` 是与外部守护
    ``scripts/watch_service.py`` 的契约，不许改）::

        [heartbeat] pid=140600 seq=42 at=2026-12-02T17:27:28.123456+08:00 threads=12 运行中

    ``seq`` 每轮 +1（单调），``at=`` 是本轮时间戳；两者拼成
    ``seq=42 at=2026-12-02T17:27:28.123456+08:00`` 作为回读要找的**唯一标记**：
    只找 ``seq=42`` 会被 ``seq=420`` 或上一个进程的同号 seq 骗过去，必须连 ``at=``
    一起比。
    """
    stamp = datetime.now().astimezone().isoformat()
    marker = f"seq={int(seq)} at={stamp}"
    message = (
        f"{_HEARTBEAT_PREFIX} pid={os.getpid()} {marker} "
        f"threads={threading.active_count()} 运行中"
    )
    return message, marker


def _wait_grace(grace: float, stop_event: threading.Event | None = None) -> None:
    """两次回读之间等一等；等的是 ``stop_event``，停线程时不必干等满 ``grace``。"""
    try:
        seconds = float(grace)
    except (TypeError, ValueError):
        seconds = 0.0
    if not seconds > 0:  # NaN / 0 / 负数都等于"不等待"
        return
    if stop_event is not None:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


def _probe_heartbeat(
    log_path: Path,
    marker: str,
    *,
    readback_bytes: int = _WATCHDOG_READBACK_BYTES,
    grace: float = _WATCHDOG_GRACE_SECONDS,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str, str]:
    """回读 ``log_path`` 末尾，判定**本轮**心跳是否真的落盘。

    返回 ``(healthy, reason, detail)``：

    - ``(True, "", "")``：两次回读里至少一次看到了本轮标记 → 链路健康；
    - ``(False, "判活回读失败", "<异常文案>")``：最后一次回读仍读不动；
    - ``(False, "内容未落盘", "")``：文件读得到，但两次都没有本轮标记。

    第一次没看到时等 ``grace`` 秒再读一次（默认 1.0s），**两次都不含**才判死 ——
    这正是 2026-12-02 那次误报的解药：单次读空既可能是链路真死了，也可能只是
    "刚写的那一页还没被另一个句柄看见"，重读一次就能把两者分开。
    """
    detail = ""
    for attempt in range(2):
        if attempt:
            _wait_grace(grace, stop_event)
        try:
            tail = _read_log_tail(log_path, max_bytes=readback_bytes)
        except OSError as error:
            detail = f"{type(error).__name__}: {error}"
            continue
        if marker in tail:
            return True, "", ""
        detail = ""
    if detail:
        return False, _DEAD_REASON_READ_FAILED, detail
    return False, _DEAD_REASON_NO_CONTENT, ""


def _install_fallback_handler(fallback_path: Path) -> str:
    """把兜底的 ``RotatingFileHandler`` 装到 **root logger**（**幂等：绝不叠加**）。

    返回三种结果，调用方据此决定报警措辞：``"installed"``（本次装上了）、
    ``"present"``（之前已经装过且仍挂在 root 上）、``"failed"``（装不上，下一轮
    心跳再试）。

    幂等判据是"模块级引用非空 **且** 那个 handler 还在 root.handlers 里"：只查引用
    会被"别人把它摘掉了"骗过去，导致 root 上其实没有兜底、日志照样丢。
    """
    global _watchdog_fallback_handler
    with _watchdog_lock:
        existing = _watchdog_fallback_handler
        if existing is not None:
            root = logging.getLogger()
            if existing in root.handlers:
                return "present"
            # 已被别人从 root 摘掉：别当"已装"，关掉旧句柄后重装一份。
            _watchdog_fallback_handler = None
            try:
                existing.close()
            except Exception as error:  # 关不掉也只是句柄泄漏，不能外抛
                logger.debug("关闭残留兜底日志 handler 失败(已忽略): %s", error)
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


def _uninstall_fallback_handler() -> bool:
    """把兜底 handler 从 root **摘掉并关闭**；没装过返回 False（幂等）。

    ``removeHandler`` 与 ``close()`` 必须成对：只摘不关会漏文件句柄（Windows 上
    临时目录删不掉、兜底文件被锁）；只关不摘会让 root 继续持有一个已关闭的
    handler，后续每条日志都会在它身上抛 "I/O operation on closed file"
    —— 在 logging 内部被吞成 "--- Logging error ---" 噪音。

    这个函数是"恢复后卸载兜底"的唯一出口，``_stop_log_watchdog`` 也复用它。
    """
    global _watchdog_fallback_handler
    with _watchdog_lock:
        handler = _watchdog_fallback_handler
        _watchdog_fallback_handler = None
    if handler is None:
        return False
    try:
        logging.getLogger().removeHandler(handler)
    except Exception as error:  # 摘不掉也要继续关句柄，绝不影响主服务
        logger.debug("摘除兜底日志 handler 失败(已忽略): %s", error)
    try:
        handler.close()
    except Exception as error:
        logger.debug("关闭兜底日志 handler 失败(已忽略): %s", error)
    return True


def _mark_link_recovered(fallback_path: Path) -> None:
    """链路恢复：**先**摘兜底 handler，**再**把 ``[日志链路恢复]`` 写进主日志。

    顺序是硬要求：反过来的话这条恢复消息会同时落进 ``start.log`` 与
    ``app-fallback.log``——外部守护看到兜底文件里也有心跳，现场就自相矛盾。
    顺手把复报计时归零：下一轮再失效时要能立刻重新报警，而不是等满 30 分钟。
    """
    global _watchdog_last_notice
    removed = _uninstall_fallback_handler()
    with _watchdog_lock:
        _watchdog_last_notice = None
    if removed:
        logger.warning(
            "[日志链路恢复] 已卸载兜底 handler（%s），日志已回到主链路", fallback_path
        )


def _report_dead_link(
    start_log_path: Path,
    fallback_path: Path,
    *,
    reason: str,
    detail: str,
    seq: int,
    readback_bytes: int,
    grace: float,
    size_before: int,
    size_after: int,
) -> None:
    """判定"stderr→文件"这条链路已死之后的处置：装兜底 handler + 报警。

    报警有上限：首次立即报，之后每 ``_UNRECOVERED_NOTICE_INTERVAL``（30 分钟）
    **最多**再报一次——心跳每 5 分钟一轮，不设上限就是自己造刷屏。

    ``reason`` 原样带进文案，现场靠它区分两种死法（``判活回读失败`` = 文件读不到，
    ``内容未落盘`` = 读得到但本轮心跳没进去）；``size_before`` / ``size_after``
    只是附带的参考尺寸，**不是判据**（见 ``_current_log_size`` 的误报复盘）。
    """
    global _watchdog_last_notice
    outcome = _install_fallback_handler(fallback_path)
    now = time.monotonic()
    with _watchdog_lock:
        last = _watchdog_last_notice
        if last is not None and now - last < _UNRECOVERED_NOTICE_INTERVAL:
            return
        _watchdog_last_notice = now
    readback_kb = max(int(readback_bytes), 0) // 1024
    evidence = (
        f"{reason}：{start_log_path} 末尾 {readback_kb} KB 两次回读"
        f"（间隔 {float(grace)}s）都没有本轮心跳 seq={int(seq)}"
        + (f"（{detail}）" if detail else "")
        + f"；尺寸仅参考 before={size_before} after={size_after}"
    )
    if outcome == "installed":
        logger.warning(
            "[日志链路失效] %s，已切换到 %s 继续记录；请检查 fd 2 是否被关闭",
            evidence, fallback_path,
        )
    elif outcome == "present":
        logger.warning(
            "[日志链路仍未恢复] %s，日志继续写入 %s；请检查 fd 2 是否被关闭",
            evidence, fallback_path,
        )
    else:
        logger.warning(
            "[日志链路失效] %s，且兜底日志 %s 打不开，本轮仍然无处落盘；"
            "请检查 fd 2 与日志目录权限",
            evidence, fallback_path,
        )


def _log_watchdog_loop(
    start_log_path: Path,
    interval: float,
    fallback_path: Path,
    stop_event: threading.Event,
    *,
    readback_bytes: int = _WATCHDOG_READBACK_BYTES,
    grace: float = _WATCHDOG_GRACE_SECONDS,
) -> None:
    """守护线程主体：心跳 → flush → **回读主日志末尾找本轮标记** → 切/摘兜底。

    每一轮整体包在 ``try/except`` 里：磁盘满、路径被删、handler 抛异常都只记
    ``logger.debug``。线程一旦死掉，就正好回到 reports/199 §1 那个"日志静默死亡、
    进程还在服务"的现场——宁可这一轮什么都不做，也不能让线程退出。

    判活**只看内容**（``_probe_heartbeat`` 回读本轮唯一标记），不看文件字节数：
    2026-12-02 17:27:28 的误报就是 ``st_size`` 读到旧值造成的（pid=140600，
    before=after=4329755，而 start.log 之后照常写）。
    """
    seq = 0
    while not stop_event.is_set():
        try:
            seq += 1
            message, marker = _build_heartbeat(seq)
            size_before = _current_log_size(start_log_path)  # 仅 debug，不作判据
            logger.info("%s", message)
            _flush_root_handlers()
            size_after = _current_log_size(start_log_path)  # 仅 debug，不作判据
            healthy, reason, detail = _probe_heartbeat(
                start_log_path,
                marker,
                readback_bytes=readback_bytes,
                grace=grace,
                stop_event=stop_event,
            )
            if healthy:
                _mark_link_recovered(fallback_path)
            else:
                _report_dead_link(
                    start_log_path,
                    fallback_path,
                    reason=reason,
                    detail=detail,
                    seq=seq,
                    readback_bytes=readback_bytes,
                    grace=grace,
                    size_before=size_before,
                    size_after=size_after,
                )
        except Exception as error:  # 守护线程绝不许死：任何异常都吞掉
            logger.debug("日志链路守护心跳失败(已忽略): %s", error)
        if stop_event.wait(interval):
            break


def start_log_watchdog(
    start_log_path: Path,
    *,
    interval: float = 300.0,
    fallback_path: Path | None = None,
    grace: float = _WATCHDOG_GRACE_SECONDS,
    readback_bytes: int = _WATCHDOG_READBACK_BYTES,
) -> None:
    """启动"日志链路守护"daemon 线程（**幂等**：重复调用只会有 1 个线程）。

    为什么需要它（reports/199 §1）：服务用 ``start.bat`` 的
    ``2>>data\\logs\\start.log`` 把 stderr 重定向到文件，而 logging 对"写不进去"
    是**静默失败**的。2026-12-01 实测 Web 进程从 22:59:38 起 75 分钟、跨 150 次
    HTTP 请求一个字节都没写，``/api/health`` 却一直 200——故障完全无声。

    判据（**只看内容，不看文件大小**）：每 ``interval`` 秒打一行带单调
    ``seq`` + 时间戳的心跳，flush 后回读 ``start_log_path`` 末尾
    ``readback_bytes`` 字节找**本轮**标记，第一次没找到就等 ``grace`` 秒再读一次，
    **两次都找不到**才判定"stderr→文件"这条链路已死，装兜底 handler 并报警；
    之后哪一轮重新读到本轮标记，就摘掉兜底 handler、记一条
    ``[日志链路恢复] 已卸载兜底 handler``。

    参数：
    - ``start_log_path``：stderr 重定向目标（``data/logs/start.log``）；
    - ``interval``：心跳间隔秒数，默认 300（5 分钟）；
    - ``fallback_path``：兜底文件，默认与 ``start_log_path`` 同目录的
      ``app-fallback.log``；
    - ``grace``：两次回读之间的等待秒数，默认 1.0（``0`` = 只读一次）；
    - ``readback_bytes``：回读窗口字节数，默认 256 KB。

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
        try:
            wait = float(grace)
        except (TypeError, ValueError):
            wait = _WATCHDOG_GRACE_SECONDS
        if not wait >= 0:  # NaN / 负数回落到默认值；0 是合法的"只读一次"
            wait = _WATCHDOG_GRACE_SECONDS
        try:
            window = int(readback_bytes)
        except (TypeError, ValueError):
            window = _WATCHDOG_READBACK_BYTES
        if window <= 0:
            window = _WATCHDOG_READBACK_BYTES
        with _watchdog_lock:
            if _watchdog_thread is not None and _watchdog_thread.is_alive():
                return
            stop_event = threading.Event()
            thread = threading.Thread(
                target=_log_watchdog_loop,
                args=(target, period, fallback, stop_event),
                kwargs={"readback_bytes": window, "grace": wait},
                name=_WATCHDOG_THREAD_NAME,
                daemon=True,
            )
            _watchdog_thread = thread
            _watchdog_stop = stop_event
            thread.start()
        logger.info(
            "日志链路守护已启动：心跳每 %ss（回读末尾 %s KB 找本轮 seq 标记、宽限 %ss），"
            "失效时切换 %s",
            period, window // 1024, wait, fallback,
        )
    except Exception as error:  # 启动失败只降级，绝不影响主服务
        logger.debug("日志链路守护启动失败(已忽略): %s", error)


def _stop_log_watchdog(*, timeout: float = 5.0) -> None:
    """停掉守护线程并复位模块级状态（**测试专用**；生产里线程活到进程退出）。

    顺手摘掉守护线程装上的兜底 handler 并关闭句柄（走 ``_uninstall_fallback_handler``
    这唯一出口）：否则后续用例的日志会继续写进上一个 ``tmp_path``，Windows 上还会
    让临时目录删不掉。
    """
    global _watchdog_last_notice, _watchdog_stop, _watchdog_thread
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
    _uninstall_fallback_handler()
