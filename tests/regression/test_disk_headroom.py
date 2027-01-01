"""卷级磁盘余量硬门禁与规则接线（reports/225）。

2027-01-01 现场：D 只剩约 3 GB，`session_preflight` 仍返回 PASS，因为旧检查只量
owned `%TEMP%` 根。这里钉住：低余量必须 BLOCK、探测失败不能放行、任务余量声明、
全量模板的卷检查、以及 s1 包装器里被 TAB 写坏的自动清扫路径。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
GB = 1024 ** 3


def _load(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_vd_disk_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


preflight = _load("session_preflight")


def _volumes(c_free_gb: float, d_free_gb: float) -> dict[str, dict[str, object]]:
    return {
        "C:": {"free_bytes": c_free_gb * GB, "total_bytes": 299.05 * GB},
        "D:": {"free_bytes": d_free_gb * GB, "total_bytes": 652.87 * GB},
    }


def test_disk_headroom_blocks_the_current_incident_shape() -> None:
    check = preflight.check_disk_headroom(_volumes(61.2, 3.0))
    assert check.status == preflight.BLOCK
    assert "D:" in check.detail and "C:" in check.detail
    assert check.next_step, "BLOCK 必须给出可读的下一步"


def test_disk_headroom_warns_at_30gb_and_blocks_at_15gb() -> None:
    assert preflight.check_disk_headroom(_volumes(61.0, 14.9)).status == preflight.BLOCK
    assert preflight.check_disk_headroom(_volumes(61.0, 15.1)).status == preflight.WARN
    assert preflight.check_disk_headroom(_volumes(24.9, 45.0)).status == preflight.WARN
    assert preflight.check_disk_headroom(_volumes(30.1, 30.1)).status == preflight.PASS


def test_required_bytes_is_a_tighter_floor_not_a_weaker_one() -> None:
    assert preflight.check_disk_headroom(
        _volumes(61.0, 32.0), required_bytes=39.4 * GB,
    ).status == preflight.BLOCK
    assert preflight.check_disk_headroom(
        _volumes(61.0, 45.0), required_bytes=39.4 * GB,
    ).status == preflight.PASS
    assert preflight.check_disk_headroom(
        _volumes(61.0, 14.0), required_bytes=1 * GB,
    ).status == preflight.BLOCK


def test_missing_or_bad_volume_readings_are_not_safe() -> None:
    assert preflight.check_disk_headroom({}).status == preflight.BLOCK
    check = preflight.check_disk_headroom({"D:": {}})
    assert check.status == preflight.BLOCK
    assert "未知不等于安全" in check.detail


def test_disk_probe_error_blocks_instead_of_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_path):  # noqa: ANN001
        raise OSError("access denied")

    monkeypatch.setattr(preflight.shutil, "disk_usage", boom)
    check = preflight.check_disk_headroom()
    assert check.status == preflight.BLOCK
    assert "未知不等于安全" in check.detail


def test_build_report_actually_attaches_disk_headroom(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "collect_porcelain", lambda: "")
    monkeypatch.setattr(preflight, "collect_worktrees", lambda: "/repo abc1234 [main]\n")
    monkeypatch.setattr(preflight, "collect_toplevel", lambda: "/repo")
    monkeypatch.setattr(preflight, "collect_python_processes", lambda: [])
    monkeypatch.setattr(preflight, "probe_port", lambda port: False)
    monkeypatch.setattr(
        preflight, "check_db_write_lease",
        lambda: preflight.Check("写租约", preflight.PASS, ""),
    )
    monkeypatch.setattr(
        preflight, "check_disk_headroom",
        lambda **kwargs: preflight.Check("磁盘余量", preflight.BLOCK, "D: low"),
    )
    monkeypatch.setattr(
        preflight, "check_temp_hygiene",
        lambda stats=None: preflight.Check("临时目录", preflight.PASS, ""),
    )
    monkeypatch.setattr(
        preflight, "collect_git_hooks",
        lambda: {
            "configured": ".githooks", "path_matches": True,
            "pre_commit": True, "pre_merge_commit": True,
        },
    )

    report = preflight.build_report()
    assert report.status == preflight.BLOCK
    assert "磁盘余量" in [check.name for check in report.checks]


def test_disk_only_cli_exits_2_with_json_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        preflight, "check_disk_headroom",
        lambda **kwargs: preflight.Check("磁盘余量", preflight.BLOCK, "D: low"),
    )
    code = preflight.main(["--disk-only", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["status"] == preflight.BLOCK
    assert [item["name"] for item in payload["checks"]] == ["磁盘余量"]


def test_total_temp_is_also_budgeted_even_when_owned_scratch_is_small() -> None:
    stats = {
        "temp_root_bytes": 18.0 * GB,
        "temp_root_dirs": 10.0,
        "scratch_bytes": 0.2 * GB,
        "scratch_dirs": 1.0,
    }
    assert preflight.check_temp_hygiene(stats).status == preflight.WARN
    stats["temp_root_bytes"] = 26.0 * GB
    assert preflight.check_temp_hygiene(stats).status == preflight.BLOCK


def test_s1_wrapper_hygiene_path_is_clean_and_disk_gate_is_present() -> None:
    source = (PROJECT_ROOT / "scripts" / "s1-pytest.ps1").read_text(encoding="utf-8")
    line = next(line for line in source.splitlines() if "$hygiene = Join-Path" in line)
    expected = 'Join-Path $projectRoot "scripts' + chr(92) + 'temp_hygiene.py"'
    assert chr(9) not in source, "s1 包装器源码不得再含会把路径写坏的 TAB"
    assert expected in line
    assert (PROJECT_ROOT / "scripts" / "temp_hygiene.py").is_file()
    assert "session_preflight.py" in source
    assert "--disk-only" in source
    assert "--require-bytes" in source
    assert "$hygieneExit -ne 0" in source
    assert "temp_hygiene 退出码" in source
    assert "自动清扫未确认成功" in source
    assert "[WARN] temp_hygiene 调用失败" in source
