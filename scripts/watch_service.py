#!/usr/bin/env python3
"""外部服务守护：一次只读体检，回答"服务还活着吗 / 还在干活吗"。

## 为什么需要它（2026-12-01 / 12-02 事故）

- `reports/199` §1：12-01 22:59:38 起 Web 进程**彻底停止写日志**，75 分钟无人发现。
  应用内已装 `start_log_watchdog()`（每 5 分钟一行 `[heartbeat]`，见
  `app/core/log_setup.py`），但**应用自己死了就没人报**——守护必须外置。
- 2026-12-02：更新子进程 16:35:09 起跑，45 分钟+ 仍在跑；期间 `/api/health`
  返回 503。**"进程还在"≠"还在干活"**，所以既要看存活，也要看进展。

本脚本由 Windows 计划任务每 5 分钟拉起一次（见 `scripts/register_watchdog_task.ps1`
与 `docs/runbooks/service-watchdog.md`），**默认只报告不动作**。

## 边界（硬约束）

- 只读：只读日志文件（`mtime` + 尾部若干字节）、只打本机 `127.0.0.1` 的 health 接口、
  只读文件系统剩余空间；**绝不打开 `data/` 下的正式库**（更新子进程正在写它）。
- 写入仅限追加 `data/logs/watchdog.log`（一行一个 JSON，>5 MB 自截断），以及用
  同目录临时文件原子替换 `data/logs/watchdog-latest.json`（供 Web 读取最新事实）。
- 零依赖：只用标准库。

## 检查项（9 项，每项输出 OK/WARN/FAIL + 证据）

| 名称 | 判据 |
|---|---|
| `health` | `GET /api/health`；200=OK，**503=WARN（更新中/降级）**，连不上/超时=FAIL |
| `heartbeat` | `start.log`（链路断了则看兜底 `app-fallback.log`）最后一行 `[heartbeat]` 距今 > `--heartbeat-stale-min`=12 → FAIL |
| `fallback-log` | `data/logs/app-fallback.log` 存在 → WARN（stderr→文件链路死过一次）+ 末 5 行 + 心跳落点判读 |
| `update-cycle` | 最后一次"开始增量更新"晚于最后一次"增量更新完成"=运行中；已跑 > `--max-cycle-min`=240 → FAIL |
| `update-progress` | 运行中且子进程日志 `mtime` 距今 > `--progress-stale-min`=20 → FAIL（有进程没进展） |
| `child-stall` | 更新锁还在（`data/.value-dashboard.update.lock` 或 `data/.locks/db-write.lease.json`，且属主 PID 活着）**且** `auto-update-child.log` 的 `mtime` 距今 > `--child-stall-min`=25 → FAIL（子进程在跑但没有任何输出） |
| `disk` | `data/` 所在盘剩余 < `--min-free-gb`=10 → WARN |
| `process` | `--pid` 或 **GetExtendedTcpTable(ctypes)** 反查 8765 的 LISTENING 进程；不存在 → FAIL |
| `log-stall` | 两份日志（`start.log` / `app-fallback.log`）里**最新**的 `mtime` 距今 > `--log-stall-min`=15 → WARN |

退出码：无 FAIL → 0；有 FAIL → 1（计划任务/CI 直接看退出码，非 0 即需要人看一眼）。

## 用法

```bash
# 只报告（默认）——建议先手动跑这个看当前真实状态
python scripts/watch_service.py

# 机器可读（给将来的告警接入用）
python scripts/watch_service.py --json

# 只连不查日志（例如临时排查；不覆盖完整 latest 快照）
python scripts/watch_service.py --health-only

# 关掉 watchdog.log 追加（纯观察，不落任何文件）
python scripts/watch_service.py --no-write-log
```

`--fix`（默认关闭）：**只在 `health` FAIL（连不上）时**尝试用 `start.bat` 拉起服务，
并在 `watchdog.log` 里记 `action=restart`。503 不算 FAIL，因此**不会**在更新期间
被反复重启（这正是我们要的：更新期间读接口降级是已知行为）。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

STATUS_OK = "OK"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"

HEARTBEAT_MARK = "[heartbeat]"
UPDATE_START_MARK = "开始增量更新"
UPDATE_DONE_MARK = "增量更新完成"

#: `2026-12-02 17:20:42,059 [INFO] ...` —— 应用日志前缀（本地时间、毫秒可省）。
LOG_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:[.,]\d{1,6})?")
HEARTBEAT_PID_RE = re.compile(r"pid=(\d+)")

#: 倒读日志的块大小：12 MB 的历史日志也只读尾部所需的几块就行。
READ_CHUNK_BYTES = 256 * 1024
DEFAULT_WATCHDOG_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_WATCHDOG_LOG_KEEP_LINES = 1000
WATCHDOG_LATEST_SCHEMA_VERSION = 1
WATCHDOG_LATEST_SOURCE = "watch_service.py"
TAIL_SNIPPET_LINES = 5
SNIPPET_CHARS = 200

#: 更新写窗口的**文件级**证据（只读；绝不打开 `data/` 下的库文件）。
#: `.value-dashboard.update.lock` 是 `exclusive_update` 的单写者锁；
#: `.locks/db-write.lease.json` 是更新子进程/写会话登记的跨会话租约。
UPDATE_LOCK_FILENAME = ".value-dashboard.update.lock"
WRITE_LEASE_RELATIVE = Path(".locks") / "db-write.lease.json"


# --------------------------------------------------------------------------- #
# 结果模型
# --------------------------------------------------------------------------- #
@dataclass
class Check:
    """一项检查的结论：状态 + 一句话结论 + 让人能复核的证据。"""

    name: str
    status: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "evidence": self.evidence,
        }

    def render(self) -> str:
        return f"{self.status:<4}  {self.name:<16}  {self.message}"


@dataclass
class UpdateState:
    """`auto-update-child.log` 的最后一次更新周期（只由日志文本推断，不碰库）。"""

    log_exists: bool = False
    running: bool = False
    start_at: datetime | None = None
    start_line: str | None = None
    done_at: datetime | None = None
    done_line: str | None = None

    def to_evidence(self) -> dict[str, Any]:
        return {
            "log_exists": self.log_exists,
            "running": self.running,
            "start_at": format_dt(self.start_at),
            "done_at": format_dt(self.done_at),
        }


@dataclass
class Options:
    """一次检查的全部可调参数（CLI 直接映射，测试可整体替换）。"""

    health_url: str
    health_timeout: float
    heartbeat_log: Path
    fallback_log: Path
    update_log: Path
    watchdog_log: Path
    watchdog_latest: Path
    data_dir: Path
    restart_script: Path
    heartbeat_stale_min: float
    progress_stale_min: float
    child_stall_min: float
    max_cycle_min: float
    log_stall_min: float
    min_free_gb: float
    port: int
    pid: int | None
    apply_fix: bool
    write_log: bool
    emit_json: bool
    health_only: bool
    watchdog_log_max_bytes: int
    watchdog_log_keep_lines: int


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def format_dt(moment: datetime | None) -> str | None:
    return None if moment is None else moment.strftime("%Y-%m-%d %H:%M:%S")


def parse_log_timestamp(line: str) -> datetime | None:
    """取日志行行首的本地时间（不带时区，和应用日志同源口径）。"""
    match = LOG_TIMESTAMP_RE.match(line)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def minutes_since(moment: datetime, now: datetime) -> float:
    return (now - moment).total_seconds() / 60.0


def snippet(payload: Any) -> str:
    """证据短句：把接口返回/日志行压成一行，别把摘要刷屏。"""
    if payload is None:
        return ""
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    text = " ".join(text.split())
    if len(text) <= SNIPPET_CHARS:
        return text
    return text[:SNIPPET_CHARS] + "…"


def iter_reversed_lines(path: Path, *, chunk_bytes: int = READ_CHUNK_BYTES) -> Iterator[str]:
    """从文件末尾向前逐行产出（按块倒读，不把 12 MB 日志整读进内存）。"""
    position = path.stat().st_size
    carry = b""
    while position > 0:
        start = max(0, position - chunk_bytes)
        with path.open("rb") as handle:
            handle.seek(start)
            block = handle.read(position - start)
        position = start
        lines = (block + carry).split(b"\n")
        if position > 0:
            # 本块第一行可能是不完整的（开端在更早的块里），留到下一轮拼接。
            carry = lines[0]
            complete = lines[1:]
        else:
            carry = b""
            complete = lines
        for raw in reversed(complete):
            text = raw.decode("utf-8", "replace").rstrip("\r")
            if text:
                yield text


def tail_lines(path: Path, count: int) -> list[str]:
    """文件末尾的若干行（正序返回）；失败返回空列表。"""
    collected: list[str] = []
    try:
        for line in iter_reversed_lines(path):
            collected.append(line)
            if len(collected) >= count:
                break
    except OSError:
        return []
    collected.reverse()
    return collected


def scan_newest_first(
    path: Path,
    markers: Sequence[str],
    *,
    chunk_bytes: int = READ_CHUNK_BYTES,
) -> dict[str, tuple[int, str]]:
    """返回 `{marker: (距文件末尾的行序号, 命中行)}`，序号越小=越靠近 EOF=越新。

    只倒读尾部：日志 12 MB、心跳/更新标记都在末尾附近，没必要整文件正则。
    """
    found: dict[str, tuple[int, str]] = {}
    remaining = set(markers)
    if not path.is_file():
        return found
    try:
        for rank, line in enumerate(iter_reversed_lines(path, chunk_bytes=chunk_bytes)):
            if not remaining:
                break
            for marker in [item for item in remaining if item in line]:
                found[marker] = (rank, line)
                remaining.discard(marker)
    except OSError:
        return found
    return found


def read_update_state(path: Path) -> UpdateState:
    """最后一次"开始增量更新"是否还没有等到"增量更新完成"。"""
    state = UpdateState(log_exists=path.is_file())
    if not state.log_exists:
        return state
    matches = scan_newest_first(path, (UPDATE_START_MARK, UPDATE_DONE_MARK))
    start = matches.get(UPDATE_START_MARK)
    done = matches.get(UPDATE_DONE_MARK)
    if start is not None:
        state.start_line = start[1]
        state.start_at = parse_log_timestamp(start[1])
    if done is not None:
        state.done_line = done[1]
        state.done_at = parse_log_timestamp(done[1])
    # 序号更小 = 更靠近文件末尾 = 更晚发生。
    state.running = start is not None and (done is None or start[0] < done[0])
    return state


def existing_anchor(path: Path) -> Path:
    """找到最近的已存在祖先目录（磁盘剩余空间要按真实存在的路径取）。"""
    candidate = path
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    return candidate


# --------------------------------------------------------------------------- #
# 探针：HTTP / 进程 / 端口（测试里 monkeypatch 这几个函数，不真发请求）
# --------------------------------------------------------------------------- #
def probe_health(url: str, timeout: float) -> tuple[int | None, dict[str, Any], str]:
    """GET health 接口。

    返回 `(http_status, payload, error_text)`；`status is None` 表示**连不上**
    （拒绝连接/超时），`503` 之类是**服务活着但降级**，两者语义完全不同。
    走 `ProxyHandler({})`：本机探活绝不能被系统代理劫持到别处去。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read(4096)
    except urllib.error.HTTPError as error:  # 4xx/5xx：服务在，只是自报降级
        status = int(error.code)
        raw = b""
        with contextlib.suppress(OSError):
            raw = error.read(4096)
        with contextlib.suppress(OSError):
            error.close()
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as error:
        reason = getattr(error, "reason", error)
        return None, {}, f"{type(error).__name__}: {reason}"
    payload: dict[str, Any] = {}
    text = raw.decode("utf-8", "replace")
    with contextlib.suppress(json.JSONDecodeError):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            payload = parsed
    if not payload and text:
        payload = {"raw_body": snippet(text)}
    return status, payload, ""


#: Windows 上"别弹窗"的创建标志（2026-12-02，reports/201 §5）。
#:
#: 事故：本脚本由计划任务 `ValueDashboard-Watchdog` 每 5 分钟以 ``pythonw.exe``
#: 拉起，而内部 ``netstat`` / ``tasklist`` 的子进程**没有**抑制控制台——pythonw
#: 自身没有控制台，于是 Windows 给这两个子进程**新建一个 conhost**，用户屏幕上
#: 每 5 分钟闪一个黑框（实测 19:11:12 出现 ``conhost.exe parent=pythonw.exe``）。
#: 2026-12-02（reports/203）进一步把 netstat/tasklist 换成 ctypes 直查：
#: 在"默认终端 = Windows Terminal"的机器上，**任何**新控制台都会被 WT 开成
#: 一个可见窗口（CREATE_NO_WINDOW 也拦不住），只有零子进程才彻底干净。
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
HIDDEN_CREATIONFLAGS = _NO_WINDOW if os.name == "nt" else 0


def find_port_owner_pid(port: int) -> int | None:
    """反查监听该端口的 PID —— **纯 ctypes，绝不起子进程**。

    2026-12-02 事故（reports/203）：这里原来跑 `netstat -ano`。计划任务每 5 分钟
    以 `pythonw.exe` 拉起本脚本，而**本机默认终端应用是 Windows Terminal** ——
    子进程一旦需要新控制台，系统就把 Windows Terminal 拉起来开一个**可见的
    "Terminal" 窗口**。25ms 采样实录：`21:06:11 / 21:11:11 / 21:16:11`
    每 5 分钟一个新 `CASCADIA_HOSTING_WINDOW_CLASS title='Terminal'`，
    `PseudoConsoleWindow` 的属主正是 `pythonw.exe` —— 用户看到的就是它。
    改用 `GetExtendedTcpTable(TCP_TABLE_OWNER_PID_LISTENER)`：零进程、零控制台。
    """
    import ctypes
    from ctypes import wintypes

    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
    except OSError:
        return None
    af_inet, table_owner_pid_listener = 2, 3
    size = wintypes.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, af_inet, table_owner_pid_listener, 0)
    if not size.value:
        return None
    buf = ctypes.create_string_buffer(size.value)
    rc = iphlpapi.GetExtendedTcpTable(
        buf, ctypes.byref(size), False, af_inet, table_owner_pid_listener, 0
    )
    if rc != 0:
        return None

    class _Row(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0]
    if not count:
        return None
    rows = ctypes.cast(ctypes.byref(buf, 4), ctypes.POINTER(_Row * count)).contents
    for row in rows:
        # dwLocalPort 是网络字节序的低 16 位
        local_port = ((row.dwLocalPort & 0xFF) << 8) | ((row.dwLocalPort >> 8) & 0xFF)
        if local_port == port:
            return int(row.dwOwningPid)
    return None


def process_exists(pid: int) -> bool:
    """进程是否存活 —— **纯 ctypes，绝不起子进程**（原因同 find_port_owner_pid）。

    `tasklist` 会在"默认终端 = Windows Terminal"的机器上拉出一个可见的
    "Terminal" 窗口（reports/203 实测），所以改成 OpenProcess + GetExitCodeProcess。
    """
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _lock_owner_pid(path: Path) -> int | None:
    """从锁文件里读属主 `pid`（`key=value` 与 JSON 两种格式都认）；读不出 → None。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "pid" and value.strip().isdigit():
            return int(value.strip())
    with contextlib.suppress(json.JSONDecodeError, TypeError, ValueError):
        payload = json.loads(text)
        if isinstance(payload, dict):
            pid = int(payload.get("pid") or 0)
            if pid > 0:
                return pid
    return None


def _lock_is_live(path: Path) -> bool:
    """锁文件还在且属主还活着（等价于 app 侧的 `update_lock_active`）。

    `data/.locks/db-write.lease.json` 是更新子进程/写会话登记的租约，正常收尾会
    删掉；崩溃/被强杀时会残留到 TTL。只看"文件在不在"会把强杀后的两小时都判成
    卡死，所以这里按 PID 存活过滤；读不懂/空文件时宁报勿漏。
    """
    pid = _lock_owner_pid(path)
    if pid is None:
        return True
    return process_exists(pid)


def active_update_locks(options: Options) -> list[Path]:
    """当前**活着**的更新写窗口文件（只读；不打开任何库）。"""
    candidates = [
        options.data_dir / UPDATE_LOCK_FILENAME,
        options.data_dir / WRITE_LEASE_RELATIVE,
    ]
    return [path for path in candidates if path.is_file() and _lock_is_live(path)]


def check_health(options: Options) -> Check:
    status, payload, error = probe_health(options.health_url, options.health_timeout)
    evidence: dict[str, Any] = {
        "url": options.health_url,
        "timeout_s": options.health_timeout,
        "http_status": status,
    }
    if payload:
        evidence["payload"] = payload
    if status is None:
        evidence["error"] = error
        return Check("health", STATUS_FAIL, f"连不上（{error}），服务大概率已死", evidence)
    if status == 503:
        # 故意不算 FAIL：更新子进程持有 DuckDB 写锁时，读探针拿不到连接，
        # 接口只能降级返回 503——"更新中"是已知行为，不是服务死亡。
        return Check(
            "health",
            STATUS_WARN,
            f"HTTP 503 更新中/降级（已知行为，不算服务死亡）body={snippet(payload)}",
            evidence,
        )
    if 200 <= status < 300:
        body_status = payload.get("status")
        if body_status not in (None, "ok", "healthy"):
            return Check(
                "health",
                STATUS_WARN,
                f"HTTP {status} 但自报 status={body_status}，服务降级",
                evidence,
            )
        version = payload.get("version") or "?"
        build = payload.get("frontend_build") or "-"
        return Check(
            "health",
            STATUS_OK,
            f"HTTP {status} status={body_status or '?'} version={version} build={build}",
            evidence,
        )
    return Check("health", STATUS_FAIL, f"HTTP {status}：既不是 200 也不是 503", evidence)


def log_sinks(options: Options) -> list[Path]:
    """应用日志的真实落点：主日志 + （存在时的）兜底日志。

    2026-12-02 17:27 实测（本机、事故现场）："stderr→文件"链路断掉后，
    `start_log_watchdog()` 会给 root logger 挂上 `app-fallback.log`，
    **此后所有记录（包括 `[heartbeat]`）都只落到兜底文件**。
    只看 `start.log` 会让"进程活得好好的"被永久判 FAIL —— 那就是狼来了。
    """
    sinks = [options.heartbeat_log]
    if options.fallback_log.is_file():
        sinks.append(options.fallback_log)
    return sinks


def newest_heartbeat(options: Options) -> tuple[datetime, Path, str] | None:
    """两份日志里最新的一条 `[heartbeat]`，返回 `(时间, 文件, 行)`；没有则 None。"""
    newest: tuple[datetime, Path, str] | None = None
    for sink in log_sinks(options):
        found = scan_newest_first(sink, (HEARTBEAT_MARK,)).get(HEARTBEAT_MARK)
        if found is None:
            continue
        beat_at = parse_log_timestamp(found[1])
        if beat_at is not None and (newest is None or beat_at > newest[0]):
            newest = (beat_at, sink, found[1])
    return newest


def check_heartbeat(options: Options, now: datetime) -> Check:
    sinks = log_sinks(options)
    evidence: dict[str, Any] = {
        "sinks": [str(path) for path in sinks],
        "threshold_min": options.heartbeat_stale_min,
    }
    newest = newest_heartbeat(options)
    if newest is None:
        evidence["files"] = {path.name: path.is_file() for path in sinks}
        names = " / ".join(path.name for path in sinks)
        return Check(
            "heartbeat",
            STATUS_FAIL,
            f"{names} 里没有任何 {HEARTBEAT_MARK} 行：应用内日志守护没在跑",
            evidence,
        )
    beat_at, sink, line = newest
    age_min = minutes_since(beat_at, now)
    pid_match = HEARTBEAT_PID_RE.search(line)
    evidence.update(
        {
            "source": str(sink),
            "heartbeat_at": format_dt(beat_at),
            "age_min": round(age_min, 1),
            "pid": int(pid_match.group(1)) if pid_match else None,
        }
    )
    where = "" if sink == options.heartbeat_log else f"（来自 {sink.name}：主日志链路仍不可用）"
    if age_min > options.heartbeat_stale_min:
        return Check(
            "heartbeat",
            STATUS_FAIL,
            f"最后心跳 {age_min:.1f} 分钟前（阈值 {options.heartbeat_stale_min:g} 分钟）："
            f"应用内日志守护也停了{where}",
            evidence,
        )
    return Check(
        "heartbeat",
        STATUS_OK,
        f"最后心跳 {age_min:.1f} 分钟前（阈值 {options.heartbeat_stale_min:g} 分钟）"
        f"pid={evidence['pid']}{where}",
        evidence,
    )


def check_fallback_log(options: Options) -> Check:
    """兜底日志存在 = stderr→文件链路死过一次。

    存在本身只说明"死过"，不说明"还没恢复"（2026-12-02 17:27 本机实测：一次瞬时的
    字节数未增长就让应用永久装上了兜底 handler，而 start.log 之后仍在正常写）。
    所以这里顺手看一眼心跳落在哪份文件里，把 WARN 变成可行动的信息。
    """
    path = options.fallback_log
    evidence: dict[str, Any] = {"path": str(path)}
    if not path.is_file():
        return Check("fallback-log", STATUS_OK, f"不存在（健康状态）：{path.name}", evidence)
    evidence["size_bytes"] = path.stat().st_size
    evidence["tail"] = tail_lines(path, TAIL_SNIPPET_LINES)
    newest = newest_heartbeat(options)
    if newest is None:
        verdict = "且两份日志里都没有心跳"
    elif newest[1] == path:
        verdict = "且心跳已落到兜底文件：主日志链路仍不可用"
    else:
        verdict = f"但心跳仍在 {options.heartbeat_log.name}：主链路看起来已恢复（重启后该文件不再出现）"
    evidence["heartbeat_source"] = None if newest is None else str(newest[1])
    return Check(
        "fallback-log",
        STATUS_WARN,
        f"{path.name} 存在：stderr→文件链路死过一次，{verdict}；末 {len(evidence['tail'])} 行见证据",
        evidence,
    )


def _lock_pid(lock_path: Path) -> int | None:
    """从锁文件里读属主 PID（``key=value`` 格式，与 app.core.storage.update_lock 一致）。"""
    try:
        text = lock_path.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "pid":
            try:
                return int(value.strip())
            except ValueError:
                return None
    return None


def _lock_truth(options: Options) -> tuple[bool, int | None]:
    """更新锁是否真的被**活进程**持有 —— 这是"是否在跑"的唯一真相。

    2026-12-02 实测（本脚本自身的假红）：我手动跑的三轮更新把日志写到
    ``manual-update-*.log``，而 ``auto-update-child.log`` 里最后一轮
    （19:39:42 起）在停服务时被杀掉、**永远不会有"完成"那一行** —— 于是
    `update-cycle` 认为"已跑 33.5 分钟"，同一份报告里 `child-stall` 却写着
    "更新锁不存在"。日志文案会残缺（进程被强杀时来不及写收尾），**锁不会**。
    所以：所有"是否在运行"的判断都以锁为准，日志只用于判断"进展/耗时"。

    注意：这里**只 stat + 读 pid 文本 + 问进程是否存在**，绝不打开 DuckDB
    （更新期间打开会撞锁、还可能把只读句柄挂住）。
    """
    for name in (".value-dashboard.update.lock", ".duckdb.write.lock"):
        lock_path = options.data_dir / name
        if not lock_path.exists():
            continue
        pid = _lock_pid(lock_path)
        if pid is not None and process_exists(pid):
            return True, pid
    return False, None


def check_update_cycle(options: Options, now: datetime, state: UpdateState) -> Check:
    evidence = state.to_evidence()
    evidence["max_cycle_min"] = options.max_cycle_min
    if not state.log_exists:
        return Check(
            "update-cycle",
            STATUS_OK,
            f"没有更新日志（{options.update_log.name} 不存在），视为未运行",
            evidence,
        )
    if not state.running:
        if state.start_at is not None and state.done_at is not None:
            elapsed = (state.done_at - state.start_at).total_seconds() / 60.0
            evidence["last_cycle_min"] = round(elapsed, 1)
            return Check(
                "update-cycle",
                STATUS_OK,
                f"未运行；最近一次更新耗时 {elapsed:.1f} 分钟"
                f"（{format_dt(state.start_at)} → {format_dt(state.done_at)}）",
                evidence,
            )
        return Check("update-cycle", STATUS_OK, "未运行（日志里没有完整的更新周期记录）", evidence)
    locked, lock_pid = _lock_truth(options)
    evidence["lock_active"] = locked
    evidence["lock_pid"] = lock_pid
    if not locked:
        # 日志里有"开始"却没有"完成"，但**没有更新锁** → 那轮已经死了（被强杀/崩溃），
        # 不是"还在跑"。最多算一条可解释的 WARN（收尾行缺失）。
        elapsed_since_start = (
            minutes_since(state.start_at, now) if state.start_at is not None else None
        )
        evidence["unfinished_start_min"] = (
            None if elapsed_since_start is None else round(elapsed_since_start, 1)
        )
        return Check(
            "update-cycle",
            STATUS_WARN,
            "日志里有一轮没有收尾记录，但**更新锁不存在** → 视为已结束（被强杀/崩溃）"
            + (
                f"；该轮开始于 {elapsed_since_start:.1f} 分钟前"
                if elapsed_since_start is not None
                else ""
            ),
            evidence,
        )
    if state.start_at is None:
        return Check(
            "update-cycle",
            STATUS_FAIL,
            "更新锁存在，但日志里的开始时间解析不出来（日志行格式变了？）",
            evidence,
        )
    elapsed = minutes_since(state.start_at, now)
    evidence["running_min"] = round(elapsed, 1)
    if elapsed > options.max_cycle_min:
        return Check(
            "update-cycle",
            STATUS_FAIL,
            f"更新已跑 {elapsed:.1f} 分钟（阈值 {options.max_cycle_min:g} 分钟）：卡死/长跑",
            evidence,
        )
    return Check(
        "update-cycle",
        STATUS_OK,
        f"更新运行中，已跑 {elapsed:.1f} 分钟（阈值 {options.max_cycle_min:g} 分钟）",
        evidence,
    )


def check_update_progress(options: Options, now: datetime, state: UpdateState) -> Check:
    path = options.update_log
    evidence = state.to_evidence()
    evidence["path"] = str(path)
    evidence["threshold_min"] = options.progress_stale_min
    if not state.log_exists:
        return Check("update-progress", STATUS_OK, "无更新日志，跳过", evidence)
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError as error:
        evidence["error"] = str(error)
        return Check("update-progress", STATUS_WARN, f"读不到日志 mtime：{error}", evidence)
    age_min = minutes_since(mtime, now)
    evidence["log_mtime"] = format_dt(mtime)
    evidence["mtime_age_min"] = round(age_min, 1)
    # 是否在运行以**锁**为准（日志缺收尾行不代表还在跑，见 _lock_truth 的注释）。
    locked, _lock_pid = _lock_truth(options)
    evidence["lock_active"] = locked
    if not locked:
        return Check(
            "update-progress",
            STATUS_OK,
            "更新未在运行（无更新锁），跳过",
            evidence,
        )
    if age_min > options.progress_stale_min:
        return Check(
            "update-progress",
            STATUS_FAIL,
            f"更新运行中但日志已 {age_min:.1f} 分钟没动"
            f"（阈值 {options.progress_stale_min:g} 分钟）：有进程但没进展",
            evidence,
        )
    return Check(
        "update-progress",
        STATUS_OK,
        f"更新运行中，日志 {age_min:.1f} 分钟前刚动过"
        f"（阈值 {options.progress_stale_min:g} 分钟）",
        evidence,
    )


def check_child_stall(options: Options, now: datetime, state: UpdateState) -> Check:
    """第 6 项：更新锁还在 + 子进程日志 `mtime` 停更 → 子进程卡死。

    与 `update-progress` 的分工（2026-12-02 audit H1）：

    * `update-progress` 先按**日志文本**推断"开始之后有没有完成"，再叠 mtime；
      子进程的文案一改口径（或卡在还没写"开始"之前），判据就失效。
    * `child-stall` 只看两件硬事实——**更新锁还在**（`data/.value-dashboard.update.lock`
      或 `data/.locks/db-write.lease.json`，且属主 PID 活着）与 **`auto-update-child.log`
      的 mtime**；一行日志都不解析。这抓的正是"进程活着、锁在、但再也不输出"：
      45 分钟零进展、`process.wait()` 永不返回的现场。
    """
    path = options.update_log
    locks = active_update_locks(options)
    evidence: dict[str, Any] = {
        **state.to_evidence(),
        "path": str(path),
        "threshold_min": options.child_stall_min,
        "lock_candidates": [
            str(options.data_dir / UPDATE_LOCK_FILENAME),
            str(options.data_dir / WRITE_LEASE_RELATIVE),
        ],
        "active_locks": [str(lock) for lock in locks],
    }
    if not locks:
        return Check(
            "child-stall",
            STATUS_OK,
            "更新锁不存在（或属主已死），没有更新子进程在跑",
            evidence,
        )
    if not state.log_exists:
        return Check(
            "child-stall",
            STATUS_WARN,
            f"更新锁还在，但找不到子进程日志 {path.name}（无法判断是否卡死）",
            evidence,
        )
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError as error:
        evidence["error"] = str(error)
        return Check(
            "child-stall", STATUS_WARN, f"更新锁还在，但读不到子进程日志 mtime：{error}", evidence
        )
    age_min = minutes_since(mtime, now)
    evidence["log_mtime"] = format_dt(mtime)
    evidence["mtime_age_min"] = round(age_min, 1)
    if age_min > options.child_stall_min:
        return Check(
            "child-stall",
            STATUS_FAIL,
            f"更新子进程在跑但 {age_min:.1f} 分钟没有任何输出"
            f"（阈值 {options.child_stall_min:g} 分钟）：更新锁还在 + 日志 mtime 停更，"
            "疑似卡死（process.wait() 有 2.5h 上限，到点会被强杀）",
            evidence,
        )
    return Check(
        "child-stall",
        STATUS_OK,
        f"更新子进程在跑，日志 {age_min:.1f} 分钟前刚有输出"
        f"（阈值 {options.child_stall_min:g} 分钟）",
        evidence,
    )


def check_disk(options: Options) -> Check:
    anchor = existing_anchor(options.data_dir)
    try:
        usage = shutil.disk_usage(anchor)
    except OSError as error:
        return Check(
            "disk",
            STATUS_WARN,
            f"读不到磁盘剩余空间（{error}）",
            {"anchor": str(anchor), "error": str(error)},
        )
    free_gb = usage.free / 1024**3
    evidence = {
        "anchor": str(anchor),
        "free_gb": round(free_gb, 1),
        "total_gb": round(usage.total / 1024**3, 1),
        "threshold_gb": options.min_free_gb,
    }
    if free_gb < options.min_free_gb:
        return Check(
            "disk",
            STATUS_WARN,
            f"剩余 {free_gb:.1f} GB < 阈值 {options.min_free_gb:g} GB：磁盘将满",
            evidence,
        )
    return Check("disk", STATUS_OK, f"剩余 {free_gb:.1f} GB（阈值 {options.min_free_gb:g} GB）", evidence)


def check_process(options: Options) -> Check:
    evidence: dict[str, Any] = {"pid_arg": options.pid, "port": options.port}
    pid = options.pid
    if pid is None:
        pid = find_port_owner_pid(options.port)
        evidence["port_owner_pid"] = pid
        if pid is None:
            return Check(
                "process",
                STATUS_FAIL,
                f"端口 {options.port} 没有 LISTENING 进程：Web 服务不存在",
                evidence,
            )
    evidence["pid"] = pid
    if not process_exists(pid):
        return Check("process", STATUS_FAIL, f"PID {pid} 不存在：Web 进程已死", evidence)
    source = "端口反查" if options.pid is None else "--pid 指定"
    return Check("process", STATUS_OK, f"Web 进程存在 pid={pid}（{source}）", evidence)


def check_log_stall(options: Options, now: datetime) -> Check:
    """第 9 项：日志本身停摆的旁证。

    心跳检查看的是"心跳行的时间戳"，它一旦过期就已经 FAIL；本项看的是
    **日志文件还写不写**（取主日志与兜底日志里最新的那份），用来覆盖
    "还没装心跳的旧构建"以及"日志链路整条死掉"。刻意只给 WARN：同一个事件
    不要被算两次 FAIL（FAIL 留给 heartbeat）。
    """
    sinks = log_sinks(options)
    observed: dict[str, str] = {}
    newest: tuple[datetime, Path] | None = None
    for sink in sinks:
        try:
            mtime = datetime.fromtimestamp(sink.stat().st_mtime)
        except OSError:
            observed[sink.name] = "缺失"
            continue
        observed[sink.name] = format_dt(mtime)
        if newest is None or mtime > newest[0]:
            newest = (mtime, sink)
    evidence: dict[str, Any] = {"mtime": observed, "threshold_min": options.log_stall_min}
    if newest is None:
        return Check("log-stall", STATUS_WARN, f"日志都不存在（{', '.join(observed)}）", evidence)
    age_min = minutes_since(newest[0], now)
    evidence["newest_source"] = str(newest[1])
    evidence["mtime_age_min"] = round(age_min, 1)
    if age_min > options.log_stall_min:
        return Check(
            "log-stall",
            STATUS_WARN,
            f"{newest[1].name} 已 {age_min:.1f} 分钟没有写入"
            f"（阈值 {options.log_stall_min:g} 分钟）：日志可能停摆",
            evidence,
        )
    return Check(
        "log-stall",
        STATUS_OK,
        f"{newest[1].name} {age_min:.1f} 分钟前有写入（阈值 {options.log_stall_min:g} 分钟）",
        evidence,
    )


def run_checks(options: Options, now: datetime | None = None) -> list[Check]:
    """跑全部 9 项检查（顺序与文档表格一致）。"""
    moment = now or datetime.now()
    if options.health_only:
        return [check_health(options)]
    state = read_update_state(options.update_log)
    return [
        check_health(options),
        check_heartbeat(options, moment),
        check_fallback_log(options),
        check_update_cycle(options, moment, state),
        check_update_progress(options, moment, state),
        check_child_stall(options, moment, state),
        check_disk(options),
        check_process(options),
        check_log_stall(options, moment),
    ]


# --------------------------------------------------------------------------- #
# 自救（--fix）：只在 health FAIL（连不上）时重启，默认关闭
# --------------------------------------------------------------------------- #
def restart_service(options: Options) -> tuple[bool, str]:
    """用 `start.bat` 拉起服务（**detached**，本脚本不等它）。

    `start.bat` 自己会先探一次 health：服务已在时它只开浏览器，所以这里即使
    误触发也不会起第二个实例。
    """
    script = options.restart_script
    if not script.is_file():
        return False, f"重启脚本不存在: {script}"
    # 2026-12-02（reports/201 §5）：原来是 CREATE_NEW_CONSOLE —— 那是**故意**
    # 弹一个控制台窗口，配上每 5 分钟一次的计划任务，等于定时骚扰用户。
    # 现在用 CREATE_NO_WINDOW：照样 detached 拉起 start.bat，但不产生可见窗口。
    creationflags = HIDDEN_CREATIONFLAGS
    try:
        process = subprocess.Popen(  # noqa: S603 - 路径来自本仓库，参数固定
            [str(script)],
            cwd=str(script.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, f"{type(error).__name__}: {error}"
    return True, f"pid={process.pid}（已拉起 {script.name}，不等它就绪）"


def apply_fix(options: Options, checks: Sequence[Check]) -> tuple[str | None, str]:
    """按约定只处理"health FAIL（连不上）"这一种情况。"""
    health = next((item for item in checks if item.name == "health"), None)
    if health is None or health.status != STATUS_FAIL:
        return None, ""
    ok, detail = restart_service(options)
    return ("restart" if ok else "restart-failed"), detail


# --------------------------------------------------------------------------- #
# 输出 + watchdog.log
# --------------------------------------------------------------------------- #
def summarize(checks: Sequence[Check]) -> dict[str, int]:
    return {
        "ok": sum(1 for item in checks if item.status == STATUS_OK),
        "warn": sum(1 for item in checks if item.status == STATUS_WARN),
        "fail": sum(1 for item in checks if item.status == STATUS_FAIL),
        "total": len(checks),
    }


def build_entry(
    checks: Sequence[Check],
    now: datetime,
    *,
    action: str | None,
    detail: str,
) -> dict[str, Any]:
    return {
        "ts": format_dt(now),
        "action": action,
        "detail": detail or None,
        "summary": summarize(checks),
        "checks": {item.name: item.status for item in checks},
        "messages": {item.name: item.message for item in checks},
    }


def truncate_watchdog_log(path: Path, max_bytes: int, keep_lines: int) -> bool:
    """`watchdog.log` 超过 `max_bytes` 时自我截断，只留最后 `keep_lines` 行。"""
    try:
        if path.stat().st_size <= max_bytes:
            return False
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    kept = lines[-keep_lines:] if keep_lines > 0 else []
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        return False
    return True


def append_watchdog_log(
    options: Options,
    entry: dict[str, Any],
) -> tuple[bool, str]:
    """追加一行 JSON；顺手按体量自截断。返回 `(是否写入, 说明)`。"""
    path = options.watchdog_log
    if not options.write_log:
        return False, "已用 --no-write-log 关闭"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as error:
        return False, f"写入失败: {error}"
    truncated = truncate_watchdog_log(
        path, options.watchdog_log_max_bytes, options.watchdog_log_keep_lines
    )
    return True, f"已追加（截断={'是' if truncated else '否'}）"


def build_latest_report(
    checks: Sequence[Check], now: datetime, *, action: str | None
) -> dict[str, Any]:
    """供 Web 消费的扁平契约；WARN 也是必须可见的 degraded，不能藏进 OK 计数。"""
    issues = [item.to_dict() for item in checks if item.status in (STATUS_WARN, STATUS_FAIL)]
    return {
        "schema_version": WATCHDOG_LATEST_SCHEMA_VERSION,
        "check_at": format_dt(now),
        "health": "degraded" if issues else "healthy",
        "issues": issues,
        "action": action,
        "source": WATCHDOG_LATEST_SOURCE,
    }


def write_latest_report(
    options: Options, checks: Sequence[Check], now: datetime, *, action: str | None
) -> tuple[bool, str]:
    """原子替换最新事实；失败保留上一份并明确报错，由调用方 fail-closed。"""
    if not options.write_log:
        return True, "已用 --no-write-log 关闭"
    if options.health_only:
        return True, "--health-only 是局部排查，不覆盖完整值守快照"
    path = options.watchdog_latest
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f"{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(
                build_latest_report(checks, now, action=action),
                handle,
                ensure_ascii=False,
                indent=2,
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except (OSError, TypeError, ValueError) as error:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        return False, f"{path} 写入失败: {type(error).__name__}: {error}"
    return True, f"已原子替换 {path}"


def render_report(
    options: Options,
    checks: Sequence[Check],
    now: datetime,
    *,
    action: str | None,
    detail: str,
    log_note: str,
    latest_note: str,
    persistence_errors: Sequence[str] = (),
) -> str:
    summary = summarize(checks)
    exit_code = 1 if summary["fail"] or persistence_errors else 0
    if options.emit_json:
        payload = {
            "timestamp": format_dt(now),
            "health_url": options.health_url,
            "checks": [item.to_dict() for item in checks],
            "summary": summary,
            "exit_code": exit_code,
            "action": action,
            "action_detail": detail or None,
            "watchdog_log": None if not options.write_log else str(options.watchdog_log),
            "watchdog_latest": None if not options.write_log else str(options.watchdog_latest),
            "persistence_errors": list(persistence_errors),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
    lines = [f"# watch_service {format_dt(now)}  {options.health_url}"]
    lines.extend(item.render() for item in checks)
    if action is not None:
        lines.append(f"FIX   action={action}  {detail}")
    lines.append(f"note: watchdog.log {log_note}")
    lines.append(f"note: watchdog-latest.json {latest_note}")
    lines.extend(f"FAIL   persistence    {error}" for error in persistence_errors)
    lines.append(
        f"SUMMARY: ok={summary['ok']} warn={summary['warn']} fail={summary['fail']}"
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watch_service.py",
        description=(
            "外部服务守护（单次只读体检）：每 5 分钟由计划任务拉起一次，"
            "默认只报告不动作。\n"
            "无 FAIL 且报告写入成功退出码 0；有 FAIL 或报告写入失败退出码 1。"
        ),
        epilog=(
            "示例：\n"
            "  python scripts/watch_service.py              # 只报告\n"
            "  python scripts/watch_service.py --json       # 机器可读\n"
            "  python scripts/watch_service.py --health-only\n"
            "  python scripts/watch_service.py --no-write-log\n"
            "  python scripts/watch_service.py --fix        # 仅在 health FAIL 时重启用\n"
            "\n"
            "阈值都可覆盖，例如排查长更新：--max-cycle-min 600 --progress-stale-min 30 "
            "--child-stall-min 40"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--health-url",
        default="http://127.0.0.1:8765/api/health",
        help="health 接口地址（默认: %(default)s）",
    )
    parser.add_argument(
        "--health-timeout",
        type=float,
        default=10.0,
        help="health 请求超时秒数（默认: %(default)s）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="数据根目录，日志默认为 <data-dir>/logs（默认: 仓库 ./data）",
    )
    parser.add_argument("--heartbeat-log", default=None, help="主日志（默认: <data-dir>/logs/start.log）")
    parser.add_argument(
        "--fallback-log", default=None, help="兜底日志（默认: <data-dir>/logs/app-fallback.log）"
    )
    parser.add_argument(
        "--update-log", default=None, help="更新子进程日志（默认: <data-dir>/logs/auto-update-child.log）"
    )
    parser.add_argument(
        "--watchdog-log", default=None, help="本脚本的追加日志（默认: <data-dir>/logs/watchdog.log）"
    )
    parser.add_argument("--restart-script", default=None, help="--fix 用的启动脚本（默认: 仓库 start.bat）")
    parser.add_argument(
        "--heartbeat-stale-min",
        type=float,
        default=12.0,
        help="心跳过期阈值，分钟（默认: %(default)s；心跳每 5 分钟一行）",
    )
    parser.add_argument(
        "--progress-stale-min",
        type=float,
        default=20.0,
        help="更新中日志停更阈值，分钟（默认: %(default)s）",
    )
    parser.add_argument(
        "--child-stall-min",
        type=float,
        default=25.0,
        help="更新锁还在但子进程日志 mtime 停更的 FAIL 阈值，分钟（默认: %(default)s）",
    )
    parser.add_argument(
        "--max-cycle-min",
        type=float,
        default=240.0,
        help="单次更新最长允许时长，分钟（默认: %(default)s）",
    )
    parser.add_argument(
        "--log-stall-min",
        type=float,
        default=15.0,
        help="start.log 自身无写入的 WARN 阈值，分钟（默认: %(default)s）",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=10.0,
        help="data 盘剩余空间下限 GB（默认: %(default)s）",
    )
    parser.add_argument("--port", type=int, default=8765, help="反查 PID 的端口（默认: %(default)s）")
    parser.add_argument("--pid", type=int, default=None, help="直接指定 Web 进程 PID（跳过端口反查）")
    parser.add_argument(
        "--json", action="store_true", dest="emit_json", help="输出结构化 JSON（供告警接入）"
    )
    parser.add_argument(
        "--health-only",
        action="store_true",
        help="只跑 health 一项（临时排查用；不覆盖完整 watchdog-latest.json）",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        dest="apply_fix",
        help="仅在 health FAIL（连不上）时用 start.bat 重启；503 不触发（默认关闭）",
    )
    parser.add_argument(
        "--no-write-log",
        action="store_true",
        help="不追加 watchdog.log，也不写 watchdog-latest.json（纯观察）",
    )
    parser.add_argument(
        "--watchdog-log-max-bytes",
        type=int,
        default=DEFAULT_WATCHDOG_LOG_MAX_BYTES,
        help="watchdog.log 自截断阈值字节（默认: %(default)s，即 5 MB）",
    )
    parser.add_argument(
        "--watchdog-log-keep-lines",
        type=int,
        default=DEFAULT_WATCHDOG_LOG_KEEP_LINES,
        help="自截断后保留的行数（默认: %(default)s）",
    )
    return parser


def build_options(namespace: argparse.Namespace) -> Options:
    data_dir = Path(namespace.data_dir).expanduser() if namespace.data_dir else REPO_ROOT / "data"
    logs_dir = data_dir / "logs"
    latest_override = os.environ.get("VD_WATCHDOG_LATEST_PATH")

    def pick(value: str | None, fallback: Path) -> Path:
        return Path(value).expanduser() if value else fallback

    return Options(
        health_url=namespace.health_url,
        health_timeout=namespace.health_timeout,
        heartbeat_log=pick(namespace.heartbeat_log, logs_dir / "start.log"),
        fallback_log=pick(namespace.fallback_log, logs_dir / "app-fallback.log"),
        update_log=pick(namespace.update_log, logs_dir / "auto-update-child.log"),
        watchdog_log=pick(namespace.watchdog_log, logs_dir / "watchdog.log"),
        watchdog_latest=pick(latest_override, logs_dir / "watchdog-latest.json"),
        data_dir=data_dir,
        restart_script=pick(namespace.restart_script, REPO_ROOT / "start.bat"),
        heartbeat_stale_min=namespace.heartbeat_stale_min,
        progress_stale_min=namespace.progress_stale_min,
        child_stall_min=namespace.child_stall_min,
        max_cycle_min=namespace.max_cycle_min,
        log_stall_min=namespace.log_stall_min,
        min_free_gb=namespace.min_free_gb,
        port=namespace.port,
        pid=namespace.pid,
        apply_fix=namespace.apply_fix,
        write_log=not namespace.no_write_log,
        emit_json=namespace.emit_json,
        health_only=namespace.health_only,
        watchdog_log_max_bytes=namespace.watchdog_log_max_bytes,
        watchdog_log_keep_lines=namespace.watchdog_log_keep_lines,
    )


def reconfigure_stdio() -> None:
    """输出编码兜底，避免 GBK 控制台把中文摘要砸成 `UnicodeEncodeError`。

    - 交互控制台：保持系统代码页（GBK 控制台灌 UTF-8 会花屏），只把错误改成 replace；
    - 管道/重定向（计划任务、CI、别的程序读）：改 UTF-8，下游按 UTF-8 读才不会乱码；
    - 用户显式设了 `PYTHONIOENCODING` 就完全听他的。
    """
    explicit = bool(os.environ.get("PYTHONIOENCODING"))
    for stream in (sys.stdout, sys.stderr):
        is_tty = False
        with contextlib.suppress(AttributeError, OSError, ValueError):
            is_tty = bool(stream.isatty())
        encoding = None if (explicit or is_tty) else "utf-8"
        with contextlib.suppress(AttributeError, OSError, ValueError):
            stream.reconfigure(encoding=encoding, errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    reconfigure_stdio()
    options = build_options(build_parser().parse_args(argv))
    now = datetime.now()
    checks = run_checks(options, now=now)
    action, detail = apply_fix(options, checks) if options.apply_fix else (None, "")
    entry = build_entry(checks, now, action=action, detail=detail)
    latest_written, latest_note = write_latest_report(options, checks, now, action=action)
    if not latest_written:
        entry["latest_report_error"] = latest_note
    written, log_note = append_watchdog_log(options, entry)
    persistence_errors: list[str] = []
    if options.write_log and not written:
        log_note = f"写入失败（{log_note}）"
        persistence_errors.append(f"watchdog.log {log_note}")
    if not latest_written:
        persistence_errors.append(f"watchdog-latest.json {latest_note}")
    report = render_report(
        options,
        checks,
        now,
        action=action,
        detail=detail,
        log_note=log_note,
        latest_note=latest_note,
        persistence_errors=persistence_errors,
    )
    print(report)
    for error in persistence_errors:
        print(f"FAIL   persistence    {error}", file=sys.stderr)
    return 1 if summarize(checks)["fail"] or persistence_errors else 0


if __name__ == "__main__":
    sys.exit(main())
