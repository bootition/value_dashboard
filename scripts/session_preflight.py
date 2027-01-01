"""会话开工自检 —— `AGENTS W4` 的执行器。

## 为什么需要它

`AGENTS W8`（并行 agent 文件租约）在 2026-11-22 那次事故**之前就已经写着**，双方也都
自认为遵守了（各自只改自己需要的文件、都按路径 `git add`），仍然出事。按本仓库自己的判据
「只改出口表现 = 延期付款」，一条没有执行器的规则等于没有规则（`reports/144` §3）。

本脚本把「开工前该侦察什么」变成可执行判据：**看一眼这个仓库现在有没有第二方在动。**

## 检查项与对应事故

| 检查 | 触发 | 事故 |
|---|---|---|
| 工作区有未提交改动 | `git status --porcelain` 非空 | 改动被别人的 `commit -a` 吸走（`reports/144` C1） |
| 存在其他 worktree | `git worktree list` 多于 1 条 | 同上 + 构建产物互相覆盖（C6） |
| 别人的 pytest 在跑 | 进程命令行含 `pytest` 且不是本进程树 | 我方 S1 preflight 反复 `Python process state changed`（C3） |
| 8765 端口被占 | TCP 探测 | `freeze S1`（C4） |

## 用法

::

    uv run --locked python scripts/session_preflight.py           # 人读
    uv run --locked python scripts/session_preflight.py --json    # 机器读
    uv run --locked python scripts/session_preflight.py --allow-port 8765   # 明知是我自己起的

退出码：``0`` = PASS/WARN（可以开工）、``2`` = BLOCK（先处理，别动手）。

## 设计纪律

- **只读**：不修改工作区任何文件，不启动服务，不写库。
- **fail-open**：某项探测本身失败（没有 git、取不到进程表）时降级成 WARN，
  绝不因为工具坏了把人锁死——与 `.githooks/pre-commit` 的原则 3 一致。
- **纯函数 + 注入**：每个判断都是「拿字符串/布尔 → 返回 Check」，真实采集只在 `main()`
  里做，所以 `tests/regression/test_session_preflight.py` 不需要真的去开进程占端口。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 产品默认端口（`config/default.yaml` 的 `web.port`）。S1 包装器的 freeze 判据用的是硬编码
#: 8765（`scripts/s1-path-preflight.ps1:362`），这里保持一致，见 KB §21 T3。
DEFAULT_WEB_PORT = 8765

PASS, WARN, BLOCK = "PASS", "WARN", "BLOCK"
_SEVERITY = {PASS: 0, WARN: 1, BLOCK: 2}

@dataclass
class Check:
    name: str
    status: str
    detail: str
    next_step: str = ""

    def render(self) -> str:
        icon = {PASS: "✅", WARN: "⚠️ ", BLOCK: "🛑"}[self.status]
        line = f"{icon} {self.status:<5} {self.name}：{self.detail}"
        if self.next_step:
            line += f"\n          → {self.next_step}"
        return line


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    @property
    def status(self) -> str:
        return max((c.status for c in self.checks), key=lambda s: _SEVERITY[s], default=PASS)

    @property
    def exit_code(self) -> int:
        return 2 if self.status == BLOCK else 0


# ─── 纯判断（可单测，不碰真实系统）─────────────────────────────────────


def check_working_tree(porcelain: str | None) -> Check:
    """工作区有未提交改动 → 说明可能有另一个写者，或你上次没提交完。

    刻意只给 WARN 不给 BLOCK：单会话「写到一半重启」也会看到脏工作区，
    这一项的价值是**让人当场确认"这是谁的"**，而不是武断拦死。
    """
    if porcelain is None:
        return Check("工作区", WARN, "取不到 git 状态（不是 git 仓库或无权限），降级放行")
    changed = [
        line for line in porcelain.splitlines()
        # porcelain 的 XY 两列中任一非空格即脏；`!!` 是被忽略文件，不算工作改动。
        if len(line) >= 2 and line[:2] not in {"  ", "!!"}
    ]
    if not changed:
        return Check("工作区", PASS, "干净")
    preview = "、".join(line[3:].strip() for line in changed[:5])
    more = f" 等 {len(changed)} 个文件" if len(changed) > 5 else ""
    return Check(
        "工作区",
        WARN,
        f"有 {len(changed)} 个未提交改动（{preview}{more}）",
        "确认是不是你自己的；不是就先提交/询问，别在别人的未完成改动上开工（reports/144 C1）",
    )


#: 人读输出只作为旧调用方的兼容输入；长路径的分隔符可能只有一个空格，
#: 因此不以列宽定界，而以行尾 sha + branch/detached 定界。
_WORKTREE_LINE = re.compile(
    r"^(?P<path>.+?)\s+(?P<sha>[0-9a-f]{7,})(?:\s+\[.*\]|\s+\(detached HEAD\))$"
)


def _worktree_paths(worktree_list: str) -> list[str]:
    """从 Git 的 porcelain（首选）或人类可读输出抽出有序 worktree 路径。"""
    porcelain = [
        line.removeprefix("worktree ")
        for line in worktree_list.splitlines()
        if line.startswith("worktree ")
    ]
    if porcelain:
        return porcelain
    paths: list[str] = []
    for line in worktree_list.splitlines():
        match = _WORKTREE_LINE.match(line.strip())
        if match:
            paths.append(match.group("path").strip().strip('"'))
    return paths


def _same_path(left: str, right: str) -> bool:
    """Windows 大小写不敏感 + 斜杠方向不同，比较前统一归一化。"""
    def norm(value: str) -> str:
        text = os.path.normcase(os.path.realpath(value.replace("\\", "/"))).replace("\\", "/")
        return text.rstrip("/")
    return norm(left) == norm(right)


def check_worktrees(worktree_list: str | None, *, current_root: str | None = None) -> Check:
    """只有「在主工作树里还看见别的 worktree」才 BLOCK。

    2026-11-22 修正：原实现只要 worktree 数 > 1 就 BLOCK —— 于是**一旦你按 W4 真的
    建了自己的私有 worktree，它就永久 BLOCK 你**（把自己也算成"别人"）。
    这会让规则执行器自相矛盾：照做反而开不了工。
    正确语义：
    * 只有当**前目录就是主工作树**、且存在额外 worktree 时才 BLOCK（你还没隔离）；
    * 若当前目录已在某个**非主** worktree 内（= W4 已满足），直接 PASS，其余 worktree 只作信息展示。
    """
    if worktree_list is None:
        return Check("worktree", WARN, "取不到 worktree 列表，降级放行")
    # porcelain 每个 worktree 含 HEAD/branch 等多行，只把 worktree 行当条目计数。
    porcelain = [line for line in worktree_list.splitlines() if line.startswith("worktree ")]
    entries = porcelain or [line for line in worktree_list.splitlines() if line.strip()]
    if len(entries) <= 1:
        return Check("worktree", PASS, "只有主工作树")

    paths = _worktree_paths(worktree_list)
    primary, others = (paths[0], paths[1:]) if paths else (None, [])

    if current_root and primary and any(
        _same_path(current_root, path) for path in others
    ):
        return Check(
            "worktree",
            PASS,
            f"已在私有 worktree 内（W4 已满足）：{current_root}"
            + (f"；另有 {len(others)} 个 worktree（知情即可）" if others else ""),
        )

    preview = "、".join(entries[1:4])
    return Check(
        "worktree",
        BLOCK,
        f"存在 {len(entries) - 1} 个额外 worktree：{preview}",
        "你还在主工作树里。按 AGENTS W4 建自己的 worktree（create_worktree）后再开工，"
        "不要在共享树上和别的会话叠加",
    )


def check_git_hooks(info: dict[str, object] | None) -> Check:
    """自动门禁是否真的武装：只配了 hooksPath 但缺 pre-merge 仍算半装。"""
    if not info or not info.get("configured"):
        return Check(
            "Git钩子", WARN, "core.hooksPath 未配置或读取失败；提交/合并门禁未武装",
            "安装：sh scripts/install-git-hooks.sh（或 scripts/install-git-hooks.ps1）",
        )
    if not info.get("path_matches"):
        return Check(
            "Git钩子", WARN,
            f"core.hooksPath={info.get('configured')!r} 未指向本仓库 .githooks；钩子可能未生效",
            "安装/重装：sh scripts/install-git-hooks.sh",
        )
    missing = [
        label for label, key in (("pre-commit", "pre_commit"), ("pre-merge-commit", "pre_merge_commit"))
        if not info.get(key)
    ]
    if missing:
        return Check(
            "Git钩子", WARN, f"半装：core.hooksPath 指向 .githooks，但缺 {'、'.join(missing)}",
            "安装/重装：sh scripts/install-git-hooks.sh",
        )
    return Check("Git钩子", PASS, "core.hooksPath=.githooks，pre-commit / pre-merge-commit 均存在")


def check_port(port: int, *, open_: bool) -> Check:
    """8765 被监听 → S1 包装器会直接 freeze，跑不了全量回归。"""
    if not open_:
        return Check("端口", PASS, f"{port} 空闲")
    return Check(
        "端口",
        BLOCK,
        f"{port} 已有服务在监听",
        f"S1 包装器会报 freeze S1。要么等它停，要么用 --allow-port {port} 声明是自己起的，"
        "要么只跑定向用例（AGENTS W6）",
    )


#: 进程命令行里出现这些就认为是 pytest（裸跑或包装器内层）。
_PYTEST_RE = re.compile(r"(?:^|\s)-m\s+pytest\b|[/\\]pytest(?:\.exe)?\b")


def check_foreign_pytest(processes: list[str] | None, *, own_pid: int | None = None) -> Check:
    """别处有 pytest 在跑 → 它会污染 S1 preflight 的「Python 进程集合」采样。"""
    if processes is None:
        return Check("pytest", WARN, "取不到进程表，降级放行")
    running = [cmd for cmd in processes if _PYTEST_RE.search(cmd)]
    if not running:
        return Check("pytest", PASS, "没有其他 pytest 在跑")
    # basetemp 带着运行目录，用它当「谁在跑」的指纹
    temps: list[str] = []
    for cmd in running:
        match = re.search(r"--basetemp[= ]+(\S+)", cmd)
        if match:
            temps.append(match.group(1).strip('"\''))
    temps = sorted(set(temps))
    detail = f"有 {len(running)} 个 pytest 进程在跑"
    if temps:
        detail += f"（basetemp: {'、'.join(temps[:3])}）"
    return Check(
        "pytest",
        BLOCK,
        detail,
        "它会让 S1 preflight 报 `Python process state changed`。等它跑完，或确认那是你自己的进程",
    )


# ─── 真实采集（只在 main 里调用）───────────────────────────────────────


def _run(args: list[str]) -> str | None:
    """跑一条只读命令；失败返回 None（由调用方降级成 WARN）。"""
    try:
        completed = subprocess.run(
            args, cwd=PROJECT_ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def collect_porcelain() -> str | None:
    return _run(["git", "status", "--porcelain"])


def collect_worktrees() -> str | None:
    # core.quotePath=false：否则非 ASCII 路径会被转义成 æ…
    # 那样 check_worktrees 的"当前目录是不是我的 worktree"永远比不中 → 永久 BLOCK。
    # porcelain 以 `worktree <path>` 单行给路径；人读表格在长路径下只有一个分隔空格，
    # 2026-12-13 的真实 worktree 因此解析漏掉自己、把已隔离会话永久 BLOCK。
    return _run(["git", "-c", "core.quotePath=false", "worktree", "list", "--porcelain"])


def collect_toplevel() -> str | None:
    """当前所在工作树的根目录（用来判断「我是不是已经在私有 worktree 里」）。"""
    output = _run(["git", "rev-parse", "--show-toplevel"])
    return output.rstrip("\r\n") if output else None


def collect_git_hooks() -> dict[str, object] | None:
    """读取 core.hooksPath 与两个门禁钩子的文件状态；未配置/读取失败返回 None。"""
    configured = _run(["git", "config", "--get", "core.hooksPath"])
    if configured is None:
        return None
    value = configured.strip()
    top = collect_toplevel() or str(PROJECT_ROOT)
    target = Path(value)
    if not target.is_absolute():
        target = Path(top) / target
    expected = Path(top) / ".githooks"
    try:
        same = target.resolve() == expected.resolve()
    except OSError:
        same = False
    return {
        "configured": value,
        "path_matches": same,
        "pre_commit": (target / "pre-commit").is_file(),
        "pre_merge_commit": (target / "pre-merge-commit").is_file(),
    }


def collect_python_processes() -> list[str] | None:
    """取本机 Python 进程的命令行。只在本脚本自己启动时调用。"""
    if os.name == "nt":
        output = _run([
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_Process -Filter \"Name like '%python%'\" "
            "| Select-Object -ExpandProperty CommandLine",
        ])
        return None if output is None else [line for line in output.splitlines() if line.strip()]
    output = _run(["ps", "-eo", "args"])
    if output is None:
        return None
    return [line for line in output.splitlines() if "python" in line.lower()]


def probe_port(port: int, *, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def check_db_write_lease() -> Check:
    """正式库写租约（reports/147）：有别的会话正在写库 → BLOCK。

    为什么算 BLOCK 而不是 WARN：写正式库是**互斥**操作，不是"注意一下"就行的。
    租约由 `scripts/session_lease.py` 维护，文件在 `<data>/.locks/db-write.lease.json`。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import session_lease
    except Exception:  # noqa: BLE001 - 租约模块缺失不该让自检崩掉
        return Check("写租约", WARN, "租约探测不可用；不知道是否有人持有，不能宣称无人持有")

    lease = session_lease._read_lease()
    if lease is None:
        return Check("写租约", PASS, "正式库无人持有写租约")
    state, detail = session_lease._lease_state(lease)
    if state == "active":
        return Check(
            "写租约",
            BLOCK,
            f"另一个会话正在写正式库：{detail}",
            "别写 data/：用 scripts/session_lease.py enqueue 登记排队，或等对方 release",
        )
    return Check("写租约", WARN, f"残留的失效租约（{detail}），可直接 acquire 回收")


#: 临时目录预算（`reports/149`：%TEMP% 到 107 GB 时全量回归列出 50 个
#: `No space left on device`，看起来像代码塌了）。低于这些值就提前拦，别等爆。
TEMP_SCRATCH_WARN_GB = 5.0
TEMP_SCRATCH_BLOCK_GB = 15.0

#: 卷级余量硬门禁（`reports/225`：2027-01-01 D 只剩约 3 GB 时本检查却返回 PASS）。
#: 临时根只覆盖一种泄漏；全盘余量由这里统一判定，探测失败按 BLOCK（未知≠安全）。
DISK_FREE_WARN_GB = 30.0
DISK_FREE_BLOCK_GB = 15.0

#: 整个 `%TEMP%` 的预算：owned scratch 再小，别的程序/手搓目录也可能把盘塞满。
TEMP_TOTAL_WARN_GB = 15.0
TEMP_TOTAL_BLOCK_GB = 25.0


def collect_disk_usage(anchors: list[Path] | None = None) -> dict[str, dict[str, object]]:
    """按卷汇总真实可用空间；默认覆盖当前仓库与 `%TEMP%` 所在卷。

    anchor 用真实存在的路径而不是拼一个不存在的祖先目录：Windows 上
    `shutil.disk_usage()` 对不存在的路径会抛 FileNotFoundError（`watch_service.py:294` 同教训）。
    """
    if anchors is None:
        anchors = [PROJECT_ROOT, Path(tempfile.gettempdir())]
    volumes: dict[str, dict[str, object]] = {}
    for anchor in anchors:
        path = Path(anchor)
        usage = shutil.disk_usage(path)
        resolved = path.resolve()
        label = resolved.drive or str(resolved.anchor) or "root"
        volumes[label] = {
            "anchor": str(path),
            "free_bytes": int(usage.free),
            "total_bytes": int(usage.total),
        }
    return volumes


def check_disk_headroom(
    volumes: dict[str, dict[str, object]] | None = None,
    *,
    required_bytes: int = 0,
) -> Check:
    """卷级硬容量门禁：未知/探测失败一律 BLOCK，不能等磁盘满了靠测试报错才发现。

    `required_bytes` 是某个操作要用的额外余量（调用方应把对象大小与安全余量
    一起传入）；它只收紧 BLOCK，不会放宽 15 GB 的绝对底线。
    """
    if volumes is None:
        try:
            volumes = collect_disk_usage()
        except Exception as error:  # noqa: BLE001 - 测不到余量不能当作安全
            return Check(
                "磁盘余量",
                BLOCK,
                f"探测失败（{error}）：未知不等于安全",
                "先修好磁盘探测/路径，再重试；不要绕过磁盘门禁",
            )
    if not volumes:
        return Check("磁盘余量", BLOCK, "没有可检查的卷：未知不等于安全", "先检查磁盘探测路径")

    floor = DISK_FREE_BLOCK_GB * (1024 ** 3)
    warn = DISK_FREE_WARN_GB * (1024 ** 3)
    blocked = False
    warned = False
    parts: list[str] = []
    for label, raw in sorted(volumes.items()):
        try:
            free = float(raw["free_bytes"])
            total = float(raw["total_bytes"])
        except Exception as error:  # noqa: BLE001 - 数值坏了同样是未知
            return Check(
                "磁盘余量", BLOCK, f"{label} 读数不可用（{error}）：未知不等于安全",
                "先修好磁盘探测，再重试",
            )
        parts.append(f"{label} 可用 {free / (1024 ** 3):.1f}/{total / (1024 ** 3):.1f} GB")
        if free < floor or (required_bytes > 0 and free < required_bytes):
            blocked = True
        elif free < warn:
            warned = True

    detail = "；".join(parts)
    detail += f"。阈值 BLOCK<{DISK_FREE_BLOCK_GB:g} GB / WARN<{DISK_FREE_WARN_GB:g} GB"
    if required_bytes > 0:
        detail += f"；本次任务需≥{required_bytes / (1024 ** 3):.1f} GB"
    if blocked:
        return Check(
            "磁盘余量",
            BLOCK,
            detail,
            "先释放/归档旧大件并登记保留依据；禁止自动删有保留期限产物，也不要跳过门禁",
        )
    if warned:
        return Check(
            "磁盘余量",
            WARN,
            detail,
            "余量已低于预警线：先收尾/归档旧大件，再启动会大量写盘的任务",
        )
    return Check("磁盘余量", PASS, detail)


def check_temp_hygiene(stats: dict[str, float] | None = None) -> Check:
    """靶向测试/探针留下的临时根不该无限堆积。

    这条检查存在的原因很具体：`reports/149` 里 `%TEMP%` 涨到 107 GB，
    全量回归以 50 个 `OSError: No space left on device` 收场 ——
    **症状长得像代码坏了**，谁都先去怀疑刚才的改动，白花一轮。
    真正的原因是手搓的运行根（`mktemp -d` + `--basetemp`）跑完不删。

    所以把它变成开工前就能看见的数字：超过阈值就提示去清，并给出**一条**命令。
    """
    if stats is None:
        try:
            # 本脚本常以 `scripts/xxx.py` 直接运行，此时 sys.path[0] 是 `scripts/`；
            # 把同目录加进去后直接 `import temp_hygiene` 最稳（不依赖 packages/命名空间包布局）。
            scripts_dir = str(Path(__file__).resolve().parent)
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import temp_hygiene

            stats = temp_hygiene.usage()
        except Exception as error:  # noqa: BLE001 - 探测失败必须降级放行（fail-open）
            return Check("临时目录", WARN, f"探测失败（{error}），降级放行")

    try:
        scratch_gb = stats["scratch_bytes"] / (1024 ** 3)
        total_gb = stats["temp_root_bytes"] / (1024 ** 3)
        scratch_dirs = int(stats["scratch_dirs"])
    except Exception as error:  # noqa: BLE001 - 探测值坏了也必须降级放行
        return Check("临时目录", WARN, f"探测值不可用（{error}），降级放行")
    detail = (
        f"%TEMP% 合计 {total_gb:.1f} GB；"
        f"其中我们造的运行根 {scratch_gb:.1f} GB / {scratch_dirs} 个"
    )
    hint = (
        "清理：`uv run --locked python scripts/temp_hygiene.py "
        "--older-than-minutes 60 --execute`（历史手搓的可加 --include-legacy）"
    )
    total_thresholds = (
        f"（总 TEMP 阈值 BLOCK≥{TEMP_TOTAL_BLOCK_GB:g} GB / WARN≥{TEMP_TOTAL_WARN_GB:g} GB）"
    )
    if scratch_gb >= TEMP_SCRATCH_BLOCK_GB or total_gb >= TEMP_TOTAL_BLOCK_GB:
        return Check(
            "临时目录", BLOCK, detail + total_thresholds,
            f"owned scratch 已超 {TEMP_SCRATCH_BLOCK_GB:g} GB 或 TEMP 总量已超 "
            f"{TEMP_TOTAL_BLOCK_GB:g} GB。{hint}",
        )
    if scratch_gb >= TEMP_SCRATCH_WARN_GB or total_gb >= TEMP_TOTAL_WARN_GB:
        return Check(
            "临时目录", WARN, detail + total_thresholds,
            f"owned scratch 已超 {TEMP_SCRATCH_WARN_GB:g} GB 或 TEMP 总量已超 "
            f"{TEMP_TOTAL_WARN_GB:g} GB。{hint}",
        )
    return Check("临时目录", PASS, detail)


def build_report(
    *, port: int = DEFAULT_WEB_PORT, allow_port: bool = False, required_bytes: int = 0,
) -> Report:
    port_check = check_port(port, open_=probe_port(port))
    if allow_port and port_check.status == BLOCK:
        port_check = Check("端口", WARN, f"{port} 有服务在监听（已声明为自己所起）")
    return Report(checks=[
        check_working_tree(collect_porcelain()),
        check_worktrees(collect_worktrees(), current_root=collect_toplevel()),
        check_git_hooks(collect_git_hooks()),
        check_foreign_pytest(collect_python_processes()),
        port_check,
        check_db_write_lease(),
        check_disk_headroom(required_bytes=required_bytes),
        check_temp_hygiene(),
    ])


def main(argv: list[str] | None = None) -> int:
    with contextlib.suppress(AttributeError, OSError):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="会话开工自检（AGENTS W4 的执行器）")
    parser.add_argument("--port", type=int, default=DEFAULT_WEB_PORT)
    parser.add_argument(
        "--allow-port", action="store_true",
        help="8765 是你自己起的服务：把 BLOCK 降级为 WARN",
    )
    parser.add_argument(
        "--disk-only", action="store_true",
        help="只检查卷级磁盘余量（给包装器/备份入口调用）",
    )
    parser.add_argument(
        "--require-bytes", type=int, default=0,
        help="本次任务声明的额外磁盘余量（字节，含安全余量）；只收紧门禁",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.require_bytes < 0:
        parser.error("--require-bytes 不能为负")
    if args.disk_only:
        report = Report(checks=[
            check_disk_headroom(required_bytes=args.require_bytes),
        ])
    else:
        report = build_report(
            port=args.port, allow_port=args.allow_port, required_bytes=args.require_bytes,
        )

    if args.json:
        print(json.dumps({
            "status": report.status,
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail, "next_step": c.next_step}
                for c in report.checks
            ],
        }, ensure_ascii=False, indent=2))
        return report.exit_code

    for check in report.checks:
        print(check.render())
    print()
    if report.status == BLOCK:
        print("🛑 结论：BLOCK —— 先解决上面带 🛑 的项再动手。")
        print("   规则出处：AGENTS W4（共享资源私有化）／W6（磁盘余量硬门禁）／reports/144、reports/225。")
    elif report.status == WARN:
        print("⚠️  结论：WARN —— 可以开工，但先确认上面 ⚠️ 的项归属。")
    else:
        print("✅ 结论：PASS —— 没有检测到第二方活动，可以开工。")
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
