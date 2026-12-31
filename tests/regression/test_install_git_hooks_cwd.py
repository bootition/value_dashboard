"""reports/221：PowerShell 安装器定位仓库必须按脚本所在目录，不能按调用者 CWD。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh")
SH = shutil.which("sh")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, encoding="utf-8", errors="replace",
        capture_output=True, check=False,
    )


@pytest.mark.skipif(PWSH is None, reason="需要 PowerShell 7（pwsh）")
def test_powershell_installer_does_not_touch_cwd_repo(tmp_path: Path) -> None:
    """旧脚本从别的 worktree 运行会把那个仓库的 hooksPath 卸载掉（review 实测）。"""
    script_repo = tmp_path / "script-repo"
    other_repo = tmp_path / "other-repo"
    for repo in (script_repo, other_repo):
        repo.mkdir()
        assert _git(repo, "init", "-q").returncode == 0
        assert _git(repo, "config", "core.hooksPath", ".githooks").returncode == 0

    (script_repo / "scripts").mkdir()
    script = script_repo / "scripts/install-git-hooks.ps1"
    shutil.copy2(ROOT / "scripts/install-git-hooks.ps1", script)

    result = subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-File", str(script), "-Uninstall"],
        cwd=other_repo, text=True, encoding="utf-8", errors="replace",
        capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # 脚本仓库：hooksPath 被卸载；调用者 CWD 仓库：不受影响。
    assert _git(script_repo, "config", "--local", "--get", "core.hooksPath").returncode != 0
    assert _git(other_repo, "config", "--local", "--get", "core.hooksPath").stdout.strip() == ".githooks"


@pytest.mark.skipif(SH is None, reason="需要 Git Bash/sh")
def test_shell_installer_checks_both_hooks_before_setting_path(tmp_path: Path) -> None:
    """缺 pre-merge 时 sh 不能先写 hooksPath 再失败（否则正常合并绕过门禁）。"""
    repo = tmp_path / "missing-premerge"
    repo.mkdir()
    assert _git(repo, "init", "-q").returncode == 0
    (repo / "scripts").mkdir()
    (repo / ".githooks").mkdir()
    shutil.copy2(ROOT / "scripts/install-git-hooks.sh", repo / "scripts/install-git-hooks.sh")
    shutil.copy2(ROOT / ".githooks/pre-commit", repo / ".githooks/pre-commit")
    result = subprocess.run(
        [SH, "scripts/install-git-hooks.sh"], cwd=repo, text=True, encoding="utf-8",
        errors="replace", capture_output=True, check=False,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert _git(repo, "config", "--local", "--get", "core.hooksPath").returncode != 0
