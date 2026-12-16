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
import math
import os
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

#: 新工具创建的 scratch 根前缀（有主）。
SCRATCH_PREFIXES = ("vd-scoped-", "vd-run-")

#: 拥有者标记 + 活性标记（文件名固定，别改，历史清理脚本认它）。
OWNER_MARKER = ".vd-scratch-owner"
ACTIVE_MARKER = ".vd-active"

#: 历史上"手搓"的运行根常见前缀（`reports/149` 实测出现过的）。
#: 这些**没有标记**，只有名字线索 —— 所以只在显式 `--include-legacy` 时才碰。
LEGACY_PREFIXES = (
    "vd-r",          # vd-r3 / vd-r4 / vd-r4b …
    "vd-L",          # vd-L1b / vd-L4b …
    "vd-M",          # vd-M1 / vd-M3b …
    "vd-final",      # vd-final / vd-final2
    "vd-p",          # vd-p0789k-1794887393
    "vd-mut",        # 变异验证用
    "vd-big",        # vd-big4
    "vd-epoch",      # vd-epoch2 …
    "vd-smoke",
    "vd-msmoke",
    "vd-cutoff",
    "vd-recheck",
    "vd-probe",
    "vd-t4",
    "vd_audit",
    "vdbatch-",
    "t4cost",
    "fxsplit",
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


class UnsafeTempRootError(ValueError):
    """临时根或其祖先含链接/重解析点或不是目录：拒绝扫描/删除（fail closed）。"""


class UnsafePathError(OSError):
    """待删候选不再是临时根的真实直系目录（链接/非目录/归属变化）：拒绝删除。"""


class InvalidParameterError(ValueError):
    """清理参数非法（NaN/inf/负数等）：拒绝执行，避免静默按错误阈值删除。"""


@dataclass(frozen=True)
class Candidate:
    path: Path
    size_bytes: int
    age_seconds: float
    reason: str  # owned / legacy / tmp-pattern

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
    """既有约定：owned = 固定前缀 OR 可读的 owner 标记；legacy 只在显式开关下按前缀。"""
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
    if include_legacy and name.startswith(LEGACY_PREFIXES):
        return "legacy"
    if include_tmp and name.startswith(TMP_PREFIX):
        return "tmp-pattern"
    return None


def _pid_is_alive(pid: int) -> bool | None:
    """兼容层：允许测试 monkeypatch 本名或 `pid_is_alive`。"""
    return pid_is_alive(pid)


def pid_is_alive(pid: int) -> bool | None:
    """Read-only PID liveness probe: True alive / False absent / None unknown.

    绝不使用 `os.kill(pid, 0)`（Windows 上可能真的终止进程）。只用只读查询：
    WinAPI `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`；打不开时按错误码区分：
    ERROR_INVALID_PARAMETER(87)=不存在、ERROR_ACCESS_DENIED(5)=存在但无权查询；
    其他错误/异常返回 None（调用方必须保守当作活着）。
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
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
        if error_code == 87:  # ERROR_INVALID_PARAMETER → no such process
            return False
        if error_code == 5:  # ERROR_ACCESS_DENIED → process exists but not queryable
            return True
        return None
    proc = Path(f"/proc/{pid}")
    if proc.exists():
        return True
    if Path("/proc").is_dir():
        return False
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
    if stripped.isdigit():
        pid = int(stripped)
        return _ActiveFact(pid if pid > 0 else None, None, pid > 0)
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
    if pid_text is None or not pid_text.isdigit():
        return _ActiveFact(None, None, False)
    pid = int(pid_text)
    if pid <= 0:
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
        found.append(
            Candidate(
                path=entry,
                size_bytes=_tree_size(entry),
                age_seconds=max(0.0, now - info.st_mtime),
                reason=reason,
            )
        )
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


def _unlink_file(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError:
        _chmod_writable(path)
        try:
            os.unlink(path)
        except FileNotFoundError:
            return


def _unlink_link(path: Path) -> None:
    """Remove only the link/junction itself; never the target tree."""
    errors: list[OSError] = []
    if os.name == "nt":
        try:
            os.rmdir(path)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            errors.append(error)
    try:
        os.unlink(path)
        return
    except FileNotFoundError:
        return
    except OSError as error:
        errors.append(error)
    if os.name != "nt":
        try:
            _chmod_writable(path)
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except OSError as retry_error:
            errors.append(retry_error)
    raise errors[-1]


def _rmdir_with_readonly_retry(directory: Path) -> None:
    try:
        os.rmdir(directory)
    except FileNotFoundError:
        return
    except OSError:
        _chmod_writable(directory)
        try:
            os.rmdir(directory)
        except FileNotFoundError:
            return


def _force_rmtree_dir(directory: Path) -> None:
    info = os.lstat(directory)
    if _stat_is_link_like(info):
        raise UnsafePathError(f"拒绝递归进入链接/重解析点: {directory}")
    if not stat.S_ISDIR(info.st_mode):
        raise UnsafePathError(f"拒绝递归进入非目录: {directory}")
    try:
        entries = list(os.scandir(directory))
    except OSError:
        _chmod_writable(directory)
        entries = list(os.scandir(directory))
    for entry in entries:
        child = Path(entry.path)
        try:
            child_info = os.lstat(child)
        except FileNotFoundError:
            continue
        if _stat_is_link_like(child_info):
            _unlink_link(child)
            continue
        if stat.S_ISDIR(child_info.st_mode):
            _force_rmtree_dir(child)
        else:
            _unlink_file(child)
    _rmdir_with_readonly_retry(directory)


def _force_rmtree(path: Path) -> None:
    """唯一的严格删除实现：能删只读文件；不跟随 symlink/junction；失败显式抛出。

    2026-11-20 实测缺陷：schema 模板是 ``chmod 0444`` 的，``shutil.rmtree`` 直接抛
    ``WinError 5 拒绝访问`` —— 清扫工具于是"看起来跑了、其实一个没删"，
    而这正是它存在的意义所在（`reports/149`）。所以这里先把只读位改掉再重试。
    2026-12-16（task-262）：目录不存在按"已删除"返回；路径本身是链接/非目录则拒绝
    （不跟随到外部目标）；递归中的 junction/symlink 只删链接本身；任何失败都向上抛。
    """
    target = Path(path)
    if not os.path.lexists(target):
        return
    info = os.lstat(target)
    if _stat_is_link_like(info):
        raise UnsafePathError(f"拒绝删除链接/重解析点: {target}")
    if not stat.S_ISDIR(info.st_mode):
        raise UnsafePathError(f"拒绝删除非目录: {target}")
    # 父链在真正删除前再核验一次（防 root/祖先在 scan→delete 间被换成 junction）。
    _validate_temp_root(target.parent)
    _force_rmtree_dir(target)


def _assert_deletable_candidate(
    root: Path,
    candidate: Candidate,
    *,
    include_legacy: bool,
    include_tmp: bool,
) -> None:
    """删除前重新校验：仍是 root 的真实直系目录、归属未变、root/祖先仍安全。"""
    path = candidate.path
    if not _is_direct_child(root, path):
        raise UnsafePathError(f"候选路径不是临时根的直接子目录（拒绝逃逸）: {path}")
    _validate_temp_root(root)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if _stat_is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise UnsafePathError(f"候选已变成链接/非目录，拒绝删除: {path}")
    reason = _classify_owned_dir(path, include_legacy=include_legacy, include_tmp=include_tmp)
    if reason is None or reason != candidate.reason:
        raise UnsafePathError(
            f"候选归属事实已变化（{candidate.reason} -> {reason}），拒绝删除: {path}"
        )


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
    candidates = scan(root, include_legacy=include_legacy, include_tmp=include_tmp)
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
            removed.append(candidate)
            emit(f"[temp-hygiene] 候选已不存在，按已删除计：{path.name}")
            continue
        try:
            _assert_deletable_candidate(
                root, candidate, include_legacy=include_legacy, include_tmp=include_tmp
            )
        except Exception as error:  # noqa: BLE001 - 任何拒绝都必须成为显式清理失败
            failures.append(CleanupFailure(path, f"revalidation: {type(error).__name__}: {error}"))
            emit(f"[temp-hygiene] cleanup_failed 拒绝删除 {path.name}: {error}")
            continue
        try:
            _force_rmtree(path)
        except Exception as error:  # noqa: BLE001 - 删除异常不得被包装成已删除
            if not os.path.lexists(path):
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
