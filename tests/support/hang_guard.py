"""用例级硬超时守卫（2026-12-02，reports/202 §8.2）。

事故：2026-12-02 三个 `scoped_pytest.py` 进程**卡了 40+ 分钟**（无输出、无文件
改动、内存 1.3–1.7 GB），只能人工强杀。审计结论：仓库**没有任何 pytest 超时**
（`pytest-timeout` 不在依赖里），所以"卡住"和"慢"在 CI 里不可区分。

这里用标准库实现一条等价能力：`HangGuard` 在用例开始时起一个 `threading.Timer`，
到时先进程内 `faulthandler.dump_traceback(all_threads=True)` 打印**全部线程栈**
（定位用），再 `os._exit(97)` 结束进程（`scoped_pytest.py` 会把它当失败上报）。

为什么不用 `pytest-timeout`：加依赖要改 `uv.lock`，而这条守卫零依赖、行为等价。
超时秒数由 `VD_TEST_TIMEOUT` 控制（默认 300s，`0` 表示关闭）。
"""

from __future__ import annotations

import faulthandler
import os
import sys
import threading
from collections.abc import Callable

#: 默认超时（秒）。最慢的真实用例约 190s（全库体检类），留足余量。
DEFAULT_TIMEOUT_SECONDS = 300.0
#: 被守卫强制终止时的退出码（`scoped_pytest.py` 视为失败）。
EXIT_CODE = 97


def configured_timeout() -> float:
    """读 `VD_TEST_TIMEOUT`；非法值/缺省 → 默认；``0`` → 关闭守卫。"""
    raw = os.environ.get("VD_TEST_TIMEOUT")
    if raw is None or raw.strip() == "":
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return max(0.0, value)


def default_abort(nodeid: str, timeout: float) -> None:
    """打印全部线程栈后硬退出（默认动作）。"""
    faulthandler.dump_traceback(all_threads=True)
    sys.stderr.write(
        f"\n[vd-test-timeout] 用例 {nodeid} 超过 {timeout:.0f}s 未结束，"
        f"已强制终止进程（栈见上）。用 VD_TEST_TIMEOUT=0 可关闭该守卫。\n"
    )
    sys.stderr.flush()
    os._exit(EXIT_CODE)


class HangGuard:
    """一条用例的硬超时。`start()` 之后必须 `cancel()`（正常结束路径）。"""

    def __init__(
        self,
        nodeid: str,
        *,
        timeout: float | None = None,
        on_abort: Callable[[str, float], None] = default_abort,
    ) -> None:
        self.nodeid = nodeid
        self.timeout = configured_timeout() if timeout is None else max(0.0, timeout)
        self._on_abort = on_abort
        self._timer: threading.Timer | None = None

    @property
    def armed(self) -> bool:
        return self._timer is not None

    def start(self) -> None:
        if self.timeout <= 0:
            return
        timer = threading.Timer(self.timeout, self._on_abort, args=(self.nodeid, self.timeout))
        timer.daemon = True
        timer.start()
        self._timer = timer

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def __enter__(self) -> HangGuard:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.cancel()
