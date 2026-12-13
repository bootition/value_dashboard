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


def _run(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **GIT_PROMPT}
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


def _hook(repo: Path) -> subprocess.CompletedProcess[str]:
    assert SH is not None
    return _run(repo, SH, ".githooks/pre-commit", check=False)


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
