"""临时目录卫生：把"跑测试会留下临时根"这件事变成**可自动回收**的。

## 为什么需要这个模块（2026-11-20 事故）

`reports/149` 记录：`%TEMP%` 一度涨到 **107 GB**，直接导致全量回归出现 50 个
`OSError: [Errno 28] No space left on device` —— 看起来像"代码塌了"，实际是磁盘满了。

来源**不是项目代码**，是**跑测试/探针的人（含 AI agent）手搓的运行根**：
```bash
RUN="$(mktemp -d)/vd-xxx" && ... pytest --basetemp="$RUN/tmp"     # 跑完不删
```
19 小时累积 **455 个 `tmp.*` 目录 / 74 GB**。项目自己造的三类临时目录
（`vd-s1-*` / `vd-restore-*` / `vd-cold-measure-*`）都有主、都有人清，
**手搓的没有主、没人清**。

## 三条设计原则

1. **有主才回收**：新建的 scratch 根一律带**拥有者标记文件**（`.vd-scratch-owner`）
   和固定前缀（`vd-scoped-`）。清扫只认"带标记的"或"我们的前缀"，**绝不**按
   "`%TEMP%` 里所有旧目录"乱删 —— 那会删到别的程序的缓存。
2. **活着的不动**：正在跑的运行根会写 `.vd-active`；清扫跳过它。
   另外按 mtime 再兜一层（`older_than_minutes`）。
3. **跑完必删**：`scoped_pytest` 用 `try/finally` 保证 —— 成功、失败、抛异常、
   Ctrl-C 都会删。**不依赖使用者记得。**

## 2026-12-16（task-262）补强

- 活性标记写 `pid=` / `updated=`；清扫用**只读 PID 查询**（WinAPI OpenProcess，绝不
  `os.kill`）核验。标记缺失/格式未知/查询失败一律保守当作 active；PID 已证实不存在才
  允许按旧 age 回收；marker mtime/updated 仍在 grace 内（含 future 时间戳）仍保护。
- 删除只用 `_force_rmtree` 这一份严格实现：失败/目录仍存在/链接拒绝都记 `cleanup_failed`，
  `prune` 抛 `CleanupFailedError`（带 failures/removed），调用方必须把非零/异常暴露出去。
- 只接受 `temp_root` 的真实直系子目录；root/祖先/候选的 symlink/junction/reparse 一律拒绝；
  删除前重新校验形状与归属，`_force_rmtree` 递归不跟随链接（junction 只删链接本身）。
- `older_than_minutes` / `active_grace_seconds` 必须有限且非负；NaN/inf/负数直接报错。

## 2026-12-16（task-264）续修：竞态隔离、legacy 精确模式、PID 上界与 ACTIVE 顺序

- 递归删除改为**同父隔离**：每层目录/文件/链接先 `os.replace` 到同父随机名，再核对
  device/inode/类型/非重解析，确认后才枚举/删除；枚举前后都复核目录身份，逐项删除前
  重新枚举并拒绝新/未知子项、身份变化或类型意外。失败时把隔离项回滚回原路径并记
  `cleanup_failed`；交换进来的 junction 只移动链接本身，绝不跟随到 victim。
- `--include-legacy` 只认**有界完整匹配**的历史命名模式（`LEGACY_NAME_PATTERNS`），
  不再用宽 `startswith`；`vd-random-foreign` / `vd-payment-cache` / `vd-LegacyApp-data` /
  `vd-MyApp-cache` 等 foreign 无主目录即使开 legacy 也保留。
- PID 一律按 Windows DWORD 校验：int-not-bool 且 `1 <= pid < 2**32`；越界/非 ASCII/
  格式未知的 `.vd-active` 保守当 active。死亡证明必须同时满足“只读 OpenProcess 报
  ERROR_INVALID_PARAMETER”+ 独立只读进程枚举（`K32EnumProcesses`）确认不在表中。
- `scoped_pytest` 不再在二次校验前单独 unlink `.vd-active`；先完成两次归属/身份校验，
  再用 `expected_removal(...)` 把校验到的身份交给同一份隔离删除实现，整棵安全删除时
  才带走活性标记。

## 用法

```bash
# 清理（默认 dry-run，只报不删）
uv run --locked python scripts/temp_hygiene.py --older-than-minutes 60
# 真删
uv run --locked python scripts/temp_hygiene.py --older-than-minutes 60 --execute
# 连历史上手搓的 vd-*/tmp.* 一起（危险档，需显式开关）
uv run --locked python scripts/temp_hygiene.py --older-than-minutes 360 --include-legacy --execute
```
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import math
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

#: 新工具创建的 scratch 根前缀（有主）。
SCRATCH_PREFIXES = ("vd-scoped-", "vd-run-")

#: 拥有者标记 + 活性标记（文件名固定，别改，历史清理脚本认它）。
OWNER_MARKER = ".vd-scratch-owner"
ACTIVE_MARKER = ".vd-active"

#: 历史上"手搓"的运行根命名（`reports/149` 与 task-263 复核报告实测出现过的）。
#: 这些**没有标记**，只有名字线索 —— 只在显式 `--include-legacy` 时才碰。
#: 2026-12-16（task-264）：不再用宽 `startswith`；每个模式都完整锚定、有界，
#: 并且像 `vd-r3` / `vd-L1b` / `vd-M3b` 这样必须带版本数字，避免误伤同前缀的 foreign
#: 目录（`vd-random-foreign` / `vd-payment-cache` / `vd-LegacyApp-data` / `vd-MyApp-cache`）。
LEGACY_NAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"vd-r[0-9]{1,3}[a-z]?(?:-[A-Za-z0-9_.]{1,40})?"),  # vd-r3 / vd-r4b / vd-r3-old
    re.compile(r"vd-L[0-9]{1,3}[a-z]?(?:-[A-Za-z0-9_.]{1,40})?"),  # vd-L1b / vd-L4b-old
    re.compile(r"vd-M[0-9]{1,3}[a-z]?(?:-[A-Za-z0-9_.]{1,40})?"),  # vd-M1 / vd-M3b
    re.compile(r"vd-final[0-9]{0,2}"),  # vd-final / vd-final2
    re.compile(r"vd-p[0-9a-z]{4,16}-[0-9]{1,12}"),  # vd-p0789k-1794887393
    re.compile(r"vd-mut-[a-z0-9_]{4,24}"),  # vd-mut-kzvrpzrg
    re.compile(r"vd-big[0-9]{1,2}"),  # vd-big4
    re.compile(r"vd-epoch[0-9]{1,2}"),  # vd-epoch2
    re.compile(r"vd-smoke[0-9]{0,2}"),
    re.compile(r"vd-msmoke[0-9]{0,2}"),
    re.compile(r"vd-cutoff[0-9]{0,2}"),
    re.compile(r"vd-recheck[0-9]{0,2}"),
    re.compile(r"vd-probe(?:[0-9]{1,4}-[a-z0-9_]{4,24})?"),  # vd-probe / vd-probe259-<rand>
    re.compile(r"vd-t4[0-9]{0,2}"),
    re.compile(r"vd_audit[0-9]{0,2}"),
    re.compile(r"vdbatch-[0-9]{1,16}"),
    re.compile(r"t4cost[0-9]{0,2}"),
    re.compile(r"fxsplit[0-9]{0,2}"),
)

#: `%TEMP%` 里"可能是我们造的、但名字被系统随机化"的那一类。
#: 只在 `--include-tmp` 时碰（Python 的 `tempfile.mkdtemp()` 默认就是 `tmp*`）。
TMP_PREFIX = "tmp."

#: 默认值（暴露给测试/调用方，必须有限且非负；见 `_validate_nonnegative_finite`）。
DEFAULT_OLDER_THAN_MINUTES = 60.0
DEFAULT_ACTIVE_GRACE_SECONDS = 600.0

_MAX_ACTIVE_MARKER_BYTES = 4096
_MAX_OWNER_MARKER_BYTES = 65536
_ACTIVE_KEYS = frozenset({"pid", "updated", "token", "owner", "created"})
_OWNER_TOKEN_KEYS = frozenset({"owner", "pid", "token", "created"})
_MAX_WINDOWS_PID_EXCLUSIVE = 2 ** 32
_ASCII_PID_RE = re.compile(r"[0-9]{1,10}")
_QUARANTINE_PREFIX = ".vd-quarantine-"


class UnsafeTempRootError(ValueError):
    """临时根或其祖先含链接/重解析点或不是目录：拒绝扫描/删除（fail closed）。"""


class UnsafePathError(OSError):
    """待删候选不再是临时根的真实直系目录（链接/非目录/归属变化）：拒绝删除。"""


class TreeChangedError(UnsafePathError):
    """受保护删除期间身份/类型/子项发生变化：victim 必须保留，且绝不按已删除计。"""

    #: prune / scoped_pytest 见到此标记时，即使原路径暂缺也不得报告“已删除/已不存在”。
    removal_unverified = True


class InvalidParameterError(ValueError):
    """清理参数非法（NaN/inf/负数等）：拒绝执行，避免静默按错误阈值删除。"""


@dataclass(frozen=True)
class Candidate:
    path: Path
    size_bytes: int
    age_seconds: float
    reason: str  # owned / legacy / tmp-pattern
    #: 扫描时记录的 device/inode；删除前必须仍然一致（防 scan→delete 间替换）。
    #: 手工构造的 Candidate 可留空（向后兼容），此时由删除前校验捕获身份。
    dev: int | None = None
    ino: int | None = None
    #: 扫描时捕获的整棵子树身份清单（相对路径/类型/device/inode）。
    #: 删除前必须与预隔离清单一致。None 表示扫描清单不可得（或手工构造）：只可用于
    #: dry-run/只读盘点；prune(dry_run=False)/_assert_deletable_candidate 会 fail-closed
    #: 拒绝执行删除，绝不接受 revalidation 清单作基线。
    manifest: tuple[_ManifestEntry, ...] | None = None

    @property
    def age_minutes(self) -> float:
        return self.age_seconds / 60.0


@dataclass(frozen=True)
class CleanupFailure:
    path: Path
    reason: str


class CleanupFailedError(RuntimeError):
    """清理失败：`removed` 只含实际删除的条目；错误/仍存在/拒绝删除都在 `failures`。"""

    def __init__(
        self,
        failures: list[CleanupFailure] | tuple[CleanupFailure, ...],
        removed: list[Candidate] | None = None,
    ) -> None:
        self.failures = tuple(failures)
        self.removed = list(removed or ())
        names = "；".join(f"{f.path.name}（{f.reason}）" for f in self.failures[:5])
        more = "" if len(self.failures) <= 5 else f" 等共 {len(self.failures)} 个"
        super().__init__(f"cleanup_failed: {len(self.failures)} 个目录清理失败：{names}{more}")


def _validate_nonnegative_finite(value: float, *, name: str) -> float:
    """参数必须是有限且非负的实数；NaN/inf/负数直接报错（fail closed）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidParameterError(f"{name} 必须是有限非负数，收到 {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise InvalidParameterError(f"{name} 必须是有限非负数，收到 {value!r}")
    return number


def temp_root(temp_dir: str | Path | None = None) -> Path:
    """`%TEMP%`（或显式目录）。"""
    return Path(temp_dir) if temp_dir is not None else Path(tempfile.gettempdir())


def _normalised_temp_root(temp_dir: str | Path | None = None) -> Path:
    return Path(os.path.abspath(os.fspath(temp_root(temp_dir))))


def _stat_is_link_like(info: os.stat_result) -> bool:
    """True for symlink / junction / reparsed entry (never follows the link)."""
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _path_is_link_like(path: Path) -> bool:
    """Unreadable shape is treated as link-like (conservative)."""
    try:
        info = os.lstat(path)
    except OSError:
        return True
    return _stat_is_link_like(info)


def _validate_temp_root(root: Path) -> None:
    """Reject root/ancestor symlinks, junctions, reparse points, and non-dirs."""
    current = root
    while True:
        if os.path.lexists(current):
            try:
                info = os.lstat(current)
            except OSError as error:
                raise UnsafeTempRootError(f"无法读取临时根路径成分 {current}: {error}") from error
            if _stat_is_link_like(info):
                raise UnsafeTempRootError(
                    f"临时根或祖先包含链接/重解析点，拒绝扫描/删除: {current}"
                )
            if not stat.S_ISDIR(info.st_mode):
                raise UnsafeTempRootError(f"临时根路径成分不是目录: {current}")
        parent = current.parent
        if parent == current:
            break
        current = parent


def _validated_root(temp_dir: str | Path | None = None) -> Path:
    root = _normalised_temp_root(temp_dir)
    _validate_temp_root(root)
    return root


def _is_direct_child(root: Path, path: Path) -> bool:
    """Only an actual single-component child of the validated root is accepted."""
    name = path.name
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        return False
    return path.parent == root


def _tree_size(path: Path) -> int:
    """Size of real files only; never follows symlinks/junctions."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            current_info = os.lstat(current)
        except OSError:
            continue
        if _stat_is_link_like(current_info) or not stat.S_ISDIR(current_info.st_mode):
            continue
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_symlink() or _stat_is_link_like(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        total += info.st_size
        except OSError:
            continue
    return total


def _read_marker(directory: Path, marker_name: str, *, max_bytes: int) -> tuple[str, str]:
    """Return ("absent" | "valid" | "unreadable", utf-8 text); never follows links."""
    marker = directory / marker_name
    try:
        info = os.lstat(marker)
    except FileNotFoundError:
        return "absent", ""
    except OSError:
        return "unreadable", ""
    if _stat_is_link_like(info) or not stat.S_ISREG(info.st_mode):
        return "unreadable", ""
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(marker, flags)
        try:
            raw = os.read(descriptor, max_bytes + 1)
        finally:
            os.close(descriptor)
    except OSError:
        return "unreadable", ""
    if len(raw) > max_bytes:
        return "unreadable", ""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "unreadable", ""
    return "valid", text


def _owner_marker_fact(directory: Path) -> tuple[str, str]:
    state, text = _read_marker(directory, OWNER_MARKER, max_bytes=_MAX_OWNER_MARKER_BYTES)
    if state == "valid" and not text.strip():
        return "unreadable", ""
    return state, text


def _owner_marker_has_token(text: str, token: str) -> bool:
    for raw_line in text.splitlines():
        key, separator, value = raw_line.strip().partition("=")
        if separator and key.strip().lower() == "token" and value.strip() == token:
            return True
    return False


def _classify_owned_dir(
    directory: Path, *, include_legacy: bool, include_tmp: bool
) -> str | None:
    """既有约定：owned = 固定前缀 OR 可读的 owner 标记；legacy 只在显式开关下按有界模式。"""
    name = directory.name
    if name in SCRATCH_PREFIXES:  # 防御：前缀元组里不该有完整名
        return None
    marker_state, _text = _owner_marker_fact(directory)
    if marker_state == "unreadable":
        return None  # 标记事实不可采信 → 保守跳过，哪怕名字像我们的
    if marker_state == "valid":
        return "owned"
    if name.startswith(SCRATCH_PREFIXES):
        return "owned"
    if include_legacy and _is_legacy_name(name):
        return "legacy"
    if include_tmp and name.startswith(TMP_PREFIX):
        return "tmp-pattern"
    return None


def _is_legacy_name(name: str) -> bool:
    """True only for an exact, bounded historical hand-rolled run-root name."""
    return any(pattern.fullmatch(name) for pattern in LEGACY_NAME_PATTERNS)


def _parse_bounded_pid(text: str) -> int | None:
    """Parse an ASCII Windows DWORD PID (1 <= pid < 2**32); anything else is malformed."""
    if not _ASCII_PID_RE.fullmatch(text):
        return None
    try:
        pid = int(text)
    except ValueError:  # pragma: no cover - regex above makes this unreachable
        return None
    if 1 <= pid < _MAX_WINDOWS_PID_EXCLUSIVE:
        return pid
    return None


def _windows_enum_pids() -> set[int] | None:
    """Independent read-only absence check: enumerate process IDs via K32EnumProcesses."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        enum_processes = kernel32.K32EnumProcesses
        enum_processes.argtypes = [
            ctypes.POINTER(wintypes.DWORD),
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        enum_processes.restype = wintypes.BOOL
        capacity = 4096
        for _ in range(4):
            array = (wintypes.DWORD * capacity)()
            needed = wintypes.DWORD(0)
            if not enum_processes(array, ctypes.sizeof(array), ctypes.byref(needed)):
                return None
            used = int(needed.value) // ctypes.sizeof(wintypes.DWORD)
            if used < capacity:
                return {int(array[index]) for index in range(used)}
            capacity *= 2
    except Exception:  # noqa: BLE001 - absence check failure is unknown, never proof of death
        return None
    return None


def _pid_is_alive(pid: int) -> bool | None:
    """兼容层：允许测试 monkeypatch 本名或 `pid_is_alive`。"""
    return pid_is_alive(pid)


def pid_is_alive(pid: int) -> bool | None:
    """Read-only PID liveness probe: True alive / False absent / None unknown.

    绝不使用 `os.kill(pid, 0)`（Windows 上可能真的终止进程）。只用只读查询：
    WinAPI `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`；打不开时按错误码区分：
    ERROR_ACCESS_DENIED(5)=存在但无权查询。`ERROR_INVALID_PARAMETER(87)` 单凭一次
    OpenProcess 不足以免死：还必须由独立的只读进程枚举（`K32EnumProcesses`）确认
    该 PID 不在进程表中才返回 False；枚举失败/异常一律 None（调用方保守当作活着）。
    Windows PID 是 DWORD：只接受 int-not-bool 且 ``1 <= pid < 2**32``；越界/NaN/inf/
    负数/零/字符串/布尔直接返回 None，绝不截断后再去查 WinAPI。当前进程始终视为活着。
    """
    if (
        isinstance(pid, bool)
        or not isinstance(pid, int)
        or not (1 <= pid < _MAX_WINDOWS_PID_EXCLUSIVE)
    ):
        return None
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                close_handle(handle)
                return True
            error_code = ctypes.get_last_error()
        except Exception:  # noqa: BLE001 - 查询失败必须返回未知，不能猜死
            return None
        if error_code == 5:  # ERROR_ACCESS_DENIED → process exists but not queryable
            return True
        if error_code == 87:  # ERROR_INVALID_PARAMETER → verify absence independently
            known_pids = _windows_enum_pids()
            if known_pids is None:
                return None
            return pid in known_pids
        return None
    proc = Path(f"/proc/{pid}")
    if proc.exists():
        return True
    if Path("/proc").is_dir():
        try:
            proc_names = {entry.name for entry in os.scandir("/proc")}
        except OSError:
            return None
        return str(pid) in proc_names
    return None


@dataclass(frozen=True)
class _ActiveFact:
    pid: int | None
    updated: float | None
    well_formed: bool


def _parse_active_marker(text: str) -> _ActiveFact:
    """Parse historical plain PID or key=value marker; unknown format is malformed."""
    stripped = text.strip()
    if not stripped:
        return _ActiveFact(None, None, False)
    if _ASCII_PID_RE.fullmatch(stripped):
        pid = _parse_bounded_pid(stripped)
        return _ActiveFact(pid, None, pid is not None)
    values: dict[str, str] = {}
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, separator, value = line.partition("=")
        if not separator:
            return _ActiveFact(None, None, False)
        key = key.strip().lower()
        if key not in _ACTIVE_KEYS or key in values:
            return _ActiveFact(None, None, False)
        values[key] = value.strip()
    pid_text = values.get("pid")
    if pid_text is None:
        return _ActiveFact(None, None, False)
    pid = _parse_bounded_pid(pid_text)
    if pid is None:
        return _ActiveFact(None, None, False)
    updated: float | None = None
    if "updated" in values:
        try:
            updated = float(values["updated"])
        except ValueError:
            return _ActiveFact(None, None, False)
        if not math.isfinite(updated) or updated < 0:
            return _ActiveFact(None, None, False)
    return _ActiveFact(pid, updated, True)


def _is_active(path: Path, *, active_grace_seconds: float = DEFAULT_ACTIVE_GRACE_SECONDS) -> bool:
    """正在跑的运行根不许删：mtime/活性标记/存活 PID/未知状态都保守返回 True。"""
    grace = _validate_nonnegative_finite(active_grace_seconds, name="active_grace_seconds")
    now = time.time()
    try:
        info = os.lstat(path)
    except OSError:
        return True
    if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        return True
    if (now - info.st_mtime) < grace:
        return True
    state, text = _read_marker(path, ACTIVE_MARKER, max_bytes=_MAX_ACTIVE_MARKER_BYTES)
    if state == "absent":
        return False
    if state != "valid":
        return True  # 读不到/非普通文件/超大 → 保守不动
    fact = _parse_active_marker(text)
    if not fact.well_formed or fact.pid is None:
        return True  # 未知格式/缺 PID → 保守不动
    try:
        marker_mtime = (path / ACTIVE_MARKER).stat().st_mtime
    except OSError:
        return True
    if (now - marker_mtime) < grace:
        return True  # 刚 touch（future mtime 也算）
    if fact.updated is not None and (now - fact.updated) < grace:
        return True  # 心跳/updated 仍新鲜（future 时间戳同样保护）
    if fact.pid == os.getpid():
        return True  # 当前进程一定活着
    alive = _pid_is_alive(fact.pid)
    if alive is None:
        return True  # 查询失败/未知 → 保守不动
    return bool(alive)


def _verified_root_identity(root: Path) -> tuple[int, int]:
    """lstat identity of the temp root; link/non-dir/unreadable are rejected (fail closed)."""
    try:
        info = os.lstat(root)
    except OSError as error:
        raise UnsafeTempRootError(f"无法读取临时根身份 {root}: {error}") from error
    if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise UnsafeTempRootError(f"临时根已变成链接/非目录: {root}")
    return _stat_identity(info)


def scan(
    temp_dir: str | Path | None = None,
    *,
    include_legacy: bool = False,
    include_tmp: bool = False,
) -> list[Candidate]:
    """扫描候选目录（只读，不删）。只接受临时根的真实直系子目录。"""
    root = _validated_root(temp_dir)
    if not root.is_dir():
        return []
    root_identity = _verified_root_identity(root)
    now = time.time()
    found: list[Candidate] = []
    try:
        entries = list(root.iterdir())
    except OSError as error:
        raise UnsafeTempRootError(f"无法列出临时根 {root}: {error}") from error
    for entry in entries:
        if not _is_direct_child(root, entry):
            continue
        try:
            info = os.lstat(entry)
        except OSError:
            continue
        if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
            continue
        try:
            reason = _classify_owned_dir(
                entry, include_legacy=include_legacy, include_tmp=include_tmp
            )
        except OSError:
            continue
        if reason is None:
            continue
        manifest: tuple[_ManifestEntry, ...] | None = None
        try:
            manifest, size_bytes = _capture_manifest(
                entry, expected_identity=_stat_identity(info)
            )
        except OSError:
            # 扫描清单不可得：保留候选仅供 dry-run/只读盘点；manifest=None 会令
            # prune(dry_run=False)/_assert_deletable_candidate 拒绝删除（fail-closed），
            # 绝不以 revalidation 清单作删除基线。
            size_bytes = _tree_size(entry)
        found.append(
            Candidate(
                path=entry,
                size_bytes=size_bytes,
                age_seconds=max(0.0, now - info.st_mtime),
                reason=reason,
                dev=int(info.st_dev),
                ino=int(info.st_ino),
                manifest=manifest,
            )
        )
    if _verified_root_identity(root) != root_identity:
        raise UnsafeTempRootError(f"临时根在扫描期间被替换，拒绝返回候选: {root}")
    found.sort(key=lambda c: c.size_bytes, reverse=True)
    return found


def usage(temp_dir: str | Path | None = None) -> dict[str, float]:
    """`%TEMP%` 的总量/总量上限参考值（给门禁与脚本打日志用）。"""
    root = _validated_root(temp_dir)
    owned = scan(root)
    everything = 0
    count = 0
    if root.is_dir():
        try:
            entries = list(root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not _is_direct_child(root, entry):
                continue
            try:
                info = os.lstat(entry)
            except OSError:
                continue
            if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
                continue
            everything += _tree_size(entry)
            count += 1
    return {
        "temp_root_bytes": float(everything),
        "temp_root_dirs": float(count),
        "scratch_bytes": float(sum(c.size_bytes for c in owned)),
        "scratch_dirs": float(len(owned)),
    }


def _chmod_writable(path: Path) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)


@dataclass(frozen=True)
class _DeletionExpectation:
    """Caller-validated identity that the next `_force_rmtree(path)` must still match."""

    path: Path
    identity: tuple[int, int]
    parent_path: Path
    parent_identity: tuple[int, int]
    manifest: tuple[_ManifestEntry, ...] | None = None


_DELETION_EXPECTATION: contextvars.ContextVar[_DeletionExpectation | None] = contextvars.ContextVar(
    "vd_temp_hygiene_deletion_expectation", default=None
)


@contextlib.contextmanager
def expected_removal(
    path: Path,
    *,
    identity: tuple[int, int],
    parent_path: Path,
    parent_identity: tuple[int, int],
    manifest: tuple[_ManifestEntry, ...] | None = None,
) -> Iterator[None]:
    """Bind the identity a caller just verified so `_force_rmtree` rejects swaps.

    `prune`/`scoped_pytest` 在最后一次归属/形状校验与 `_force_rmtree(path)` 之间仍存在
    调用间隙；把已验证的身份放进 ContextVar，`_force_rmtree` 入口和隔离重命名前都
    必须复核 device/inode 与父目录身份，防止间隙里被换成 junction/foreign 目录。
    `manifest` 必须是调用方预隔离基线（scan/两次校验捕获）；传 None 会被 `_force_rmtree`
    拒绝（不允许用入口/revalidation 清单替代调用方基线）。
    """
    token = _DELETION_EXPECTATION.set(
        _DeletionExpectation(
            Path(path), identity, Path(parent_path), parent_identity, manifest
        )
    )
    try:
        yield
    finally:
        _DELETION_EXPECTATION.reset(token)


def _stat_identity(info: os.stat_result) -> tuple[int, int]:
    return (int(info.st_dev), int(info.st_ino))


def _entry_kind(info: os.stat_result) -> str:
    """Classify a lstat result: link (symlink/junction/reparse) / dir / file only."""
    if _stat_is_link_like(info):
        return "link"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "file"
    raise TreeChangedError("待删目录含非常规文件类型（非普通文件/目录/链接），拒绝删除")


def _verify_dir(path: Path, identity: tuple[int, int]) -> None:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TreeChangedError(f"待删目录不可访问/已变化: {path}: {error}") from error
    if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise TreeChangedError(f"待删目录已变成链接/非目录: {path}")
    if _stat_identity(info) != identity:
        raise TreeChangedError(f"待删目录 device/inode 已变化（疑似替换）: {path}")


def _verify_parent(path: Path, identity: tuple[int, int]) -> None:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TreeChangedError(f"父目录不可访问/已变化: {path}: {error}") from error
    if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise TreeChangedError(f"父目录已变成链接/非目录，拒绝继续删除: {path}")
    if _stat_identity(info) != identity:
        raise TreeChangedError(f"父目录 device/inode 已变化（疑似替换）: {path}")


def _verify_entry(path: Path, *, kind: str, identity: tuple[int, int]) -> None:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TreeChangedError(f"待删除项不可访问/已变化: {path}: {error}") from error
    actual = _entry_kind(info)
    if actual != kind or _stat_identity(info) != identity:
        raise TreeChangedError(
            f"待删除项类型/身份已变化（期望 {kind}，实际 {actual}），拒绝删除: {path}"
        )


@dataclass(frozen=True)
class _ExpectedChild:
    name: str
    kind: str
    dev: int
    ino: int


@dataclass(frozen=True)
class _ManifestEntry:
    """Pre-isolation identity of one descendant (relative POSIX path, kind, dev, ino)."""

    relpath: str
    kind: str
    dev: int
    ino: int


def _capture_manifest(
    root: Path, *, expected_identity: tuple[int, int] | None = None
) -> tuple[tuple[_ManifestEntry, ...], int]:
    """Walk every descendant without following links; return sorted identity manifest + size.

    The root directory identity is verified before AND after the walk, so a root swap cannot
    produce a manifest for a different tree.  Any inaccessible/unknown entry fails closed
    (`TreeChangedError`): we never record a manifest we could not fully observe.
    """
    if expected_identity is not None:
        _verify_dir(root, expected_identity)
    entries: list[_ManifestEntry] = []
    total = 0
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        current, prefix = stack.pop()
        try:
            with os.scandir(current) as iterator:
                items = list(iterator)
        except OSError as error:
            raise TreeChangedError(f"无法枚举目录以建立身份清单: {current}: {error}") from error
        for entry in items:
            child = Path(entry.path)
            relpath = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                info = os.lstat(child)
            except OSError as error:
                raise TreeChangedError(f"子项不可访问，无法建立身份清单: {child}: {error}") from error
            kind = _entry_kind(info)
            entries.append(
                _ManifestEntry(relpath, kind, int(info.st_dev), int(info.st_ino))
            )
            if kind == "dir":
                stack.append((child, relpath))
            elif kind == "file":
                total += int(info.st_size)
    if expected_identity is not None:
        _verify_dir(root, expected_identity)
    entries.sort(key=lambda entry: entry.relpath)
    return tuple(entries), total


def _manifest_index(
    manifest: tuple[_ManifestEntry, ...],
) -> dict[str, list[_ExpectedChild]]:
    """Group manifest entries by parent relative path ("" = root)."""
    index: dict[str, list[_ExpectedChild]] = {}
    for entry in manifest:
        parent, _sep, name = entry.relpath.rpartition("/")
        index.setdefault(parent, []).append(
            _ExpectedChild(name=name, kind=entry.kind, dev=entry.dev, ino=entry.ino)
        )
    for children in index.values():
        children.sort(key=lambda child: child.name)
    return index


def _verify_children_match(
    directory: Path,
    identity: tuple[int, int],
    expected: list[_ExpectedChild],
) -> None:
    """Compare current children to the pre-isolation manifest subset; bind each by identity."""
    _verify_dir(directory, identity)
    try:
        with os.scandir(directory) as iterator:
            entries = list(iterator)
    except OSError as error:
        raise TreeChangedError(f"无法枚举目录: {directory}: {error}") from error
    _verify_dir(directory, identity)  # catches a swap before/while scandir followed a junction
    expected_by_name = {child.name: child for child in expected}
    seen: set[str] = set()
    for entry in entries:
        expected_child = expected_by_name.get(entry.name)
        if expected_child is None:
            raise TreeChangedError(
                f"发现新的/未知子项（不在预隔离身份清单中），拒绝继续删除: "
                f"{directory} -> {entry.name}"
            )
        child = Path(entry.path)
        try:
            info = os.lstat(child)
        except OSError as error:
            raise TreeChangedError(f"子项不可访问/已变化: {child}: {error}") from error
        kind = _entry_kind(info)
        if kind != expected_child.kind or _stat_identity(info) != (
            expected_child.dev,
            expected_child.ino,
        ):
            raise TreeChangedError(
                f"子项类型/身份与预隔离清单不一致（期望 {expected_child.kind}，实际 {kind}），"
                f"拒绝删除: {child}"
            )
        seen.add(entry.name)
    missing = sorted(set(expected_by_name) - seen)
    if missing:
        raise TreeChangedError(
            f"预隔离清单中的子项消失/被替换，拒绝继续删除: {directory} -> {missing[:5]}"
        )


def _current_child_names(directory: Path, identity: tuple[int, int]) -> list[str]:
    _verify_dir(directory, identity)
    try:
        with os.scandir(directory) as iterator:
            names = [entry.name for entry in iterator]
    except OSError as error:
        raise TreeChangedError(f"无法重新枚举目录: {directory}: {error}") from error
    _verify_dir(directory, identity)
    return names


def _new_quarantine_path(parent: Path, kind: str) -> Path:
    for _ in range(64):
        candidate = parent / f"{_QUARANTINE_PREFIX}{kind}-{uuid.uuid4().hex}"
        if not os.path.lexists(candidate):
            return candidate
    raise TreeChangedError(f"无法在同父目录分配隔离名: {parent}")


def _restore_quarantine(quarantine: Path, target: Path) -> bool:
    """Best-effort rollback of a same-parent quarantine move; never overwrites a new entry."""
    try:
        if os.path.lexists(quarantine) and not os.path.lexists(target):
            os.replace(quarantine, target)
    except OSError:
        return False
    return os.path.lexists(target)


def _quarantine_entry(
    path: Path,
    *,
    expected_kind: str,
    expected_identity: tuple[int, int],
    parent_path: Path,
    parent_identity: tuple[int, int],
) -> Path:
    """Move one entry to its same-parent quarantine name, then verify identity.

    On Windows renaming a junction/symlink moves only the link itself (never the target),
    so a swap-in junction cannot redirect the recursive delete to an external victim.
    Every mismatch is rolled back and raised as `TreeChangedError`.
    """
    _verify_parent(parent_path, parent_identity)
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TreeChangedError(f"待删除项不可访问/已变化: {path}: {error}") from error
    actual_kind = _entry_kind(info)
    if actual_kind != expected_kind or _stat_identity(info) != expected_identity:
        raise TreeChangedError(
            f"待删除项类型/身份已变化（期望 {expected_kind}，实际 {actual_kind}），拒绝删除: {path}"
        )
    quarantine = _new_quarantine_path(parent_path, expected_kind)
    try:
        os.replace(path, quarantine)
    except OSError as error:
        raise TreeChangedError(f"同父隔离重命名失败（拒绝按原路径继续）: {path}: {error}") from error
    try:
        moved_info = os.lstat(quarantine)
        moved_kind = _entry_kind(moved_info)
        if moved_kind != expected_kind or _stat_identity(moved_info) != expected_identity:
            raise TreeChangedError(
                f"同父隔离后身份/类型不匹配（疑似交换），已回滚且不删除: {path}"
            )
    except Exception as error:
        _restore_quarantine(quarantine, path)
        if isinstance(error, TreeChangedError):
            raise
        raise TreeChangedError(f"同父隔离后校验失败，已回滚: {path}: {error}") from error
    return quarantine


def _verify_regular_expected(
    path: Path,
    *,
    expected_identity: tuple[int, int],
    parent_path: Path | None,
    parent_identity: tuple[int, int] | None,
) -> None:
    """Fail closed unless `path` is still the expected regular file (device/inode + type)."""
    if parent_path is not None and parent_identity is not None:
        _verify_parent(parent_path, parent_identity)
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TreeChangedError(f"待删文件不可访问/已变化: {path}: {error}") from error
    kind = _entry_kind(info)
    if kind != "file":
        raise TreeChangedError(
            f"待删文件已变成链接/非普通文件（{kind}），拒绝 chmod/重试: {path}"
        )
    if _stat_identity(info) != expected_identity:
        raise TreeChangedError(
            f"待删文件 device/inode 已变化（期望 {expected_identity[0]}/{expected_identity[1]}，"
            f"实际 {info.st_dev}/{info.st_ino}），拒绝 chmod/重试: {path}"
        )


def _windows_delete_verified_file(
    path: Path,
    *,
    expected_identity: tuple[int, int],
    parent_path: Path | None,
    parent_identity: tuple[int, int] | None,
) -> None:
    """Delete ONE verified regular file through its handle (no path re-open for chmod/unlink).

    `_unlink_file` 在 Windows 对 quarantine 常规文件**始终**走本函数（不再先按路径
    `os.unlink`/`os.chmod`）。先以
    `FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS` 打开并把
    `GetFileInformationByHandle` 的 (volume serial, file index) 与预期身份比对；不匹配
    立即关闭、绝不改属性/删除。匹配后首选 `FileDispositionInfoEx`（class 21，flags
    `DELETE | IGNORE_READONLY_ATTRIBUTE`）：直接删除句柄指向的 inode，**不改任何属性**
    （只读文件/只读 hardlink 的共享 inode 属性均保持不变）。仅当系统不支持 EX 时才回退
    `FileBasicInfo` + `FileDispositionInfo`；该回退中只读多硬链接 fail-closed（避免改共享
    inode 属性）。句柄引用打开时的 inode，路径被换到 victim/hardlink/junction 时无法把
    属性修改或删除重定向到别的对象。
    """
    import ctypes
    from ctypes import wintypes

    if parent_path is not None and parent_identity is not None:
        _verify_parent(parent_path, parent_identity)

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("CreationTime", ctypes.c_longlong),
            ("LastAccessTime", ctypes.c_longlong),
            ("LastWriteTime", ctypes.c_longlong),
            ("ChangeTime", ctypes.c_longlong),
            ("FileAttributes", wintypes.DWORD),
        ]

    class _FileDispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    class _FileDispositionInfoEx(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD)]

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception as error:  # noqa: BLE001
        raise TreeChangedError(f"无法加载 WinAPI 进行句柄级身份删除: {path}: {error}") from error
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ByHandleFileInformation)]
    get_info.restype = wintypes.BOOL
    set_info = kernel32.SetFileInformationByHandle
    set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    set_info.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    invalid_handle = ctypes.c_void_p(-1).value
    access = 0x00010000 | 0x00000080 | 0x00000100  # DELETE | READ_ATTRS | WRITE_ATTRS
    share = 0x00000007  # READ | WRITE | DELETE
    flags = 0x00200000 | 0x02000000  # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
    handle = create_file(str(path), access, share, None, 3, flags, None)
    if handle in (None, 0, invalid_handle):
        error_code = ctypes.get_last_error()
        raise TreeChangedError(
            f"句柄级重试删除无法打开待删文件（err={error_code}），拒绝按路径重试: {path}"
        )
    try:
        file_info = _ByHandleFileInformation()
        if not get_info(handle, ctypes.byref(file_info)):
            raise TreeChangedError(
                f"句柄级身份查询失败（err={ctypes.get_last_error()}），拒绝删除: {path}"
            )
        attributes = int(file_info.dwFileAttributes)
        actual_identity = (
            int(file_info.dwVolumeSerialNumber),
            (int(file_info.nFileIndexHigh) << 32) | int(file_info.nFileIndexLow),
        )
        expected_windows_identity = (expected_identity[0] & 0xFFFFFFFF, expected_identity[1])
        reparse_or_dir = attributes & (0x00000400 | 0x00000010)  # REPARSE_POINT | DIRECTORY
        if reparse_or_dir:
            raise TreeChangedError(
                f"句柄级复核发现重解析点/目录（attrs={attributes:#x}），拒绝 chmod/删除: {path}"
            )
        if actual_identity != expected_windows_identity:
            raise TreeChangedError(
                f"句柄级身份复核不匹配（期望 {expected_windows_identity}，"
                f"实际 {actual_identity}），拒绝 chmod/删除: {path}"
            )
        # 首选 FileDispositionInfoEx(FILE_DISPOSITION_DELETE | IGNORE_READONLY_ATTRIBUTE)：
        # 直接删句柄指向的 inode，不清任何属性（共享 inode / victim hardlink 的属性也绝不改）。
        disposition_ex = _FileDispositionInfoEx(0x00000001 | 0x00000010)
        marked = set_info(
            handle, 21, ctypes.byref(disposition_ex), ctypes.sizeof(disposition_ex)
        )
        if not marked:
            # 旧系统不支持 EX：只读且多硬链接时拒绝（避免 chmod 改共享 inode 属性）；
            # 单链接只读文件才用 FileBasicInfo 清只读位后用 FileDispositionInfo。
            readonly = attributes & 0x00000001
            if readonly and int(file_info.nNumberOfLinks) > 1:
                raise TreeChangedError(
                    f"只读文件有多个硬链接（links={file_info.nNumberOfLinks}），"
                    f"当前系统不支持 IGNORE_READONLY，拒绝改共享 inode 属性: {path}"
                )
            if readonly:
                basic = _FileBasicInfo(0, 0, 0, 0, attributes & ~0x00000001)
                if not set_info(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
                    raise TreeChangedError(
                        f"句柄级清只读位失败（err={ctypes.get_last_error()}），拒绝删除: {path}"
                    )
            disposition = _FileDispositionInfo(1)
            if not set_info(
                handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)
            ):
                raise TreeChangedError(
                    f"句柄级标记删除失败（err={ctypes.get_last_error()}）: {path}"
                )
    finally:
        close_handle(handle)
    if os.path.lexists(path):
        raise TreeChangedError(f"句柄级删除关闭后路径仍存在（拒绝按已删除计）: {path}")


def _unlink_file(
    path: Path,
    *,
    expected_identity: tuple[int, int] | None = None,
    parent_path: Path | None = None,
    parent_identity: tuple[int, int] | None = None,
) -> None:
    """Delete one regular file only after binding to its expected identity/type.

    Windows：始终走句柄级身份复核 + 属性/删除（`_windows_delete_verified_file`）——
    不再对 quarantine 路径调用按路径的 `os.chmod`/`os.unlink`，所以交换进来的 victim
    文件/hardlink/junction 无法被 chmod、删除或绕过身份校验。POSIX：每次 unlink 重试前
    都重新复核 device/inode/type（并在 chmod 前后各复核一次）。任何不符都 `TreeChangedError`。
    """
    if expected_identity is None:
        try:
            expected_identity = _stat_identity(os.lstat(path))
        except OSError as error:
            raise TreeChangedError(f"待删文件不可访问/已变化: {path}: {error}") from error
    if os.name == "nt":
        _windows_delete_verified_file(
            path,
            expected_identity=expected_identity,
            parent_path=parent_path,
            parent_identity=parent_identity,
        )
        return
    _verify_regular_expected(
        path,
        expected_identity=expected_identity,
        parent_path=parent_path,
        parent_identity=parent_identity,
    )
    try:
        os.unlink(path)
        return
    except FileNotFoundError as error:
        raise TreeChangedError(f"待删文件在 unlink 前消失（拒绝按已删除计）: {path}") from error
    except OSError:
        pass
    _verify_regular_expected(
        path,
        expected_identity=expected_identity,
        parent_path=parent_path,
        parent_identity=parent_identity,
    )
    _chmod_writable(path)
    _verify_regular_expected(
        path,
        expected_identity=expected_identity,
        parent_path=parent_path,
        parent_identity=parent_identity,
    )
    try:
        os.unlink(path)
    except FileNotFoundError:
        return


def _unlink_link(path: Path, *, expected_identity: tuple[int, int] | None = None) -> None:
    """Remove only the link/junction itself; never the target tree."""
    def ensure_link() -> None:
        info = os.lstat(path)
        if not _stat_is_link_like(info):
            raise TreeChangedError(f"待删链接已变成非链接，拒绝删除: {path}")
        if expected_identity is not None and _stat_identity(info) != expected_identity:
            raise TreeChangedError(f"待删链接 device/inode 已变化，拒绝删除: {path}")

    try:
        ensure_link()
        if os.name == "nt":
            try:
                os.rmdir(path)
                return
            except OSError:
                pass  # FileNotFoundError / anything else falls through to the verified unlink
        ensure_link()
        os.unlink(path)
    except FileNotFoundError:
        return


def _rmdir_verified(
    directory: Path,
    *,
    identity: tuple[int, int],
    parent_path: Path,
    parent_identity: tuple[int, int],
) -> None:
    _verify_parent(parent_path, parent_identity)
    _verify_dir(directory, identity)
    try:
        os.rmdir(directory)
    except FileNotFoundError as error:
        raise TreeChangedError(f"待删目录在 rmdir 前消失（拒绝按已删除计）: {directory}") from error
    except OSError:
        _verify_dir(directory, identity)
        _chmod_writable(directory)
        _verify_dir(directory, identity)
        try:
            os.rmdir(directory)
        except FileNotFoundError as error:
            raise TreeChangedError(f"待删目录在重试 rmdir 前消失: {directory}") from error
    if os.path.lexists(directory):
        raise TreeChangedError(f"rmdir 后原路径仍存在（拒绝按已删除计）: {directory}")


def _wipe_quarantined_dir(
    directory: Path,
    *,
    identity: tuple[int, int],
    parent_path: Path,
    parent_identity: tuple[int, int],
    expected_children: list[_ExpectedChild],
    child_index: dict[str, list[_ExpectedChild]],
    rel_prefix: str,
) -> None:
    """Delete one verified directory bound item-by-item to the pre-isolation manifest."""
    _verify_parent(parent_path, parent_identity)
    _verify_children_match(directory, identity, expected_children)
    children = expected_children
    expected_names = {child.name for child in children}
    deleted: set[str] = set()
    for child in children:
        _verify_parent(parent_path, parent_identity)
        _verify_dir(directory, identity)
        current_names = _current_child_names(directory, identity)
        expected_now = expected_names - deleted
        unknown = sorted(set(current_names) - expected_now)
        missing = sorted(expected_now - set(current_names))
        if unknown:
            raise TreeChangedError(
                f"发现新的/未知子项，拒绝继续删除: {directory} -> {unknown[:5]}"
            )
        if missing:
            raise TreeChangedError(
                f"预期子项消失/被替换，拒绝继续删除: {directory} -> {missing[:5]}"
            )
        child_path = directory / child.name
        child_identity = (child.dev, child.ino)
        _verify_entry(child_path, kind=child.kind, identity=child_identity)
        if child.kind == "link":
            quarantine = _quarantine_entry(
                child_path,
                expected_kind="link",
                expected_identity=child_identity,
                parent_path=directory,
                parent_identity=identity,
            )
            try:
                _verify_entry(quarantine, kind="link", identity=child_identity)
                _unlink_link(quarantine, expected_identity=child_identity)
                if os.path.lexists(quarantine):
                    raise TreeChangedError(f"链接删除后原路径仍存在: {quarantine}")
            except Exception:
                _restore_quarantine(quarantine, child_path)
                raise
        elif child.kind == "file":
            quarantine = _quarantine_entry(
                child_path,
                expected_kind="file",
                expected_identity=child_identity,
                parent_path=directory,
                parent_identity=identity,
            )
            try:
                _verify_entry(quarantine, kind="file", identity=child_identity)
                _unlink_file(
                    quarantine,
                    expected_identity=child_identity,
                    parent_path=directory,
                    parent_identity=identity,
                )
                if os.path.lexists(quarantine):
                    raise TreeChangedError(f"文件删除后原路径仍存在: {quarantine}")
            except Exception:
                _restore_quarantine(quarantine, child_path)
                raise
        else:
            quarantine = _quarantine_entry(
                child_path,
                expected_kind="dir",
                expected_identity=child_identity,
                parent_path=directory,
                parent_identity=identity,
            )
            try:
                child_prefix = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
                _wipe_quarantined_dir(
                    quarantine,
                    identity=child_identity,
                    parent_path=directory,
                    parent_identity=identity,
                    expected_children=child_index.get(child_prefix, []),
                    child_index=child_index,
                    rel_prefix=child_prefix,
                )
            except Exception:
                _restore_quarantine(quarantine, child_path)
                raise
        deleted.add(child.name)
    _verify_parent(parent_path, parent_identity)
    _verify_dir(directory, identity)
    remaining = _current_child_names(directory, identity)
    if remaining:
        raise TreeChangedError(
            f"发现新的/未知子项，拒绝 rmdir: {directory} -> {sorted(remaining)[:5]}"
        )
    _rmdir_verified(
        directory,
        identity=identity,
        parent_path=parent_path,
        parent_identity=parent_identity,
    )


def _force_rmtree(path: Path) -> None:
    """唯一的严格删除实现：能删只读文件；不跟随 symlink/junction；失败显式抛出。

    2026-11-20 实测缺陷：schema 模板是 ``chmod 0444`` 的，``shutil.rmtree`` 直接抛
    ``WinError 5 拒绝访问`` —— 清扫工具于是"看起来跑了、其实一个没删"，
    而这正是它存在的意义所在（`reports/149`）。Windows 只读文件经句柄级
    `FileDispositionInfoEx(IGNORE_READONLY_ATTRIBUTE)` 删除，不再按路径 chmod 后重试。
    2026-12-16（task-262）：路径本身是链接/非目录则拒绝（不跟随到外部目标）；递归中的
    junction/symlink 只删链接本身；任何失败都向上抛。带 `expected_removal` 绑定时候选
    在删除前消失会抛 TreeChangedError（不按已删除返回）；无 expectation 的直接调用以
    入口清单为基线。
    2026-12-16（task-264）：整棵树先做同父隔离（`os.replace` 到同父随机名）并核对
    device/inode/类型；枚举前后复核目录身份，逐项删除前复核身份/类型并拒绝新子项；
    失败时把隔离树回滚回原路径（若仍空缺）并抛出，交换进来的 junction/foreign 目录
    只被移动/回滚，绝不被跟随或删除。
    2026-12-16（task-267/268）：预隔离整棵身份清单（相对路径/类型/device/inode）。
    prune 必须使用 scan 成功的清单作基线：scan 清单不可得（manifest=None）时 prune
    拒绝执行删除，绝不以 revalidation 清单作基线；revalidation 再捕获一次并与 scan 清单
    比对；scoped 在两次校验各捕获一次并比对。进入 `_force_rmtree` 先捕获入口清单与调用方
    清单比对（`expected_removal` 缺清单则拒绝）；root 隔离后再捕获整棵清单与预期逐项
    比对，任何新增/替换（含 foreign 目录/普通文件/hardlink）立即回滚并失败；之后每层
    目录都按清单子集逐项校验/绑定，而不是“快照时第一次 lstat 到谁就信任谁”。
    """
    target = Path(path)
    expectation = _DELETION_EXPECTATION.get()
    if expectation is not None and expectation.path != target:
        expectation = None
    if expectation is not None and expectation.manifest is None:
        raise TreeChangedError(f"expected_removal 缺少预隔离身份清单，拒绝删除: {target}")
    if not os.path.lexists(target):
        if expectation is not None:
            raise TreeChangedError(f"待删目录在删除前消失/被移走（拒绝按已删除计）: {target}")
        return
    try:
        info = os.lstat(target)
    except OSError as error:
        raise TreeChangedError(f"无法读取待删路径: {target}: {error}") from error
    if _stat_is_link_like(info):
        raise UnsafePathError(f"拒绝删除链接/重解析点: {target}")
    if not stat.S_ISDIR(info.st_mode):
        raise UnsafePathError(f"拒绝删除非目录: {target}")
    identity = _stat_identity(info)
    parent = target.parent
    if expectation is not None:
        if identity != expectation.identity:
            raise TreeChangedError(
                f"待删目录 device/inode 已变化（疑似替换），拒绝删除: {target}"
            )
        parent_identity = expectation.parent_identity
    else:
        try:
            parent_info = os.lstat(parent)
        except OSError as error:
            raise TreeChangedError(f"待删目录的父路径不可访问: {parent}: {error}") from error
        if _stat_is_link_like(parent_info) or not stat.S_ISDIR(parent_info.st_mode):
            raise UnsafePathError(f"待删目录的父路径不是真实目录: {parent}")
        parent_identity = _stat_identity(parent_info)
    # 父链在真正删除前再核验一次（防 root/祖先在 scan→delete 间被换成 junction）。
    _validate_temp_root(parent)
    expected_manifest = expectation.manifest if expectation is not None else None
    try:
        entry_manifest, _entry_size = _capture_manifest(target, expected_identity=identity)
    except Exception as error:
        if isinstance(error, TreeChangedError):
            raise
        raise TreeChangedError(
            f"无法建立预隔离身份清单（子项不可访问/变化），拒绝删除: {target}: {error}"
        ) from error
    if expected_manifest is not None and entry_manifest != expected_manifest:
        raise TreeChangedError(
            f"预隔离子项身份清单已变化（校验后被新增/替换），拒绝删除: {target}"
        )
    if expected_manifest is None:
        # 仅无 expectation 的直接 `_force_rmtree` 调用以入口清单为基线；prune/scoped
        # 生产路径永远传 scan/校验阶段捕获的清单。
        expected_manifest = entry_manifest
    child_index = _manifest_index(expected_manifest)
    try:
        quarantine = _quarantine_entry(
            target,
            expected_kind="dir",
            expected_identity=identity,
            parent_path=parent,
            parent_identity=parent_identity,
        )
    except Exception as error:
        if not os.path.lexists(target) and not getattr(error, "removal_unverified", False):
            raise TreeChangedError(f"隔离校验失败且原路径不存在: {target}: {error}") from error
        raise
    try:
        actual_manifest, _actual_size = _capture_manifest(
            quarantine, expected_identity=identity
        )
        if actual_manifest != expected_manifest:
            raise TreeChangedError(
                f"同父隔离后整棵子项身份清单与预隔离清单不一致（疑似隔离前/快照前交换），"
                f"已回滚且不删除: {target}"
            )
        _wipe_quarantined_dir(
            quarantine,
            identity=identity,
            parent_path=parent,
            parent_identity=parent_identity,
            expected_children=child_index.get("", []),
            child_index=child_index,
            rel_prefix="",
        )
    except Exception as error:
        restored = False
        if not os.path.lexists(target):
            restored = _restore_quarantine(quarantine, target)
        if restored or os.path.lexists(target):
            raise
        raise TreeChangedError(
            f"删除中止且原路径无法恢复（剩余树保留在同父隔离路径 {quarantine}）: {error}"
        ) from error


def _assert_deletable_candidate(
    root: Path,
    candidate: Candidate,
    *,
    include_legacy: bool,
    include_tmp: bool,
    root_identity: tuple[int, int] | None = None,
) -> tuple[tuple[int, int], tuple[int, int], tuple[_ManifestEntry, ...]]:
    """删除前重新校验：直系目录/身份/归属/root/整棵子项清单；返回 (身份, root 身份, scan 清单)。

    `candidate.manifest` 必须非 None（scan 成功捕获的预隔离基线）；缺失时先捕获当前清单
    以暴露 revalidation 窗口变化，然后 fail-closed 拒绝——绝不把当前清单当基线。
    """
    path = candidate.path
    if not _is_direct_child(root, path):
        raise UnsafePathError(f"候选路径不是临时根的直接子目录（拒绝逃逸）: {path}")
    _validate_temp_root(root)
    root_identity_now = _verified_root_identity(root)
    if root_identity is not None and root_identity_now != root_identity:
        raise TreeChangedError(
            f"临时根 device/inode 已变化（疑似替换 root/junction），拒绝删除: {root}"
        )
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TreeChangedError(f"候选在删除前不可访问/已消失，拒绝按已删除计: {path}: {error}") from error
    if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise UnsafePathError(f"候选已变成链接/非目录，拒绝删除: {path}")
    identity = _stat_identity(info)
    if (candidate.dev is not None or candidate.ino is not None) and (
        candidate.dev, candidate.ino
    ) != identity:
        raise TreeChangedError(
            f"候选 device/inode 已变化（扫描 {candidate.dev}/{candidate.ino}，"
            f"现在 {identity[0]}/{identity[1]}），拒绝删除: {path}"
        )
    reason = _classify_owned_dir(path, include_legacy=include_legacy, include_tmp=include_tmp)
    if reason is None or reason != candidate.reason:
        raise UnsafePathError(
            f"候选归属事实已变化（{candidate.reason} -> {reason}），拒绝删除: {path}"
        )
    try:
        current_manifest, _size = _capture_manifest(path, expected_identity=identity)
    except OSError as error:
        raise TreeChangedError(
            f"无法捕获预隔离身份清单（子项不可访问/变化），拒绝删除: {path}: {error}"
        ) from error
    if candidate.manifest is None:
        raise TreeChangedError(
            f"manifest_unavailable: 缺少 scan 阶段预隔离身份清单（扫描时清单捕获失败或手工"
            f"构造 Candidate），拒绝执行删除（绝不接受 revalidation 清单作基线）: {path}"
        )
    if current_manifest != candidate.manifest:
        raise TreeChangedError(
            f"候选子项身份清单已变化（扫描后新增/替换），拒绝删除: {path}"
        )
    return identity, root_identity_now, candidate.manifest


def prune(
    temp_dir: str | Path | None = None,
    *,
    older_than_minutes: float = DEFAULT_OLDER_THAN_MINUTES,
    include_legacy: bool = False,
    include_tmp: bool = False,
    dry_run: bool = True,
    active_grace_seconds: float = DEFAULT_ACTIVE_GRACE_SECONDS,
    log: object | None = None,
) -> list[Candidate]:
    """删掉"旧的、没人在用"的 scratch 目录；返回**实际删除/已不存在**的清单。

    保护条件（任一命中就跳过）：带 `.vd-active` 且 PID 存活/状态未知/仍在 grace 内、
    mtime 在 `active_grace_seconds` 内、或 age < `older_than_minutes`。
    任何删除失败/目录仍存在/链接拒绝都会记 `cleanup_failed` 并在尝试完所有候选后抛
    `CleanupFailedError`；`removed` 只包含真实删除或确认已不存在的条目。
    """
    older = _validate_nonnegative_finite(older_than_minutes, name="older_than_minutes")
    grace = _validate_nonnegative_finite(active_grace_seconds, name="active_grace_seconds")
    emit = log if callable(log) else (lambda _msg: None)
    root = _validated_root(temp_dir)
    root_identity = _verified_root_identity(root) if os.path.lexists(root) else None
    candidates = scan(root, include_legacy=include_legacy, include_tmp=include_tmp)
    if root_identity is None:
        return []
    removed: list[Candidate] = []
    failures: list[CleanupFailure] = []
    for candidate in candidates:
        if candidate.age_minutes < older:
            continue
        if _is_active(candidate.path, active_grace_seconds=grace):
            continue
        if dry_run:
            removed.append(candidate)
            continue
        path = candidate.path
        if not os.path.lexists(path):
            if candidate.manifest is None:
                failures.append(
                    CleanupFailure(
                        path,
                        "manifest_unavailable: 扫描阶段预隔离身份清单不可得（或手工构造 "
                        "Candidate），拒绝按已删除计",
                    )
                )
                emit(
                    f"[temp-hygiene] cleanup_failed 拒绝删除 {path.name}: "
                    "缺少扫描阶段预隔离清单"
                )
                continue
            removed.append(candidate)
            emit(f"[temp-hygiene] 候选已不存在，按已删除计：{path.name}")
            continue
        try:
            candidate_identity, root_identity_now, candidate_manifest = _assert_deletable_candidate(
                root,
                candidate,
                include_legacy=include_legacy,
                include_tmp=include_tmp,
                root_identity=root_identity,
            )
        except Exception as error:  # noqa: BLE001 - 任何拒绝都必须成为显式清理失败
            failures.append(CleanupFailure(path, f"revalidation: {type(error).__name__}: {error}"))
            emit(f"[temp-hygiene] cleanup_failed 拒绝删除 {path.name}: {error}")
            continue
        try:
            with expected_removal(
                path,
                identity=candidate_identity,
                parent_path=root,
                parent_identity=root_identity_now,
                manifest=candidate_manifest,
            ):
                _force_rmtree(path)
        except Exception as error:  # noqa: BLE001 - 删除异常不得被包装成已删除
            if not os.path.lexists(path) and not getattr(error, "removal_unverified", False):
                removed.append(candidate)
                emit(f"[temp-hygiene] 删除时已不存在，按已删除计 {path.name}: {error}")
                continue
            failures.append(CleanupFailure(path, f"delete: {type(error).__name__}: {error}"))
            emit(f"[temp-hygiene] cleanup_failed 删除失败 {path.name}: {error}")
            continue
        if os.path.lexists(path):
            failures.append(CleanupFailure(path, "目录仍存在（aftercheck 失败）"))
            emit(f"[temp-hygiene] cleanup_failed 目录仍存在 {path.name}（aftercheck 失败）")
            continue
        removed.append(candidate)
    if failures:
        raise CleanupFailedError(failures, removed)
    return removed


def human_gb(value: float) -> str:
    return f"{value / (1024 ** 3):.2f} GB"


def _normalise_cli_float_option(argv: list[str] | None, option: str) -> list[str]:
    """让 `--opt -inf` / `--opt -1` 这类负值不会被 argparse 当成选项（转成 `--opt=值`）。"""
    tokens = list(sys.argv[1:] if argv is None else argv)
    normalised: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == option and index + 1 < len(tokens):
            normalised.append(f"{option}={tokens[index + 1]}")
            index += 2
            continue
        normalised.append(token)
        index += 1
    return normalised


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清理测试/探针留下的临时目录")
    parser.add_argument("--older-than-minutes", type=float, default=DEFAULT_OLDER_THAN_MINUTES)
    parser.add_argument("--include-legacy", action="store_true",
                        help="连历史上手搓的 vd-*/vdbatch-* 等一起清（无标记，按名字）")
    parser.add_argument("--include-tmp", action="store_true",
                        help="连 tmp.* 一起清（危险：该前缀别的程序也在用）")
    parser.add_argument("--execute", action="store_true", help="真删（默认只报告）")
    args = parser.parse_args(_normalise_cli_float_option(argv, "--older-than-minutes"))
    try:
        older = _validate_nonnegative_finite(args.older_than_minutes, name="--older-than-minutes")
    except InvalidParameterError as error:
        print(f"[temp-hygiene] 参数错误：{error}", file=sys.stderr)
        return 2

    try:
        before = usage()
        print(
            f"[temp-hygiene] %TEMP% 合计 {human_gb(before['temp_root_bytes'])} / "
            f"{int(before['temp_root_dirs'])} 个目录；"
            f"其中我们造的 {human_gb(before['scratch_bytes'])} / "
            f"{int(before['scratch_dirs'])} 个"
        )

        candidates = scan(include_legacy=args.include_legacy, include_tmp=args.include_tmp)
        stale = [c for c in candidates if c.age_minutes >= older]
        print(
            f"[temp-hygiene] 超过 {older:g} 分钟的候选：{len(stale)} 个 / "
            f"{human_gb(sum(c.size_bytes for c in stale))}"
        )
        for candidate in stale[:10]:
            print(f"    - {candidate.path.name}  {human_gb(candidate.size_bytes)}  "
                  f"{candidate.age_minutes:.0f} 分钟前  [{candidate.reason}]")

        removed = prune(
            older_than_minutes=older,
            include_legacy=args.include_legacy,
            include_tmp=args.include_tmp,
            dry_run=not args.execute,
            log=print,
        )
        verb = "已删除" if args.execute else "可删除（dry-run，加 --execute 才真删）"
        print(f"[temp-hygiene] {verb}：{len(removed)} 个 / "
              f"{human_gb(sum(c.size_bytes for c in removed))}")

        after = usage()
        print(
            f"[temp-hygiene] 之后 %TEMP% 合计 {human_gb(after['temp_root_bytes'])}；"
            f"我们造的 {human_gb(after['scratch_bytes'])} / {int(after['scratch_dirs'])} 个"
        )
    except UnsafeTempRootError as error:
        print(f"[temp-hygiene] 拒绝执行：{error}", file=sys.stderr)
        return 2
    except CleanupFailedError as error:
        print(
            f"[temp-hygiene] cleanup_failed：{len(error.failures)} 个目录清理失败；"
            f"实际删除 {len(error.removed)} 个",
            file=sys.stderr,
        )
        for failure in error.failures:
            print(f"    - {failure.path.name}: {failure.reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
