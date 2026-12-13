"""外部服务守护 `scripts/watch_service.py` 的回归测试。

守住的是 2026-12-01/02 那两起"没人发现":
`reports/199` §1（Web 进程 75 分钟不写日志无人知）+ 12-02 长更新
（`/api/health` 503、更新子进程 45 分钟+ 还在跑）。

这些用例全部在 `tmp_path` 里造假日志、用 monkeypatch 换掉 HTTP/进程探针，
**不连真实服务、不碰 `data/` 正式库**。重点是把"阈值判定"钉死：

1. 全部正常 → 退出码 0、`SUMMARY` fail=0；
2. 心跳 30 分钟前 → `heartbeat` FAIL、退出码 1；
3. `app-fallback.log` 存在 → WARN 且退出码仍 0；
4. 更新中但日志 40 分钟没动 → `update-progress` FAIL（有进程没进展，最难发现）；
5. 更新已跑 300 分钟 → `update-cycle` FAIL（卡死/长跑）；
6. health 503 → `health` WARN 且**不是** FAIL、退出码 0（更新期间降级是已知行为）；
7. 更新锁还在 + 子进程日志 40 分钟没动 → `child-stall` FAIL（只看 mtime，
   不依赖"开始/完成"文案；锁在 + 日志刚写 → OK）。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import watch_service  # noqa: E402  # scripts/ 不是包，按仓库既有做法直接挂 sys.path

FAKE_PID = 424242
HEALTH_PAYLOAD = {"status": "ok", "version": "0.1.0", "frontend_build": "d40e68c7"}


# --------------------------------------------------------------------------- #
# 造假环境的工具
# --------------------------------------------------------------------------- #
@dataclass
class FakeEnv:
    data_dir: Path
    heartbeat_log: Path
    fallback_log: Path
    update_log: Path
    watchdog_log: Path
    watchdog_latest: Path


@pytest.fixture
def env(tmp_path: Path) -> FakeEnv:
    logs = tmp_path / "data" / "logs"
    logs.mkdir(parents=True)
    return FakeEnv(
        data_dir=tmp_path / "data",
        heartbeat_log=logs / "start.log",
        fallback_log=logs / "app-fallback.log",
        update_log=logs / "auto-update-child.log",
        watchdog_log=logs / "watchdog.log",
        watchdog_latest=logs / "watchdog-latest.json",
    )

@pytest.fixture(autouse=True)
def isolate_latest_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """外部环境的覆盖变量也不能让测试写出本次 tmp_path。"""
    monkeypatch.delenv("VD_WATCHDOG_LATEST_PATH", raising=False)


def stamp(minutes_ago: float, now: datetime) -> str:
    """应用日志的时间戳格式：`2026-12-02 17:20:42,059`（本地时间、毫秒）。"""
    return (now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S") + ",059"


def write_log(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def heartbeat_line(minutes_ago: float, now: datetime, pid: int = 140600) -> str:
    return (
        f"{stamp(minutes_ago, now)} [INFO] app.core.log_setup: "
        f"[heartbeat] pid={pid} threads=4 运行中"
    )


def update_start_line(minutes_ago: float, now: datetime) -> str:
    return f"{stamp(minutes_ago, now)} [INFO] app.core.update: 开始增量更新 (PRD §7.3)"


def update_done_line(minutes_ago: float, now: datetime, result: str = "success") -> str:
    return f"{stamp(minutes_ago, now)} [INFO] app.core.update: 增量更新完成: {result}"


def progress_line(minutes_ago: float, now: datetime) -> str:
    return f"{stamp(minutes_ago, now)} [INFO] app.core.update: 进度 prices 120/5000"


def age_file(path: Path, minutes_ago: float, now: datetime) -> None:
    """把文件 mtime 拨回过去（模拟"进程还在、日志不动"）。"""
    target = (now - timedelta(minutes=minutes_ago)).timestamp()
    os.utime(path, (target, target))


def hold_update_lock(env: FakeEnv, *, pid: int = FAKE_PID) -> Path:
    """假造"更新锁存在且属主活着"。

    路径与 app 侧 `exclusive_update` 的 `.value-dashboard.update.lock` 一致；
    写 pid 是为了让 `child-stall` 的存活判定走 `process_exists`（由
    `patch_probes` 换成假结果），不真查本机进程表。
    """
    lock = env.data_dir / watch_service.UPDATE_LOCK_FILENAME
    lock.write_text(f"pid={pid}\ntime=0\n", encoding="utf-8")
    return lock


def patch_probes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    health: tuple[int | None, dict, str] = (200, dict(HEALTH_PAYLOAD), ""),
    pid_alive: bool = True,
) -> list[int]:
    """换掉真探针：HTTP 不发请求、进程查表返回假结果。返回被查过的 PID 列表。"""
    queried: list[int] = []

    def fake_probe_health(url: str, timeout: float) -> tuple[int | None, dict, str]:
        return health

    def fake_process_exists(pid: int) -> bool:
        queried.append(pid)
        return pid_alive and pid == FAKE_PID

    monkeypatch.setattr(watch_service, "probe_health", fake_probe_health)
    monkeypatch.setattr(watch_service, "process_exists", fake_process_exists)
    return queried


def base_args(env: FakeEnv, *extra: str) -> list[str]:
    return [
        "--data-dir",
        str(env.data_dir),
        "--pid",
        str(FAKE_PID),
        "--min-free-gb",
        "0",
        *extra,
    ]


def run(capsys: pytest.CaptureFixture[str], args: list[str]) -> tuple[int, str]:
    code = watch_service.main(args)
    return code, capsys.readouterr().out


def run_json(capsys: pytest.CaptureFixture[str], args: list[str]) -> tuple[int, dict]:
    code, out = run(capsys, args + ["--json"])
    return code, json.loads(out)


def statuses(report: dict) -> dict[str, str]:
    return {item["name"]: item["status"] for item in report["checks"]}


def healthy_world(env: FakeEnv, now: datetime) -> None:
    """一个"什么都没坏"的最小现场：心跳新鲜、上一轮更新已收官、无兜底日志。"""
    write_log(
        env.heartbeat_log,
        [
            heartbeat_line(5, now),
            heartbeat_line(1, now),
        ],
    )
    write_log(
        env.update_log,
        [
            update_start_line(30, now),
            progress_line(28, now),
            update_done_line(12, now, "partial"),
        ],
    )


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
def test_all_healthy_reports_zero_and_exits_zero(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """1) 全部正常 → 退出码 0、SUMMARY fail=0，且 watchdog.log 追加了一行 JSON。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch)

    code, out = run(capsys, base_args(env))

    assert code == 0, out
    assert "SUMMARY: ok=9 warn=0 fail=0" in out, out
    assert "FAIL" not in out, out
    entry = json.loads(env.watchdog_log.read_text(encoding="utf-8").strip())
    assert entry["summary"]["fail"] == 0
    assert entry["checks"]["heartbeat"] == "OK"
    assert entry["ts"]  # 每行都带时间戳


def test_latest_report_atomically_persists_healthy_fact(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """latest 是最新事实快照：全 OK 才 healthy，同目录临时文件完成后 replace。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch)
    replacements: list[tuple[Path, Path]] = []
    real_replace = watch_service.os.replace

    def recording_replace(source, destination) -> None:
        replacements.append((Path(source), Path(destination)))
        real_replace(source, destination)

    monkeypatch.setattr(watch_service.os, "replace", recording_replace)

    code, _ = run_json(capsys, base_args(env))

    assert code == 0
    latest = json.loads(env.watchdog_latest.read_text(encoding="utf-8"))
    assert set(latest) == {"schema_version", "check_at", "health", "issues", "action", "source"}
    assert latest["schema_version"] == 1
    assert datetime.strptime(latest["check_at"], "%Y-%m-%d %H:%M:%S")
    assert latest["health"] == "healthy"
    assert latest["issues"] == []
    assert latest["action"] is None
    assert latest["source"] == "watch_service.py"
    temporary, destination = replacements[-1]
    assert destination == env.watchdog_latest
    assert temporary.parent == destination.parent
    assert temporary.suffix == ".tmp"
    assert not temporary.exists()
    assert list(env.watchdog_latest.parent.glob("watchdog-latest.json.*.tmp")) == []

@pytest.mark.parametrize(
    ("restart_ok", "expected_action"),
    [(True, "restart"), (False, "restart-failed")],
)
def test_latest_report_exposes_warn_fail_and_fix_result(
    env: FakeEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restart_ok: bool,
    expected_action: str,
) -> None:
    """WARN/FAIL 都是 issues；--fix 的两种结果与检查发生时间一起持久化。"""
    now = datetime.now()
    healthy_world(env, now)
    write_log(env.fallback_log, [f"{stamp(1, now)} [WARNING] stderr 链路已降级"])
    patch_probes(monkeypatch, health=(None, {}, "URLError: connection refused"))
    monkeypatch.setattr(
        watch_service,
        "restart_service",
        lambda options: (restart_ok, "fake restart result"),
    )

    code, _ = run_json(capsys, base_args(env, "--fix"))

    assert code == 1
    latest = json.loads(env.watchdog_latest.read_text(encoding="utf-8"))
    assert latest["health"] == "degraded"
    assert latest["action"] == expected_action
    issues = {item["name"]: item for item in latest["issues"]}
    assert issues["health"]["status"] == "FAIL"
    assert issues["fallback-log"]["status"] == "WARN"
    assert set(issues["health"]) == {"name", "status", "message", "evidence"}


def test_latest_report_path_can_be_overridden_for_isolated_runs(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """VD_WATCHDOG_LATEST_PATH 指向另一临时位置，默认路径不被写入。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch)
    override = env.data_dir / "isolated" / "visible-watchdog.json"
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(override))

    code, _ = run_json(capsys, base_args(env))

    assert code == 0
    assert json.loads(override.read_text(encoding="utf-8"))["health"] == "healthy"
    assert not env.watchdog_latest.exists()


def test_latest_report_replace_failure_is_not_healthy_or_silent(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """反向用例：replace 失败须退出 1、输出错误、保留旧件且清理临时文件。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch)
    previous = {
        "schema_version": 1,
        "check_at": "2026-01-01 00:00:00",
        "health": "healthy",
        "issues": [],
        "action": None,
        "source": "watch_service.py",
    }
    write_log(env.watchdog_latest, [json.dumps(previous)])

    def deny_replace(source, destination) -> None:
        raise OSError("simulated atomic replace denial")

    monkeypatch.setattr(watch_service.os, "replace", deny_replace)

    code = watch_service.main([*base_args(env), "--json"])
    captured = capsys.readouterr()
    report = json.loads(captured.out)

    assert code == 1
    assert report["summary"]["fail"] == 0  # 失败来自报告通道，不篡改原 9 项检查。
    assert report["exit_code"] == 1
    assert len(report["persistence_errors"]) == 1
    assert "simulated atomic replace denial" in report["persistence_errors"][0]
    assert "FAIL" in captured.err
    assert "simulated atomic replace denial" in captured.err
    assert json.loads(env.watchdog_latest.read_text(encoding="utf-8")) == previous
    assert list(env.watchdog_latest.parent.glob("watchdog-latest.json.*.tmp")) == []
    entry = json.loads(env.watchdog_log.read_text(encoding="utf-8").strip())
    assert "simulated atomic replace denial" in entry["latest_report_error"]


def test_health_only_does_not_replace_full_latest_fact(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """单项临时排查不能把未检查的其余八项写成假健康。"""
    patch_probes(monkeypatch)
    previous = {
        "schema_version": 1,
        "check_at": "2026-01-01 00:00:00",
        "health": "degraded",
        "issues": [{"name": "heartbeat", "status": "FAIL", "message": "old", "evidence": {}}],
        "action": None,
        "source": "watch_service.py",
    }
    write_log(env.watchdog_latest, [json.dumps(previous)])

    code, report = run_json(capsys, base_args(env, "--health-only"))

    assert code == 0
    assert report["summary"]["total"] == 1
    assert json.loads(env.watchdog_latest.read_text(encoding="utf-8")) == previous


def test_stale_heartbeat_fails_and_exits_one(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """2) 心跳停在 30 分钟前（应用内守护也死了）→ heartbeat FAIL、退出码 1。"""
    now = datetime.now()
    healthy_world(env, now)
    write_log(env.heartbeat_log, [heartbeat_line(60, now), heartbeat_line(30, now)])
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))

    assert code == 1
    assert statuses(report)["heartbeat"] == "FAIL"
    assert report["summary"]["fail"] == 1
    evidence = report["checks"][1]["evidence"]
    assert evidence["threshold_min"] == 12.0
    assert 29 <= evidence["age_min"] <= 31


def test_fallback_log_is_warn_only(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """3) app-fallback.log 存在 → WARN（stderr 链路死过一次），退出码仍是 0。"""
    now = datetime.now()
    healthy_world(env, now)
    write_log(
        env.fallback_log,
        [
            f"{stamp(90, now)} [WARNING] [日志链路失效] stderr 重定向不再增长",
            f"{stamp(89, now)} [INFO] [heartbeat] pid=140600 threads=4 运行中",
            f"{stamp(84, now)} [INFO] [heartbeat] pid=140600 threads=4 运行中",
        ],
    )
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))

    assert code == 0
    assert statuses(report)["fallback-log"] == "WARN"
    assert report["summary"] == {"ok": 8, "warn": 1, "fail": 0, "total": 9}
    tail = next(item for item in report["checks"] if item["name"] == "fallback-log")
    assert len(tail["evidence"]["tail"]) == 3
    # 兜底文件里的心跳都老过主日志 → 判定"主链路看起来已恢复"，WARN 才可行动。
    assert tail["evidence"]["heartbeat_source"].endswith("start.log")
    assert "主链路看起来已恢复" in tail["message"]


def test_update_running_without_progress_fails(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """4) 更新"运行中"但子进程日志 40 分钟没动 → update-progress FAIL。

    这是最难发现的那种卡死：进程/端口都在、心跳也正常，只有进展没了。
    """
    now = datetime.now()
    healthy_world(env, now)
    write_log(
        env.update_log,
        [
            update_start_line(45, now),
            progress_line(41, now),
        ],
    )
    age_file(env.update_log, 40, now)
    # reports/202 §6：是否在运行以**更新锁**为准（日志缺收尾行不代表还在跑），
    # 所以这里必须真造一把"属主活着"的锁，才是"进程在、进展没了"的现场。
    hold_update_lock(env, pid=FAKE_PID)
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)

    assert code == 1
    assert observed["update-progress"] == "FAIL"
    assert observed["update-cycle"] == "OK"  # 45 分钟还没到 240 分钟上限
    # 同一现场两条判据都会响（by design）：update-progress 看"日志不动"，
    # child-stall 看"锁还在 + 日志 mtime 停更"。两条都 FAIL 是预期的冗余。
    assert observed["child-stall"] == "FAIL"
    assert report["summary"]["fail"] == 2
    progress = next(item for item in report["checks"] if item["name"] == "update-progress")
    assert progress["evidence"]["threshold_min"] == 20.0
    assert progress["evidence"]["mtime_age_min"] >= 39


def test_child_stall_fails_when_lock_is_held_and_log_is_frozen(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """e-1) 更新锁还在 + 子进程日志 40 分钟没动 → child-stall FAIL。

    这是 H1 的现场：子进程活着（锁在），`wait()` 永不返回，日志一行不加。
    只看 mtime，不需要日志文本里出现"开始增量更新"。
    """
    now = datetime.now()
    healthy_world(env, now)
    write_log(
        env.update_log,
        [
            update_start_line(45, now),
            progress_line(41, now),
        ],
    )
    age_file(env.update_log, 40, now)
    hold_update_lock(env)
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)
    stall = next(item for item in report["checks"] if item["name"] == "child-stall")

    assert code == 1
    assert observed["child-stall"] == "FAIL"
    assert "更新子进程在跑但" in stall["message"]
    assert "没有任何输出" in stall["message"]
    assert stall["evidence"]["threshold_min"] == 25.0
    assert stall["evidence"]["mtime_age_min"] >= 39
    assert stall["evidence"]["active_locks"], "锁还在的事实必须进证据"


def test_child_stall_ok_when_log_was_written_recently(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """e-2) 更新锁还在 + 子进程日志 2 分钟前刚写 → child-stall OK（别误报）。"""
    now = datetime.now()
    healthy_world(env, now)
    write_log(
        env.update_log,
        [
            update_start_line(30, now),
            progress_line(2, now),
        ],
    )
    age_file(env.update_log, 2, now)
    hold_update_lock(env)
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)
    stall = next(item for item in report["checks"] if item["name"] == "child-stall")

    assert code == 0
    assert observed["child-stall"] == "OK"
    assert "刚有输出" in stall["message"]
    assert 1 <= stall["evidence"]["mtime_age_min"] <= 3


def test_child_stall_ignores_stale_lock_whose_owner_is_dead(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """e-3) 锁文件是崩溃残留（属主 PID 已死）→ 不算"在跑"，不误报卡死。"""
    now = datetime.now()
    healthy_world(env, now)
    age_file(env.update_log, 40, now)
    hold_update_lock(env, pid=FAKE_PID + 1)  # patch_probes 只认 FAKE_PID 活着
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)

    assert code == 0
    assert observed["child-stall"] == "OK"


def test_update_cycle_over_limit_fails(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """5) 更新已跑 300 分钟（> --max-cycle-min 240）→ update-cycle FAIL。"""
    now = datetime.now()
    healthy_world(env, now)
    write_log(
        env.update_log,
        [
            update_start_line(300, now),
            progress_line(1, now),
        ],
    )
    hold_update_lock(env, pid=FAKE_PID)  # 同上：锁才是"在运行"的真相
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)

    assert code == 1
    assert observed["update-cycle"] == "FAIL"
    assert observed["update-progress"] == "OK"  # 日志刚动过，只是整体跑太久
    cycle = next(item for item in report["checks"] if item["name"] == "update-cycle")
    assert cycle["evidence"]["running"] is True
    assert cycle["evidence"]["running_min"] >= 299


def test_health_503_is_warn_not_fail(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """6) health 503（更新中/降级）→ WARN，绝不是 FAIL，退出码仍 0。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch, health=(503, {"status": "unavailable"}, ""))

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)

    assert code == 0
    assert observed["health"] == "WARN"
    assert observed["health"] != "FAIL"
    assert report["summary"]["fail"] == 0


def test_health_connection_refused_fails_and_fix_restarts(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """连不上 → health FAIL；`--fix` 只在这一种情况下动重启（这里只记录调用）。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch, health=(None, {}, "URLError: [WinError 10061] 由于目标计算机积极拒绝"))
    restarts: list[str] = []
    monkeypatch.setattr(
        watch_service,
        "restart_service",
        lambda options: (restarts.append(str(options.restart_script)) or (True, "pid=999")),
    )

    code, report = run_json(capsys, base_args(env, "--fix"))
    observed = statuses(report)

    assert code == 1
    assert observed["health"] == "FAIL"
    assert restarts, "--fix 应当在 health FAIL 时尝试重启"
    assert report["action"] == "restart"


def test_fix_does_not_restart_on_503(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """503 期间绝不重启：更新子进程正持有库，重启只会打断它。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch, health=(503, {"status": "unavailable"}, ""))
    restarts: list[str] = []
    monkeypatch.setattr(
        watch_service, "restart_service", lambda options: (restarts.append("x") or (True, ""))
    )

    code, report = run_json(capsys, base_args(env, "--fix"))

    assert code == 0
    assert not restarts
    assert report["action"] is None


def test_missing_heartbeat_log_fails_and_log_stall_warns(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """start.log 不见了：heartbeat FAIL（没人能证明应用活着）+ log-stall WARN。"""
    now = datetime.now()
    write_log(env.update_log, [update_start_line(40, now), update_done_line(35, now)])
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)

    assert code == 1
    assert observed["heartbeat"] == "FAIL"
    assert observed["log-stall"] == "WARN"


def test_log_stall_warns_when_start_log_stops_growing(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """心跳行是新的、但文件 mtime 老了（日志链路停摆的旁证）→ log-stall WARN。"""
    now = datetime.now()
    healthy_world(env, now)
    age_file(env.heartbeat_log, 30, now)
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)

    assert code == 0
    assert observed["log-stall"] == "WARN"
    assert observed["heartbeat"] == "OK"


def test_heartbeat_falls_back_to_fallback_log(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """主日志断了、心跳落到 app-fallback.log 时，heartbeat 仍应 OK。

    2026-12-02 17:27 现场实测：stderr→文件链路死掉后，应用内守护把**后续所有记录
    （含心跳）**切到兜底文件。若仍死盯 start.log，一个活得好好的进程会被永久判 FAIL。
    """
    now = datetime.now()
    healthy_world(env, now)
    write_log(env.heartbeat_log, [heartbeat_line(30, now)])  # 主日志停在 30 分钟前
    write_log(
        env.fallback_log,
        [
            f"{stamp(20, now)} [WARNING] [日志链路失效] 已切换到兜底日志",
            heartbeat_line(2, now),
        ],
    )
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)
    beat = next(item for item in report["checks"] if item["name"] == "heartbeat")

    assert code == 0
    assert observed["heartbeat"] == "OK"
    assert beat["evidence"]["source"].endswith("app-fallback.log")
    assert observed["fallback-log"] == "WARN"  # 链路死过一次，仍然要说出来
    fallback = next(item for item in report["checks"] if item["name"] == "fallback-log")
    assert "主日志链路仍不可用" in fallback["message"]


def test_log_stall_uses_the_newest_log_sink(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """主日志 mtime 老、但兜底日志在写 → log-stall 不该跟着起哄。"""
    now = datetime.now()
    healthy_world(env, now)
    age_file(env.heartbeat_log, 40, now)
    write_log(env.fallback_log, [f"{stamp(1, now)} [WARNING] [日志链路失效] 兜底中"])
    patch_probes(monkeypatch)

    code, report = run_json(capsys, base_args(env))
    observed = statuses(report)
    stall = next(item for item in report["checks"] if item["name"] == "log-stall")

    assert code == 0
    assert observed["log-stall"] == "OK"
    assert stall["evidence"]["newest_source"].endswith("app-fallback.log")


def test_watchdog_log_self_truncates(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """watchdog.log 超过阈值 → 自截断，只留最后 N 行（防止守护自己把盘写满）。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch)
    write_log(env.watchdog_log, [json.dumps({"seq": index}) for index in range(20)])

    code, _ = run(
        capsys,
        base_args(env, "--watchdog-log-max-bytes", "200", "--watchdog-log-keep-lines", "3"),
    )

    assert code == 0
    kept = env.watchdog_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(kept) == 3
    assert json.loads(kept[-1])["summary"]["total"] == 9


def test_no_write_log_leaves_no_file(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--no-write-log` 时一个字节都不落盘（临时排查用）。"""
    now = datetime.now()
    healthy_world(env, now)
    patch_probes(monkeypatch)

    code, out = run(capsys, base_args(env, "--no-write-log"))

    assert code == 0
    assert not env.watchdog_log.exists()
    assert not env.watchdog_latest.exists()
    assert "SUMMARY" in out


# ── 不许弹控制台窗口（2026-12-02 reports/201 §5）───────────────────────────
# 事故：脚本由计划任务每 5 分钟以 pythonw.exe 拉起，内部 netstat/tasklist 子进程
# 没抑制控制台 → Windows 给它们新建 conhost → 用户屏幕上每 5 分钟闪一个黑框
# （实测 19:11:12 出现 `conhost.exe parent=pythonw.exe`）。


def test_process_probes_never_start_console_subprocesses(monkeypatch) -> None:
    """ctypes 探针不得退回 netstat/tasklist：任何子进程都可能拉起可见终端。"""
    if os.name != "nt":
        pytest.skip("只在 Windows 上有 conhost 弹窗问题")

    def forbid_subprocess(*args, **kwargs) -> None:
        raise AssertionError("进程探针不应启动子进程")

    monkeypatch.setattr(watch_service.subprocess, "run", forbid_subprocess)
    monkeypatch.setattr(watch_service.subprocess, "Popen", forbid_subprocess)

    watch_service.find_port_owner_pid(8765)
    watch_service.process_exists(999999)

    assert watch_service.HIDDEN_CREATIONFLAGS & 0x08000000, "必须是 CREATE_NO_WINDOW"


def test_restart_uses_no_window_creationflags() -> None:
    """`--fix` 的重启也不能用 CREATE_NEW_CONSOLE（那会故意弹一个窗口）。"""
    if os.name != "nt":
        pytest.skip("仅 Windows")
    new_console = getattr(watch_service.subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
    hidden_flags = watch_service.HIDDEN_CREATIONFLAGS
    assert hidden_flags != new_console


# ── "是否在运行"以锁为准，不认日志文案（reports/202 §6）────────────────────
# 2026-12-02 实测的本脚本自身假红：手动跑的三轮更新把日志写到 manual-update-*.log，
# 而 auto-update-child.log 里最后一轮在停服务时被杀、永远没有"完成"行 ——
# update-cycle 报"已跑 33.5 分钟"，同一份报告里 child-stall 却写"更新锁不存在"。


def _mk_options(env: FakeEnv) -> watch_service.Options:
    return watch_service.Options(
        health_url="http://127.0.0.1:8765/api/health",
        health_timeout=10.0,
        heartbeat_log=env.heartbeat_log,
        fallback_log=env.fallback_log,
        update_log=env.update_log,
        watchdog_log=env.watchdog_log,
        watchdog_latest=env.watchdog_latest,
        data_dir=env.data_dir,
        restart_script=env.data_dir / "start.bat",
        heartbeat_stale_min=12.0,
        progress_stale_min=20.0,
        child_stall_min=25.0,
        max_cycle_min=240.0,
        log_stall_min=15.0,
        min_free_gb=10.0,
        port=8765,
        pid=None,
        apply_fix=False,
        write_log=False,
        emit_json=False,
        health_only=False,
        watchdog_log_max_bytes=5_000_000,
        watchdog_log_keep_lines=1000,
    )


def test_update_cycle_treats_missing_lock_as_finished(env: FakeEnv) -> None:
    """日志有"开始"没"完成"，但锁不存在 → WARN（可解释），绝不是 FAIL。"""
    now = datetime(2026, 12, 2, 20, 14, 0)
    write_log(env.update_log, [update_start_line(35, now)])
    options = _mk_options(env)
    state = watch_service.read_update_state(env.update_log)

    cycle = watch_service.check_update_cycle(options, now, state)
    progress = watch_service.check_update_progress(options, now, state)

    assert cycle.status == watch_service.STATUS_WARN, cycle.message
    assert "更新锁不存在" in cycle.message
    assert progress.status == watch_service.STATUS_OK, progress.message


def test_update_progress_fails_only_when_lock_is_held(
    env: FakeEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁真的被活进程持有时，日志 30 分钟不动才算 FAIL。"""
    now = datetime.now()
    write_log(env.update_log, [update_start_line(35, now)])
    age_file(env.update_log, 30, now)
    hold_update_lock(env, pid=FAKE_PID)
    patch_probes(monkeypatch, pid_alive=True)

    options = _mk_options(env)
    state = watch_service.read_update_state(env.update_log)

    progress = watch_service.check_update_progress(options, now, state)
    assert progress.status == watch_service.STATUS_FAIL, progress.message
    assert "有进程但没进展" in progress.message
