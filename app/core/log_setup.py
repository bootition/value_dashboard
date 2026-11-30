"""日志治理：子进程日志的按大小轮转 + 已知第三方噪音抑制。

背景：``data/logs/auto-update-child.log`` 是自动更新子进程 stdout/stderr 的
重定向目标，父进程只能"打开文件交给 Popen"，写入全在子进程侧。实测 39 天
长到 108.9 MB / 142 万行，其中 41% 是价格类逐请求 INFO（见
``app/core/adapters/manager.py`` 的降级）。本模块只管两件事：轮转那个文件、
压掉已知噪音；不改任何业务口径。
"""

from __future__ import annotations

import logging
import warnings
from pathlib import Path
from typing import TextIO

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
