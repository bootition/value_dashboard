"""事故出处：reports/197 / 2026-11-30。

行为契约：`app/web/main.py::auto_update_is_due()` 的价格判据是
**raw + qfq 双表覆盖率**，不再只看 `MAX(price_daily_raw.trade_date)`。

事故形态（reports/197 §3）：2026-11-30 15:38 收盘后启动时 raw 已到（只缺 3 只）
而 **qfq 未到 5,434 只** → 全市场 qfq 滞后 → 待重算名单被 2,000 上限截断、
丢弃 3,431 只，这些股票的指标停在旧复权价上且不会自愈。旧判据之所以放行，
是因为它只问"raw 到没到目标交易日"，qfq 完全不在判据里。

本文件守住 6 条（按任务书顺序）+ 1 条分母为 0 的回落：
1. raw 100% / qfq 100% → False（今天已经更新完了）；
2. raw 100% / qfq 60% → **True**（今天的坑：qfq 还没发布）；
3. raw 60% / qfq 100% → True；
4. 覆盖率查询抛异常 → 回落 `MAX(price_daily_raw)` 判据，且不向外抛；
5. 本地 ≥21:30 兜底放行：qfq 60% 也不再"因覆盖率不足 return True"，
   而是走按日期判断（此处 = 已更新完 → False）；
6. `retry_list` 有到期任务 → True，不被 qfq 门禁拦掉；
7. 覆盖率分母为 0（空库/测试库）→ 保持旧行为（MAX(trade_date) 比较）。

时间注入：`auto_update_is_due()` 读的是模块级 `cn_now()`，直接 patch
`app.web.main.cn_now`（老用例曾 patch `app.web.main.datetime`，打空过一次）。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import app.web.main as web_main

_TARGET = "2026-11-30"
_LISTED = 5_000
_NOW_AFTER_CLOSE = datetime(2026, 11, 30, 16, 0, 0)      # 收盘后 → 目标 = 当日
_NOW_JUST_BEFORE_BYPASS = datetime(2026, 11, 30, 21, 29, 0)  # 仍在门禁内
_NOW_AT_BYPASS = datetime(2026, 11, 30, 21, 30, 0)       # ≥21:30 兜底放行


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
        self.sql_seen: list[str] = []

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        self.sql_seen.append(sql)
        if "price_daily_qfq" in sql:  # 覆盖率探测（三张表合成一条 SELECT）
            self.coverage_calls += 1
            if self.coverage_error is not None:
                raise self.coverage_error
            assert self.coverage is not None
            raw_codes, qfq_codes, listed_codes = self.coverage
            return [{"raw_codes": raw_codes, "qfq_codes": qfq_codes, "listed_codes": listed_codes}]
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
        state_error: Exception | None = None,
    ) -> None:
        self.target = target
        self.retry_due = retry_due
        self.state = state
        self.paused = paused
        self.state_error = state_error

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        if "auto_update_state" in sql:
            if self.state_error is not None:
                raise self.state_error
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


def _due(
    monkeypatch: pytest.MonkeyPatch,
    duck: _DuckStub,
    sqlite: _SqliteStub,
    *,
    now: datetime = _NOW_AFTER_CLOSE,
) -> bool:
    monkeypatch.setattr(web_main, "cn_now", lambda: now)
    return web_main.auto_update_is_due(duck, sqlite)  # type: ignore[arg-type]


def test_due_false_when_raw_and_qfq_cover_all_listed_stocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """用例 1：raw 100% / qfq 100% → False（今天已经更新完了）。"""
    duck = _duck(tmp_path, coverage=(_LISTED, _LISTED, _LISTED), latest=_TARGET)

    assert _due(monkeypatch, duck, _SqliteStub()) is False
    assert duck.coverage_calls == 1
    assert duck.fallback_calls == 0, "覆盖率已给出结论时不该再跑旧判据"


def test_due_true_when_qfq_has_not_landed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """用例 2（今天的坑）：raw 100% 但 qfq 只有 60% → True。

    `latest=_TARGET` 表示旧判据（MAX(price_daily_raw) 已到目标日）会返回 False，
    因此这里 True 完全是 qfq 覆盖率挣来的。
    """
    duck = _duck(tmp_path, coverage=(_LISTED, 3_000, _LISTED), latest=_TARGET)

    assert _due(monkeypatch, duck, _SqliteStub()) is True
    assert duck.coverage_calls == 1


def test_due_true_when_raw_has_not_landed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """用例 3：raw 只有 60% / qfq 100% → True（raw 落后同样要跑）。"""
    duck = _duck(tmp_path, coverage=(3_000, _LISTED, _LISTED), latest=_TARGET)

    assert _due(monkeypatch, duck, _SqliteStub()) is True
    assert duck.coverage_calls == 1


def test_coverage_probe_failure_falls_back_to_raw_max_without_raising(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """用例 4：覆盖率查询抛异常 → 回落 `MAX(price_daily_raw)`，且不向外抛。"""
    duck = _duck(tmp_path, coverage_error=RuntimeError("duckdb handle closed"), latest=_TARGET)

    assert _due(monkeypatch, duck, _SqliteStub()) is False  # 旧判据：raw 已到目标日
    assert duck.coverage_calls == 1
    assert duck.fallback_calls == 1

    duck.latest = "2026-11-27"  # 旧判据：raw 还停在三天前 → 该跑
    assert _due(monkeypatch, duck, _SqliteStub()) is True


def test_late_night_bypass_stops_blocking_on_qfq_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """用例 5：本地 ≥21:30 兜底放行 —— 不再"因 qfq 覆盖率不足 return True"。

    同一份数据（raw 100% / qfq 60%）：
    * 21:29 仍走门禁 → True（qfq 没到齐，先不跑）；
    * 21:30 起放行 → 门禁被跳过，按日期判据得出"已更新完"= False。
    放行**不等于**强制跑更新，只是把否决权交回"raw 到没到目标日"。
    """
    duck = _duck(tmp_path, coverage=(_LISTED, 3_000, _LISTED), latest=_TARGET)
    sqlite = _SqliteStub()

    assert _due(monkeypatch, duck, sqlite, now=_NOW_JUST_BEFORE_BYPASS) is True
    assert duck.coverage_calls == 1

    assert _due(monkeypatch, duck, sqlite, now=_NOW_AT_BYPASS) is False
    assert duck.coverage_calls == 1, "≥21:30 应直接跳过覆盖率门禁"
    assert duck.fallback_calls == 1, "放行后必须回到按日期判断"


def test_due_retry_list_wins_over_qfq_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """用例 6：有到期重试 → True，且压根不走 qfq 门禁。

    覆盖率全部达标（门禁会判"已更新完"）也拦不住到期重试：失败任务下轮
    必须自动重试，否则一条永远失败的记录会把整条更新链钉死。
    """
    duck = _duck(tmp_path, coverage=(_LISTED, _LISTED, _LISTED), latest=_TARGET)
    sqlite = _SqliteStub(retry_due=2)

    assert _due(monkeypatch, duck, sqlite) is True
    assert duck.coverage_calls == 0, "retry_list 命中时门禁不该被探测"


def test_zero_listed_denominator_keeps_raw_max_behaviour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """用例 7：分母为 0（空库/测试库）→ 保持旧行为（MAX(trade_date) 比较）。

    存量用例（`test_auto_update_scheduler.py`）与空库首次启动都依赖这条；
    覆盖率在分母 0 时没有意义，不能因此判"未更新完"而无限重跑。
    """
    duck = _duck(tmp_path, coverage=(0, 0, 0), latest=_TARGET)
    assert _due(monkeypatch, duck, _SqliteStub()) is False
    assert duck.fallback_calls == 1

    duck.latest = "2026-11-27"
    assert _due(monkeypatch, duck, _SqliteStub()) is True


def test_due_check_internal_error_falls_back_to_full_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """reports/211：未知判据错误不是"已更新完"，保守选择与现有 raw/full 同路。"""
    duck = _duck(tmp_path)
    sqlite = _SqliteStub(state_error=RuntimeError("state query failed"))
    controller = type("Controller", (), {"status": lambda _self: {"enabled": True, "paused": False}})()

    assert web_main.auto_update_due_reason(duck, sqlite) == "raw"
    assert web_main._startup_update_mode(duck, sqlite, controller) == "full"


def test_scheduler_still_launches_full_child_when_due_check_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """reports/211：不能只测启动返回值；调度遇到空原因会永远 continue。"""
    launches: list[bool] = []
    ticks = [0]

    def stop_if_no_child(_seconds: float) -> None:
        ticks[0] += 1
        if ticks[0] > 1 and not launches:
            raise KeyboardInterrupt

    def fake_child(_duck, _sqlite, *, qfq_only: bool = False) -> bool:
        launches.append(qfq_only)
        raise KeyboardInterrupt

    monkeypatch.setattr(web_main.time, "sleep", stop_if_no_child)
    monkeypatch.setattr(web_main, "run_auto_update_child", fake_child)

    with pytest.raises(KeyboardInterrupt):
        web_main._auto_update_scheduler_loop(
            _duck(tmp_path), _SqliteStub(state_error=RuntimeError("state query failed")),
        )
    assert launches == [False], "判据未知不能降级成 qfq-only；必须沿既有整轮入口启动"
