"""进程内存采样器（2026-11-28 内存专项，**纯标准库**）。

为什么需要它
------------
主控实测（Web 进程 PID 49884）：当前 WS 428 MB / 私有 1376 MB，但**峰值**工作集
6775 MB、峰值私有 7686 MB —— 出现在每轮更新后的「筛选就绪体检预热」那 28.4 s。
峰值不是"当前值"，任何只看一眼任务管理器的验证都会错过它。所以需要一个能被
长时间挂着、把**曲线**采样下来、结束时给出峰值与均值的工具：

    uv run --locked python scripts/measure_memory.py --pid 49884 --interval 2 --duration 60
    uv run --locked python scripts/measure_memory.py --name python --duration 30 --csv out.csv

纪律
----
- **纯标准库**：`ctypes` 直接调 `psapi.GetProcessMemoryInfo`。不引入 psutil
  （`pyproject.toml` 的依赖里没有它，装它就是把"观测工具"变成"部署依赖"）。
- **本脚本自己不涨内存**：只保留 O(进程数) 的累加器（次数 / 求和 / 最大值），
  绝不缓存采样历史；CSV 逐行 flush。可以挂几小时。
- **只读**：OpenProcess 只申请 `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ`，
  不读不写目标进程的任何内存内容，也**不打开 data/ 下的库**。
- 非 Windows：打印提示后退出码 0（观测工具不该因为平台把别人的流水线弄红）。

指标口径（与 Windows 任务管理器 / .NET `Process` 属性一一对应）
----------------------------------------------------------------
| 输出列 | `PROCESS_MEMORY_COUNTERS_EX` 字段 | .NET 属性 |
| --- | --- | --- |
| 工作集(MB) | `WorkingSetSize` | `WorkingSet64` |
| 私有(MB)   | `PrivateUsage` | `PrivateMemorySize64` |
| 峰值工作集(MB) | `PeakWorkingSetSize` | `PeakWorkingSet64` |

⚠️ `PeakWorkingSetSize` 是**进程终身**峰值，不随本脚本的采样窗口重置；所以
"改前/改后"必须各起一个新进程才可比（Web 服务重启一次 = 新一轮基线）。

退出码：0 = 采样完成或被 Ctrl+C 正常中断（含目标进程退出）；2 = 参数错误。
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import ctypes
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

_MB = 1024.0 * 1024.0
_CSV_ENCODING = "utf-8-sig"
_TABLE_HEADER = (
    f"{'时间':<8} {'PID':>7}  {'进程':<20} {'工作集(MB)':>11} "
    f"{'私有(MB)':>11} {'峰值工作集(MB)':>14}"
)
_MAX_NAME_WIDTH = 20
#: 目标进程连续这么多次取不到内存读数就认为"已经退出"，收工出汇总。
_MAX_MISSES = 3


def _mb(value: int) -> float:
    """字节 → MB（保留 1 位小数由格式化负责）。"""
    return float(value) / _MB


@dataclass(slots=True)
class _Stats:
    """单个进程的**流式**累加器（不保存采样历史，见模块 docstring）。"""

    pid: int
    name: str = ""
    samples: int = 0
    ws_sum: float = 0.0
    ws_max: float = 0.0
    private_sum: float = 0.0
    private_max: float = 0.0
    peak_ws_max: float = 0.0

    def add(self, name: str, ws: float, private: float, peak_ws: float) -> None:
        # 采样时名字可能取不到（枚举快照里已消失/受限）→ 保留调用方已知的那个名字。
        if name and name != "?":
            self.name = name
        self.samples += 1
        self.ws_sum += ws
        self.ws_max = max(self.ws_max, ws)
        self.private_sum += private
        self.private_max = max(self.private_max, private)
        self.peak_ws_max = max(self.peak_ws_max, peak_ws)


def _load_windows_api() -> dict[str, Any] | None:
    """延迟加载 Win32（psapi/kernel32/toolhelp32）；非 Windows 返回 ``None``。"""
    if sys.platform != "win32":
        return None
    import ctypes.wintypes as wintypes

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        """`psapi.h` 的 PROCESS_MEMORY_COUNTERS_EX（cb 必须等于 sizeof）。"""

        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    class PROCESSENTRY32W(ctypes.Structure):
        """`tlhelp32.h` 的 PROCESSENTRY32W（枚举进程名用，结构必须逐字段对齐）。"""

        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
        wintypes.DWORD,
    ]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    return {
        "kernel32": kernel32,
        "psapi": psapi,
        "counters": PROCESS_MEMORY_COUNTERS_EX,
        "entry": PROCESSENTRY32W,
        "dword": wintypes.DWORD,
        "handle": wintypes.HANDLE,
    }


def _process_names(api: dict[str, Any]) -> dict[int, str]:
    """一次 toolhelp 快照取出 ``pid → 可执行名（无 .exe）``。"""
    kernel32 = api["kernel32"]
    entry_cls = api["entry"]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    invalid = ctypes.c_void_p(-1).value
    names: dict[int, str] = {}
    if not snapshot or snapshot == invalid:
        return names
    try:
        entry = entry_cls()
        entry.dwSize = ctypes.sizeof(entry_cls)
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            exe = str(entry.szExeFile)
            names[int(entry.th32ProcessID)] = (
                exe[:-4] if exe.lower().endswith(".exe") else exe
            )
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return names


def _read_memory(api: dict[str, Any], pid: int) -> tuple[float, float, float] | None:
    """读一个进程的 ``(工作集, 私有, 峰值工作集)``，单位 MB；打不开返回 None。"""
    kernel32 = api["kernel32"]
    # PROCESS_QUERY_INFORMATION(0x0400) | PROCESS_VM_READ(0x0010)
    handle = kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        # 受限/受保护进程常见：退回 PROCESS_QUERY_LIMITED_INFORMATION(0x1000)
        handle = kernel32.OpenProcess(0x1000 | 0x0010, False, pid)
    if not handle:
        return None
    try:
        counters = api["counters"]()
        counters.cb = ctypes.sizeof(api["counters"])
        ok = api["psapi"].GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb,
        )
        if not ok:
            return None
        return (
            _mb(counters.WorkingSetSize),
            _mb(counters.PrivateUsage),
            _mb(counters.PeakWorkingSetSize),
        )
    finally:
        kernel32.CloseHandle(handle)


def _format_row(stamp: str, pid: int | str, name: str, ws: float | None,
                private: float | None, peak_ws: float | None) -> str:
    if ws is None or private is None or peak_ws is None:
        return f"{stamp:<8} {pid:>7}  {name:<{_MAX_NAME_WIDTH}} {'—':>11} {'—':>11} {'—':>14}"
    return (
        f"{stamp:<8} {pid:>7}  {name:<{_MAX_NAME_WIDTH}} {ws:>11.1f} "
        f"{private:>11.1f} {peak_ws:>14.1f}"
    )


def _percent_clip(name: str) -> str:
    if len(name) <= _MAX_NAME_WIDTH:
        return name
    return name[: _MAX_NAME_WIDTH - 1] + "…"


def _summary_line(stats: _Stats) -> str:
    mean_ws = stats.ws_sum / stats.samples if stats.samples else 0.0
    mean_private = stats.private_sum / stats.samples if stats.samples else 0.0
    return (
        f"PID {stats.pid} ({stats.name or '?'}): 采样 {stats.samples} 次 | "
        f"工作集 峰值 {stats.ws_max:.1f} MB / 均值 {mean_ws:.1f} MB | "
        f"私有 峰值 {stats.private_max:.1f} MB / 均值 {mean_private:.1f} MB | "
        f"峰值工作集(进程终身) {stats.peak_ws_max:.1f} MB"
    )


def main(argv: list[str] | None = None) -> int:
    # 控制台默认 GBK 会把中文表头打成 mojibake（reports/138 §3.1 同类事故；
    # 与 scripts/session_preflight.py、scripts/repo_integrity_guards.py 同款写法）。
    with contextlib.suppress(AttributeError, OSError):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="采样 Windows 进程内存（工作集/私有/峰值工作集，单位 MB）",
    )
    parser.add_argument("--pid", type=int, action="append", default=None,
                        help="目标 PID，可重复给多个")
    parser.add_argument("--name", default=None,
                        help="按进程名匹配（不含 .exe，大小写不敏感），如 python")
    parser.add_argument("--interval", type=float, default=2.0, help="采样间隔秒（默认 2）")
    parser.add_argument("--duration", type=float, default=60.0,
                        help="采样总时长秒（默认 60；给 0 = 一直采到 Ctrl+C）")
    parser.add_argument("--csv", type=Path, default=None, help="可选：逐行追加写入该 CSV")
    args = parser.parse_args(argv)

    if not args.pid and not args.name:
        parser.error("必须给 --pid 或 --name 之一")
    if args.interval <= 0 or args.duration < 0:
        parser.error("--interval 必须 > 0，--duration 必须 >= 0")
    target_name = (args.name or "").strip().lower()

    api = _load_windows_api()
    if api is None:
        print(
            "本脚本用 Windows 的 psapi.GetProcessMemoryInfo 采样，当前平台不可用。\n"
            "非 Windows 观测等价信息：`/proc/<pid>/status` 的 VmHWM(VmRSS) 或 "
            "`/usr/bin/time -v`；按平台无操作退出（退出码 0）。",
        )
        return 0

    csv_handle = None
    writer: csv.writer | None = None
    if args.csv is not None:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        csv_handle = args.csv.open("w", newline="", encoding=_CSV_ENCODING)
        writer = csv.writer(csv_handle)
        writer.writerow(["时间", "PID", "进程", "工作集(MB)", "私有(MB)", "峰值工作集(MB)"])
        csv_handle.flush()

    stats: dict[int, _Stats] = {}
    # 「合计」也是一条独立的**流式**序列：逐轮把本轮各进程相加后喂给同一种累加器，
    # 于是"合计的峰值"是"逐轮合计"的峰值（而不是各进程终身峰值再相加）。
    total_stats = _Stats(pid=0, name="合计")
    misses = 0
    rounds = 0
    started = time.monotonic()
    try:
        print(_TABLE_HEADER)
        while True:
            if args.duration and (time.monotonic() - started) >= args.duration:
                break
            stamp = datetime.now().strftime("%H:%M:%S")
            names = _process_names(api)
            targets = list(args.pid or [])
            if target_name:
                targets.extend(
                    pid for pid, name in names.items()
                    if name.lower() == target_name and pid not in targets
                )
            targets = sorted(set(targets))
            rows: list[tuple[int, str, float, float, float]] = []
            for pid in targets:
                name = _percent_clip(names.get(pid, "?"))
                memory = _read_memory(api, pid)
                if memory is None:
                    print(_format_row(stamp, pid, name, None, None, None))
                    continue
                stats.setdefault(pid, _Stats(pid=pid)).add(name, *memory)
                rows.append((pid, name, *memory))
                print(_format_row(stamp, pid, name, *memory))
                if writer is not None:
                    writer.writerow([stamp, pid, name, f"{memory[0]:.1f}",
                                     f"{memory[1]:.1f}", f"{memory[2]:.1f}"])
            readings = len(rows)
            if readings > 1:
                ws_now = sum(row[2] for row in rows)
                private_now = sum(row[3] for row in rows)
                peak_now = sum(row[4] for row in rows)
                total_stats.add("合计", ws_now, private_now, peak_now)
                print(_format_row(stamp, "合计", f"共 {readings} 个进程",
                                  ws_now, private_now, peak_now))
                if writer is not None:
                    writer.writerow([stamp, "TOTAL", f"{readings} procs",
                                     f"{ws_now:.1f}", f"{private_now:.1f}",
                                     f"{peak_now:.1f}"])
            if csv_handle is not None:
                csv_handle.flush()
            rounds += 1
            misses = 0 if readings else misses + 1
            if targets and misses >= _MAX_MISSES:
                print(f"\n连续 {_MAX_MISSES} 次取不到任何目标进程的内存读数（已退出或无权限），提前收工。")
                break
            if args.duration:
                remaining = args.duration - (time.monotonic() - started)
                if remaining <= 0:
                    break
                time.sleep(min(args.interval, remaining))
            else:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，出汇总。")
    finally:
        if csv_handle is not None:
            csv_handle.close()

    elapsed = time.monotonic() - started
    print(f"\n===== 汇总（采样 {rounds} 轮，历时 {elapsed:.1f}s）=====")
    if not stats:
        print("没有采到任何有效样本。")
        return 0
    live = [stats[pid] for pid in sorted(stats)]
    for entry in live:
        print(_summary_line(entry))
    if total_stats.samples:
        mean_ws = total_stats.ws_sum / total_stats.samples
        mean_private = total_stats.private_sum / total_stats.samples
        print(
            f"合计（{len(live)} 个进程逐轮相加）: 采样 {total_stats.samples} 轮 | "
            f"工作集 峰值 {total_stats.ws_max:.1f} MB / 均值 {mean_ws:.1f} MB | "
            f"私有 峰值 {total_stats.private_max:.1f} MB / 均值 {mean_private:.1f} MB"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
