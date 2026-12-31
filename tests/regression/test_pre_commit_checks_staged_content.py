"""reports/211：pre-commit 必须审核索引内容，不能把未暂存内容当成提交内容。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SH = shutil.which("sh")
GIT_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "VD_HOOK_NO_AUDIT": "1"}


def _run(
    repo: Path, *args: str, check: bool = True, audit: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **GIT_PROMPT}
    if audit:
        env["VD_HOOK_NO_AUDIT"] = "0"
    env["PATH"] = str(repo / ".tools") + os.pathsep + str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env.pop("SKIP_GATES", None)
    return subprocess.run(
        list(args), cwd=repo, env=env, text=True, encoding="utf-8", errors="replace",
        capture_output=True, check=check,
    )


@pytest.fixture
def staged_repo(tmp_path: Path) -> Path:
    if SH is None:
        pytest.skip("pre-commit 是 sh 脚本，需要 Git Bash/sh")
    (tmp_path / ".githooks").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "app").mkdir()
    (tmp_path / ".tools").mkdir()
    shutil.copy2(ROOT / ".githooks/pre-commit", tmp_path / ".githooks/pre-commit")
    (tmp_path / "docs/fact.md").write_text("OK\n", encoding="utf-8")
    (tmp_path / "app/demo.py").write_text("OK = True\n", encoding="utf-8")
    fake_ruff = tmp_path / ".tools/ruff"
    fake_ruff.write_text(
        '#!/bin/sh\nfor last do :; done\nif grep -q BAD "$last"; then\n'
        '  printf \' %s:1:1: F821 BAD staged source\\n\' "$last"\n  exit 1\nfi\n',
        encoding="utf-8",
    )
    fake_ruff.chmod(0o755)
    _write_checker(tmp_path, 'if "BAD" in Path("docs/fact.md").read_text():\n    print("[RG1] docs/fact.md:1 bad")\n    sys.exit(1)')
    _run(tmp_path, "git", "init", "-q")
    _run(tmp_path, "git", "config", "user.name", "audit-test")
    _run(tmp_path, "git", "config", "user.email", "audit@example.invalid")
    _run(tmp_path, "git", "add", ".")
    _run(tmp_path, "git", "commit", "-qm", "baseline")
    return tmp_path


def _write_checker(repo: Path, body: str) -> None:
    (repo / "scripts/check_rework_guards.py").write_text(
        "from pathlib import Path\nimport sys\n" + body + "\n", encoding="utf-8",
    )


def _stage(repo: Path, *paths: str) -> None:
    _run(repo, "git", "add", "--", *paths)


def _hook(repo: Path, *, audit: bool = False) -> subprocess.CompletedProcess[str]:
    assert SH is not None
    return _run(repo, SH, ".githooks/pre-commit", check=False, audit=audit)


def test_hook_reads_bad_index_not_unstaged_fix(staged_repo: Path) -> None:
    """索引 BAD / 工作区 OK：必须拦；旧钩子读工作区所以错误放行。"""
    (staged_repo / "docs/fact.md").write_text("BAD\n", encoding="utf-8")
    _stage(staged_repo, "docs/fact.md")
    (staged_repo / "docs/fact.md").write_text("OK\n", encoding="utf-8")
    result = _hook(staged_repo)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "docs/fact.md:1 bad" in result.stdout + result.stderr


def test_real_finding_cannot_be_escaped_by_traceback(staged_repo: Path) -> None:
    """reports/211：finding 优先于环境分类；任意 Traceback 不能洗白守卫。"""
    _write_checker(
        staged_repo,
        'print("[RG4] scripts/check_rework_guards.py:1 synthetic")\n'
        'print("Traceback (most recent call last):")\nprint("RuntimeError: boom")\nsys.exit(1)',
    )
    _stage(staged_repo, "scripts/check_rework_guards.py")
    result = _hook(staged_repo)
    assert result.returncode != 0, result.stdout + result.stderr


def test_ruff_reads_bad_index_not_unstaged_fix(staged_repo: Path) -> None:
    """ruff 也必须吃快照路径，而非只把收集到的暂存文件名读回工作区。"""
    (staged_repo / "app/demo.py").write_text("BAD = True\n", encoding="utf-8")
    _stage(staged_repo, "app/demo.py")
    (staged_repo / "app/demo.py").write_text("OK = True\n", encoding="utf-8")
    result = _hook(staged_repo)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "BAD staged source" in result.stdout + result.stderr


def test_unknown_guard_exception_blocks_instead_of_claiming_environment(staged_repo: Path) -> None:
    """守卫自身的未知异常没有合规判定；明确 SKIP 才能绕过，不能默认环境放行。"""
    _write_checker(staged_repo, 'raise RuntimeError("guard contract broken")')
    _stage(staged_repo, "scripts/check_rework_guards.py")
    assert _hook(staged_repo).returncode != 0


def test_explicit_missing_dependency_remains_fail_open(staged_repo: Path) -> None:
    """只有能明确识别的解释器/依赖缺失才保留环境降级，不误伤离线环境。"""
    _write_checker(
        staged_repo,
        'print("Traceback (most recent call last):")\n'
        'print("ModuleNotFoundError: No module named \'missing_dependency\'")\nsys.exit(1)',
    )
    _stage(staged_repo, "scripts/check_rework_guards.py")
    result = _hook(staged_repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "fail-open" in result.stdout + result.stderr


def test_explicit_fail_open_is_logged_for_post_audit(staged_repo: Path) -> None:
    """reports/221：fail-open 不是静默跳过；事后要能从 hook-skips.log 区分“没跑”。"""
    _write_checker(
        staged_repo,
        'print("ModuleNotFoundError: No module named \'missing_dependency\'")\nsys.exit(1)',
    )
    _stage(staged_repo, "scripts/check_rework_guards.py")
    result = _hook(staged_repo, audit=True)
    assert result.returncode == 0, result.stdout + result.stderr
    log = staged_repo / ".git/hook-skips.log"
    assert log.exists(), "环境性放行必须留下记录，不能只打印到 stderr"
    body = log.read_text(encoding="utf-8")
    assert "fail-open:" in body, body
    assert "staged=" in body, body


def test_linked_worktree_fail_open_logs_to_common_git_dir(
    staged_repo: Path, tmp_path: Path,
) -> None:
    """linked worktree 的 --git-dir 在 .git/worktrees/<name>；审计日志要落公共 .git。"""
    if SH is None:
        pytest.skip("pre-commit 是 sh 脚本，需要 Git Bash/sh")
    worktree = tmp_path / "linked"
    _run(staged_repo, "git", "worktree", "add", "-q", "-b", "linked-audit", str(worktree))
    _write_checker(
        worktree,
        'print("ModuleNotFoundError: No module named \'missing_dependency\'")\nsys.exit(1)',
    )
    _run(worktree, "git", "add", "scripts/check_rework_guards.py")
    result = _run(worktree, SH, ".githooks/pre-commit", check=False, audit=True)
    assert result.returncode == 0, result.stdout + result.stderr
    log = staged_repo / ".git/hook-skips.log"
    assert log.exists(), "linked worktree 的 fail-open 记录也必须进公共 git dir"
    assert "fail-open:" in log.read_text(encoding="utf-8")
    own_git_dir = _run(
        worktree, "git", "rev-parse", "--path-format=absolute", "--git-dir",
    ).stdout.strip()
    assert not (Path(own_git_dir) / "hook-skips.log").exists()


def test_project_module_missing_in_index_is_not_environment(staged_repo: Path) -> None:
    """索引删了项目模块 = 代码损坏，不是本机缺第三方依赖。"""
    _write_checker(
        staged_repo,
        'print("Traceback (most recent call last):")\n'
        'print("ModuleNotFoundError: No module named \'app.core.indicators.new_domain\'")\nsys.exit(1)',
    )
    _stage(staged_repo, "scripts/check_rework_guards.py")
    assert _hook(staged_repo).returncode != 0


def test_project_symbol_import_failure_is_not_environment(staged_repo: Path) -> None:
    """改名为不存在的导出符号也必须阻断，不能只挡 ModuleNotFoundError。"""
    _write_checker(
        staged_repo,
        'print("Traceback (most recent call last):")\n'
        'print("ImportError: cannot import name \'derived_snapshot_domains\' '
        'from \'app.core.indicators.calculator\'")\nsys.exit(1)',
    )
    _stage(staged_repo, "scripts/check_rework_guards.py")
    assert _hook(staged_repo).returncode != 0


def test_nonstandard_guard_exit_code_does_not_fake_environment(staged_repo: Path) -> None:
    """非 1 / 非超时的未知结果也没有合规证明，不能默认放行。"""
    _write_checker(staged_repo, "sys.exit(2)")
    _stage(staged_repo, "scripts/check_rework_guards.py")
    assert _hook(staged_repo).returncode != 0


def test_staged_guard_deletion_cannot_skip_checks(staged_repo: Path) -> None:
    """即使工作区也删了检查器，仍须从索引快照发现缺失，而不是跳过。"""
    _run(staged_repo, "git", "rm", "--", "scripts/check_rework_guards.py")
    result = _hook(staged_repo)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "缺少反返工检查器" in result.stdout + result.stderr


def test_merge_commit_runs_same_gate_and_blocks(staged_repo: Path) -> None:
    """reports/221：两分支各自绿，合并结果违规；pre-merge-commit 必须跑同一份门禁。"""
    if SH is None:
        pytest.skip("pre-merge-commit 是 sh 脚本，需要 Git Bash/sh")
    shutil.copy2(ROOT / ".githooks/pre-merge-commit", staged_repo / ".githooks/pre-merge-commit")
    (staged_repo / ".githooks/pre-commit").chmod(0o755)
    (staged_repo / ".githooks/pre-merge-commit").chmod(0o755)
    # 让守卫只在“两份文件同时存在”的合并结果上失败：分支各自提交仍然通过。
    _write_checker(
        staged_repo,
        'from pathlib import Path\n'
        'if Path("docs/a.md").exists() and Path("docs/b.md").exists():\n'
        '    print("[RG1] docs/a.md:1 both present")\n'
        '    sys.exit(1)',
    )
    _run(staged_repo, "git", "add", "scripts/check_rework_guards.py")
    _run(staged_repo, "git", "commit", "-qm", "checker expects one branch file")
    base_branch = _run(staged_repo, "git", "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    _run(staged_repo, "git", "checkout", "-qb", "branch-a")
    (staged_repo / "docs/a.md").write_text("A\n", encoding="utf-8")
    _run(staged_repo, "git", "add", "docs/a.md")
    _run(staged_repo, "git", "commit", "-qm", "branch a file")

    _run(staged_repo, "git", "checkout", "-q", base_branch)
    _run(staged_repo, "git", "checkout", "-qb", "branch-b")
    (staged_repo / "docs/b.md").write_text("B\n", encoding="utf-8")
    _run(staged_repo, "git", "add", "docs/b.md")
    _run(staged_repo, "git", "commit", "-qm", "branch b file")
    # 合到已有 a 的分支上：合并结果会同时含 a 与 b，才是两条各自绿的线合起来违规。
    _run(staged_repo, "git", "checkout", "-q", "branch-a")

    _run(staged_repo, "git", "config", "core.hooksPath", ".githooks")
    result = _run(
        staged_repo, "git", "merge", "--no-ff", "-q", "-m", "merge-b", "branch-b",
        check=False,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "both present" in result.stdout + result.stderr
    merges = _run(staged_repo, "git", "rev-list", "--merges", "--count", "HEAD").stdout.strip()
    assert merges == "0", "门禁失败时不能先留下合并提交"
