"""收盘后"qfq 未发布"不许再反复跑整轮（reports/200 §7）。

事故链（2026-12-02 `data/logs/auto-update-child.log` 实测）：
run2 15:31:59→16:24:31（52.5 分钟，partial）→ run3 16:29:49→16:29:55（6 秒，
retry-only 快路径）→ run4 16:35:09→17:20:42（45.6 分钟，
`价格更新完成: 成功 5430, 失败 1`）。两轮整轮都在重抓 5,430 只 raw+qfq，而 17:22
实测 `price_freshness.complete_count` 只有 2870/5572：raw 基本齐、**qfq 只到 51%**。
根因：`auto_update_is_due()` 把"raw 没抓"与"qfq 源侧没发布"压成同一个 True，
调度器 5 分钟后又起一轮整轮，qfq 覆盖率一分不涨。

本文件钉住拆分后的契约：
1. raw 100% + qfq 100% → reason `""`、is_due False；
2. raw 100% + qfq 51% → reason `"qfq"`、is_due True（True **不再等于"跑整轮"**）；
3. raw 60% → reason `"raw"`（整轮，旧语义一字不变）；
4. `retry_list` 有到期任务 → reason `"retry"`，优先级最高且不探覆盖率；
5. 覆盖率查询抛异常 → 回落 `MAX(price_daily_raw)` 判据且不向外抛；
6. 调度触发处：reason `"qfq"` 落在退避窗口内 → **不调用** `run_auto_update_child`；
   退避到期仍放行一轮整轮（否则 qfq 永远补不上），raw/retry 轮永远照旧跑并
   把退避复位 —— 旧的"raw 未到 / 有到期重试 → 跑整轮"语义一个字节都没改。

时间注入：判据读的是模块级 `cn_now()`；调度循环读的是模块级 `time`
（用假时钟把它顶替掉，`sleep` 即跳出 `while True`）。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import app.web.main as web_main

_TARGET = "2026-11-30"
_LISTED = 5_000
_NOW_AFTER_CLOSE = datetime(2026, 11, 30, 16, 0, 0)  # 收盘后 → 目标 = 当日


class _DuckStub:
    """只实现 `read_query`：覆盖率查询与 `MAX(trade_date)` 回落查询分别记账。"""

    def __init__(
        self,
        db_path: Path,
        *,
        coverage: tuple[int, int, int] | None = (0, 0, 0),
        coverage_error: Exception | None = None,
        latest: str | None = _TARGET,
    ) -> None:
        self.db_path = db_path
        self.coverage = coverage
        self.coverage_error = coverage_error
        self.latest = latest
        self.coverage_calls = 0
        self.fallback_calls = 0

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        if "price_daily_qfq" in sql:  # 覆盖率探测（三张表合成一条 SELECT）
            self.coverage_calls += 1
            if self.coverage_error is not None:
                raise self.coverage_error
            assert self.coverage is not None
            raw_codes, qfq_codes, listed_codes = self.coverage
            return [{
                "raw_codes": raw_codes,
                "qfq_codes": qfq_codes,
                "listed_codes": listed_codes,
            }]
        if "MAX(trade_date)" in sql:  # 旧判据回落查询
            self.fallback_calls += 1
            return [{"latest": self.latest}]
        raise AssertionError(f"未预期的 SQL: {sql}")


class _SqliteStub:
    """`auto_update_state` / `retry_list` / `trading_dates` 三个查询的桩。"""

    def __init__(
        self,
        *,
        target: str | None = _TARGET,
        retry_due: int = 0,
        state: str = "enabled",
        paused: int = 0,
    ) -> None:
        self.target = target
        self.retry_due = retry_due
        self.state = state
        self.paused = paused

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        if "auto_update_state" in sql:
            return [{"state": self.state, "paused": self.paused}]
        if "retry_list" in sql:
            return [{"due": self.retry_due}]
        if "trading_dates" in sql:
            return [{"target_date": self.target}] if self.target else []
        raise AssertionError(f"未预期的 SQL: {sql}")


def _duck(tmp_path: Path, **kwargs: Any) -> _DuckStub:
    # 空临时目录里的 db_path：`any_write_lock_active()` 探测不到锁文件 → False，
    # 不会去碰真实库，也不会在 C:/ 下造目录。
    return _DuckStub(tmp_path / "valuedashboard.duckdb", **kwargs)


def _pin_now(monkeypatch: pytest.MonkeyPatch, now: datetime = _NOW_AFTER_CLOSE) -> None:
    monkeypatch.setattr(web_main, "cn_now", lambda: now)


def _reason(
    monkeypatch: pytest.MonkeyPatch,
    duck: _DuckStub,
    sqlite: _SqliteStub,
    *,
    now: datetime = _NOW_AFTER_CLOSE,
) -> str:
    _pin_now(monkeypatch, now)
    return web_main.auto_update_due_reason(duck, sqlite)  # type: ignore[arg-type]


def test_raw_and_qfq_covered_is_not_due(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """用例 1：raw 100% + qfq 100% → reason ""、is_due False。"""
    duck = _duck(tmp_path, coverage=(_LISTED, _LISTED, _LISTED))

    assert _reason(monkeypatch, duck, _SqliteStub()) == ""
    _pin_now(monkeypatch)
    assert web_main.auto_update_is_due(duck, _SqliteStub()) is False  # type: ignore[arg-type]
    assert duck.coverage_calls == 2, "两次判定都该只问覆盖率一次"
    assert duck.fallback_calls == 0, "覆盖率已给出结论时不该再跑旧判据"


def test_raw_done_but_qfq_half_published_is_qfq_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """用例 2（今天的坑）：raw 100% + qfq 51% → reason "qfq"、is_due 仍 True。

    True 保持旧语义（该跑），但调用方现在能看出"这次只差源侧 qfq"，于是退避等
    源侧、不再起整轮；`latest=_TARGET` 说明旧判据本来会判"不用跑"，这个 True
    完全是 qfq 覆盖率挣来的。
    """
    duck = _duck(tmp_path, coverage=(_LISTED, 2_550, _LISTED))

    assert _reason(monkeypatch, duck, _SqliteStub()) == "qfq"
    _pin_now(monkeypatch)
    assert web_main.auto_update_is_due(duck, _SqliteStub()) is True  # type: ignore[arg-type]
    assert duck.fallback_calls == 0


def test_raw_short_is_raw_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """用例 3：raw 60% → reason "raw"（跑整轮；qfq 齐不齐都不影响这条优先级）。"""
    duck = _duck(tmp_path, coverage=(3_000, _LISTED, _LISTED))

    assert _reason(monkeypatch, duck, _SqliteStub()) == "raw"
    assert duck.fallback_calls == 0


def test_due_retry_list_wins_over_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """用例 4：retry_list 有到期任务 → reason "retry"，且压根不探覆盖率。"""
    duck = _duck(tmp_path, coverage=(_LISTED, _LISTED, _LISTED))

    assert _reason(monkeypatch, duck, _SqliteStub(retry_due=2)) == "retry"
    assert duck.coverage_calls == 0, "retry 命中时覆盖率门禁不该被探测"
    _pin_now(monkeypatch)
    assert web_main.auto_update_is_due(duck, _SqliteStub(retry_due=2)) is True  # type: ignore[arg-type]


def test_coverage_probe_failure_falls_back_to_raw_max(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """用例 5：覆盖率查询抛异常 → 回落 MAX(price_daily_raw)，且不向外抛。"""
    duck = _duck(tmp_path, coverage_error=RuntimeError("duckdb handle closed"))

    assert _reason(monkeypatch, duck, _SqliteStub()) == ""  # 旧判据：raw 已到目标日
    assert duck.coverage_calls == 1
    assert duck.fallback_calls == 1

    duck.latest = "2026-11-27"  # 旧判据：raw 还停在三天前 → 该跑整轮
    assert _reason(monkeypatch, duck, _SqliteStub()) == "raw"
    assert duck.coverage_calls == 2
    assert duck.fallback_calls == 2


class _StopLoop(Exception):
    """顶替 `time.sleep` 跳出 `_auto_update_scheduler_loop` 的 `while True`。"""


class _FakeTime:
    """调度循环专用的假时钟：`sleep` 推进时间并在用完后跳出循环。"""

    def __init__(self, *, ticks: int, now: float = 1_000.0) -> None:
        self.now = now
        self.ticks = ticks

    def sleep(self, seconds: float) -> None:
        self.ticks -= 1
        if self.ticks < 0:
            raise _StopLoop
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


def _run_scheduler(
    monkeypatch: pytest.MonkeyPatch,
    *,
    reason: str,
    ticks: int = 1,
) -> list[str]:
    """跑 `ticks` 个调度 tick，返回 `run_auto_update_child` 的调用记录。"""
    spawns: list[str] = []
    monkeypatch.setattr(web_main, "auto_update_due_reason", lambda *_a, **_k: reason)
    monkeypatch.setattr(web_main, "auto_update_is_due", lambda *_a, **_k: True)
    monkeypatch.setattr(
        web_main, "run_auto_update_child",
        lambda *_a, **_k: spawns.append("spawn") or True,
    )
    monkeypatch.setattr(web_main, "time", _FakeTime(ticks=ticks))
    with pytest.raises(_StopLoop):
        web_main._auto_update_scheduler_loop(object(), object())  # type: ignore[arg-type]
    return spawns


def test_scheduler_backs_off_instead_of_full_run_when_only_qfq_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """用例 6a：reason == "qfq" 且退避未到期 → **不调用**整轮子进程。

    这是本次浪费的正解：收盘后 qfq 源侧没发布时，调度器必须让路，而不是 5 分钟
    后再起一轮 45 分钟的整轮（重抓 5,430 只 raw+qfq）。
    """
    monkeypatch.setattr(web_main, "_auto_update_qfq_backoff_until", 1_000.0 + 600.0)
    monkeypatch.setattr(web_main, "_auto_update_qfq_backoff_seconds", 900)

    with caplog.at_level("INFO"):
        spawns = _run_scheduler(monkeypatch, reason="qfq", ticks=1)

    assert spawns == [], "qfq 未发布时不许再起整轮"
    assert "不跑整轮" in caplog.text, "日志必须写清'等待源侧，不跑整轮'"


def test_scheduler_still_retries_once_backoff_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用例 6b：退避到期仍放行一轮 —— 否则 qfq 永远补不上（饿死风险）。

    放行之后退避翻倍（15 → 30 分钟，上限 60 分钟），把"源侧一直不发布"的无节制
    整轮压成 15/30/60 分钟一发。
    """
    monkeypatch.setattr(web_main, "_auto_update_qfq_backoff_until", 0.0)
    monkeypatch.setattr(web_main, "_auto_update_qfq_backoff_seconds", 900)

    spawns = _run_scheduler(monkeypatch, reason="qfq", ticks=1)

    assert spawns == ["spawn"], "退避到期必须放行一轮，去重试源侧"
    assert web_main._auto_update_qfq_backoff_seconds == 1_800
    assert web_main._auto_update_qfq_backoff_until > 0.0


def test_scheduler_raw_reason_still_runs_full_round_and_resets_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用例 6c：raw/retry 轮的旧语义一字不变 —— 照旧跑整轮，并把退避复位。"""
    monkeypatch.setattr(web_main, "_auto_update_qfq_backoff_until", 10**12)
    monkeypatch.setattr(web_main, "_auto_update_qfq_backoff_seconds", 3_600)

    for reason in ("raw", "retry"):
        spawns = _run_scheduler(monkeypatch, reason=reason, ticks=1)
        assert spawns == ["spawn"], f"reason={reason!r} 必须照旧跑整轮"
        assert web_main._auto_update_qfq_backoff_until == 0.0
        assert web_main._auto_update_qfq_backoff_seconds == 900
