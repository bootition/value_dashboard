"""会话开工自检回归（`AGENTS W4` 的执行器，`reports/144`）。

守住的底线
----------
1. **它会失败**：每一项在「有第二方活动」的输入下必须返回 BLOCK，干净输入返回 PASS ——
   `reports/125` 的教训是「守卫空转 24 小时」比没有守卫更坏，所以每条判据都要有正反两例；
2. **脏工作区只 WARN 不 BLOCK**：单会话写到一半重启也会看到脏工作区，武断拦死会把人逼去绕过；
3. **fail-open**：探测本身失败（不是 git 仓库 / 取不到进程表）降级成 WARN 且退出码仍为 0，
   绝不因为工具坏了把仓库锁死（与 `.githooks/pre-commit` 原则 3 一致）；
4. **RG10 抓得到 U+FFFD**，且**本仓库自身**必须是干净的（含门禁脚本自己 —— 它一度写字面
   替换字符而自我引爆）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO / "scripts"


def _load(name: str):
    """按文件路径加载维护脚本（`scripts/` 不是包，不能按名字 import）。"""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


preflight = _load("session_preflight")
guards = _load("repo_integrity_guards")

REPLACEMENT = chr(0xFFFD)


# ─── 1. 工作区 ─────────────────────────────────────────────────────


def test_clean_working_tree_passes() -> None:
    check = preflight.check_working_tree("")
    assert check.status == preflight.PASS


def test_dirty_working_tree_warns_with_file_names() -> None:
    porcelain = " M app/core/update.py\n?? app/web/api/blacklist.py\n"
    check = preflight.check_working_tree(porcelain)
    assert check.status == preflight.WARN, "脏工作区只 WARN：单会话写到一半也算脏，不能武断 BLOCK"
    assert "app/core/update.py" in check.detail
    assert check.next_step, "必须告诉人下一步做什么"


def test_staged_then_modified_and_unmerged_codes_are_dirty() -> None:
    """porcelain 不是只有 M/A/D 单字母：MM/AM/RM/AA/T/DD 同样是未提交状态（review 实测）。"""
    for status in ("MM a.py", "AM b.py", "RM c.py", "AA d.py", "T  e.py", "DD f.py"):
        check = preflight.check_working_tree(status + "\n")
        assert check.status == preflight.WARN, (status, check)
    assert preflight.check_working_tree("!! ignored.py\n").status == preflight.PASS


def test_missing_git_status_fails_open() -> None:
    """取不到 git 状态不是「仓库脏」的证据，不能因此拦人。"""
    check = preflight.check_working_tree(None)
    assert check.status == preflight.WARN
    assert check.status != preflight.BLOCK


# ─── 2. worktree ───────────────────────────────────────────────────


def test_single_worktree_passes() -> None:
    listing = "/repo  abc1234 [fix/audit-remediation]\n"
    assert preflight.check_worktrees(listing).status == preflight.PASS


def test_额外_worktree_必须_block() -> None:
    listing = (
        "/repo  abc1234 [main]\n"
        "/repo/.worktrees/agent-2  def5678 [feat/x]\n"
    )
    check = preflight.check_worktrees(listing)
    assert check.status == preflight.BLOCK
    assert "agent-2" in check.detail


def test_已经在私有_worktree_内时必须_pass() -> None:
    """2026-11-22 修正：原实现只要 worktree 数 > 1 就 BLOCK ——

    于是**一旦按 W4 真的建了自己的私有 worktree，执行器就永久 BLOCK 你**（把自己也算成别人）。
    照做反而开不了工，是典型的"执行器自相矛盾"，会把人逼去 `--no-verify` 式绕过。
    """
    listing = (
        "/repo  abc1234 [main]\n"
        "/repo/.worktrees/agent-2  def5678 [feat/x]\n"
    )
    check = preflight.check_worktrees(listing, current_root="/repo/.worktrees/agent-2")
    assert check.status == preflight.PASS, "已在私有 worktree 内 = W4 已满足，不该 BLOCK"
    assert "私有 worktree" in check.detail


def test_仍在主工作树时看见额外_worktree_必须_block() -> None:
    """隔离没做就开工 —— 这才是真正该拦的情形。"""
    listing = (
        "/repo  abc1234 [main]\n"
        "/repo/.worktrees/agent-2  def5678 [feat/x]\n"
    )
    check = preflight.check_worktrees(listing, current_root="/repo")
    assert check.status == preflight.BLOCK


def test_worktree_路径带空格也能解析() -> None:
    """`git worktree list` 是「路径 + 两个以上空格 + sha」；路径本身可能含空格。

    解析错了会导致"当前目录永远比不中"→ 永久 BLOCK，所以这条也要钉住。
    """
    listing = (
        "/d/Mr.Q/my repo  abc1234 [main]\n"
        "/d/Mr.Q/my repo/.worktrees/agent-2  def5678 [feat/x]\n"
    )
    assert preflight._worktree_paths(listing) == [
        "/d/Mr.Q/my repo",
        "/d/Mr.Q/my repo/.worktrees/agent-2",
    ]
    check = preflight.check_worktrees(
        listing, current_root="/d/Mr.Q/my repo/.worktrees/agent-2"
    )
    assert check.status == preflight.PASS


def test_worktree_长中文路径只有一个分隔空格也能识别() -> None:
    """reports/211：真实长 worktree 让人读表格退化成单空格分隔，旧正则漏掉自己。"""
    current = "D:/Mr.Q/掌控经济/value-dashboard/.agents/worktrees/audit-rework-onboarding-architecture"
    listing = (
        "D:/Mr.Q/掌控经济/value-dashboard  9e79510 [fix/audit-remediation]\n"
        f"{current} 9e79510 [audit-rework-onboarding-architecture]\n"
    )
    assert preflight._worktree_paths(listing)[-1] == current
    assert preflight.check_worktrees(listing, current_root=current).status == preflight.PASS


def test_worktree_porcelain保留POSIX路径尾随空格(monkeypatch) -> None:
    """POSIX 允许尾随空白；只有移除 `worktree ` 前缀，不能顺手 strip 路径。"""
    current = "/tmp/agent trailing-space "
    listing = f"worktree /repo\nHEAD abc1234\n\nworktree {current}\nHEAD def5678\n"
    assert preflight._worktree_paths(listing)[-1] == current
    assert preflight.check_worktrees(listing, current_root=current).status == preflight.PASS

    def fake_run(args: list[str]) -> str:
        return current + "\n" if args[:2] == ["git", "rev-parse"] else listing

    monkeypatch.setattr(preflight, "_run", fake_run)
    check = preflight.check_worktrees(
        preflight.collect_worktrees(), current_root=preflight.collect_toplevel(),
    )
    assert check.status == preflight.PASS, check


def test_db_lease_probe_unavailable_never_claims_nobody_holds_it(monkeypatch) -> None:
    """reports/211：探测失败=未知，不是"正式库无人持有"。"""
    monkeypatch.setitem(sys.modules, "session_lease", None)
    check = preflight.check_db_write_lease()
    assert check.status == preflight.WARN
    assert check.status != preflight.PASS


def test_worktree_采集使用porcelain且不把元数据算作额外工作树(monkeypatch) -> None:
    """reports/211：机器格式必须覆盖采集端，不能只修一个脱离真实命令的解析夹具。"""
    commands: list[list[str]] = []
    primary = "D:/Mr.Q/掌控经济/value-dashboard"
    current = f"{primary}/.agents/worktrees/a long agent branch"

    def fake_run(args: list[str]) -> str:
        commands.append(args)
        if args[:2] == ["git", "rev-parse"]:
            return current
        assert args[-1] == "--porcelain", "人读表格的长路径列宽不稳定，不能重新退回解析它"
        return (
            f"worktree {primary}\nHEAD 9e795101ec63650742cf43820290abf46870f4e8\n"
            "branch refs/heads/fix/audit-remediation\n\n"
            f"worktree {current}\nHEAD 9e795101ec63650742cf43820290abf46870f4e8\n"
            "branch refs/heads/audit-rework-onboarding-architecture\n"
        )

    monkeypatch.setattr(preflight, "_run", fake_run)
    check = preflight.check_worktrees(
        preflight.collect_worktrees(), current_root=preflight.collect_toplevel()
    )
    assert check.status == preflight.PASS, check
    assert "另有 1 个 worktree" in check.detail
    assert any(command[-1] == "--porcelain" for command in commands)


def _hooks(configured: str = ".githooks", *, matches: bool = True,
           pre_commit: bool = True, pre_merge: bool = True) -> dict[str, object]:
    return {
        "configured": configured,
        "path_matches": matches,
        "pre_commit": pre_commit,
        "pre_merge_commit": pre_merge,
    }


def test_git_hooks_ready_passes() -> None:
    check = preflight.check_git_hooks(_hooks())
    assert check.status == preflight.PASS
    assert "pre-commit" in check.detail and "pre-merge-commit" in check.detail


def test_git_hooks_unset_or_probe_failure_never_pass(monkeypatch) -> None:  # noqa: ANN001
    assert preflight.check_git_hooks(None).status == preflight.WARN
    assert preflight.check_git_hooks(_hooks(configured=None, matches=False)).status == preflight.WARN
    monkeypatch.setattr(preflight, "_run", lambda _args: None)
    assert preflight.collect_git_hooks() is None
    assert preflight.check_git_hooks(preflight.collect_git_hooks()).status == preflight.WARN


def test_git_hooks_wrong_path_or_half_install_warns() -> None:
    wrong = preflight.check_git_hooks(_hooks("hooks", matches=False))
    assert wrong.status == preflight.WARN
    assert "未指向本仓库 .githooks" in wrong.detail
    half = preflight.check_git_hooks(_hooks(pre_merge=False))
    assert half.status == preflight.WARN
    assert "半装" in half.detail and "pre-merge-commit" in half.detail
    assert "install-git-hooks" in half.next_step
    none = preflight.check_git_hooks(_hooks(pre_commit=False, pre_merge=False))
    assert none.status == preflight.WARN and "pre-commit" in none.detail


# ─── 3. 端口 ───────────────────────────────────────────────────────


def test_free_port_passes() -> None:
    assert preflight.check_port(8765, open_=False).status == preflight.PASS


def test_occupied_port_blocks_because_s1_freezes() -> None:
    check = preflight.check_port(8765, open_=True)
    assert check.status == preflight.BLOCK
    assert "freeze" in check.next_step.lower() or "S1" in check.next_step


# ─── 4. 别人的 pytest ──────────────────────────────────────────────


def test_no_pytest_running_passes() -> None:
    assert preflight.check_foreign_pytest([]).status == preflight.PASS


def test_foreign_pytest_blocks_and_reports_basetemp() -> None:
    """这条正是 `reports/144` C3：别人的裸 pytest 让本会话的 S1 preflight 反复失败。"""
    processes = [
        r"C:\Python314\python.exe -m pytest --basetemp D:/vdtest-1/pytest-tmp tests/regression/x.py",
    ]
    check = preflight.check_foreign_pytest(processes)
    assert check.status == preflight.BLOCK
    assert "D:/vdtest-1/pytest-tmp" in check.detail


def test_auto_update_child_is_not_mistaken_for_pytest() -> None:
    """自动更新子进程 / Web 服务不是 pytest，不能误报。"""
    processes = [
        r"D:\proj\.venv\Scripts\python.exe -m app.cli.main data auto-update run",
        r"D:\proj\.venv\Scripts\python.exe -m uvicorn app.web.main:app",
    ]
    assert preflight.check_foreign_pytest(processes).status == preflight.PASS


def test_unavailable_process_table_fails_open() -> None:
    assert preflight.check_foreign_pytest(None).status == preflight.WARN


# ─── 5. 汇总与退出码 ───────────────────────────────────────────────


def test_report_exit_code_is_2_only_when_blocked() -> None:
    ok = preflight.Report(checks=[
        preflight.Check("a", preflight.PASS, ""),
        preflight.Check("b", preflight.WARN, ""),
    ])
    assert ok.status == preflight.WARN
    assert ok.exit_code == 0, "WARN 不该阻断开工"

    blocked = preflight.Report(checks=[
        preflight.Check("a", preflight.WARN, ""),
        preflight.Check("b", preflight.BLOCK, ""),
    ])
    assert blocked.status == preflight.BLOCK
    assert blocked.exit_code == 2


# ─── 6. RG10：仓库不得含 U+FFFD ────────────────────────────────────


def test_rg10_detects_replacement_char(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text(f"# {REPLACEMENT} broken\n", encoding="utf-8")
    findings = guards.check_no_replacement_char(tmp_path)
    assert len(findings) == 1
    assert findings[0].rule == "RG10"
    assert "app.py" in findings[0].path


def test_rg10_reports_the_line_number(tmp_path: Path) -> None:
    target = tmp_path / "doc.md"
    target.write_text(f"ok\nok\nbad {REPLACEMENT}\n", encoding="utf-8")
    findings = guards.check_no_replacement_char(tmp_path)
    assert len(findings) == 1
    assert "L3" in findings[0].key


def test_rg10_ignores_clean_files_and_vendored_dirs(tmp_path: Path) -> None:
    (tmp_path / "clean.py").write_text("print('ok')\n", encoding="utf-8")
    vendored = tmp_path / "node_modules"
    vendored.mkdir()
    (vendored / "dep.js").write_text(f"// {REPLACEMENT}\n", encoding="utf-8")
    assert guards.check_no_replacement_char(tmp_path) == []


def test_rg10_is_registered_in_checks() -> None:
    """门禁必须真的挂在 CHECKS 上，否则永远不会被跑（reports/125 的同型失败）。"""
    names = [label for label, _ in guards.CHECKS]
    assert any("RG10" in name for name in names), names


def test_repository_itself_has_no_replacement_char() -> None:
    """本仓库必须自洽：包括门禁脚本自己（它一度写字面替换字符而自我引爆）。"""
    findings = guards.check_no_replacement_char(_REPO)
    assert findings == [], "\n".join(f.render() for f in findings)
