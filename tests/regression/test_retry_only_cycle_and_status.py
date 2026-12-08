"""retry-only 快路径 + 重试补齐后的状态记账（reports/197 §2，2026-11-30 实测）。

事故是同一条日志里的两个事实：

1. **重试把整轮拖下水**：第 1 轮 147.7 分钟 → `partial`（价格失败 600801/600826/600838）
   → 这 3 只进 `retry_list` → `auto_update_is_due()` 只看"有到期重试"就返回 True →
   **整轮重跑 66.8 分钟**（价格阶段把 5,429 只全部重抓一遍），而真正要做的只有
   3 只股票的重试。
2. **补好了却仍记 partial**：第 2 轮逐个打出 `重试成功并落库: …`、
   `重试完成: 成功 3, 仍失败 0`，整轮却仍是 `partial`，
   `auto_update_state.last_success_at` 停在 3 天前。

本文件钉住两件事：

* 判据（`retry_tasks` 非空 + `new_trading_days == 0` + 价格目标日已达成）成立时，
  **只有** `_retry_failed_tasks` 与它要求的指标重算会被调用；价格/财务/业务概览/
  ETF 等步骤的方法一次都不跑，`report["retry_only"] is True`；
* 重试补齐后 `prices` 从 partial/failed 提升为 success（原始状态保留在
  `status_before_retry_promotion`），最终 `report["status"] == "success"`，
  因而 `AutoUpdateController.run_once` 真的把 `last_success_at` 写进库。

全部离线：`owner` 是假的（所有 `_refresh_* / _update_*` 都是记录调用的桩），
`IndicatorCalculator` 与 `plan_indicator_scope` 被 monkeypatch —— 不联网、
不碰正式库、不写 `data/`。
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

import pytest

from app.core.auto_update import AutoUpdateController
from app.core.update_parts import indicator_scope
from app.core.update_parts.flow import (
    RETRY_ONLY_SKIPPED_REASON,
    run_incremental_update_flow,
)
from app.core.update_parts.indicator_scope import IndicatorScopePlan

#: 目标交易日（= `owner._latest_expected_trading_date()` 的返回值，由被测代码自己算）。
TARGET_DATE = "2026-11-28"
#: 2026-11-30 实测价格失败、进 retry_list、第 2 轮重试成功的那 3 只。
RETRY_CODES = ["600801", "600826", "600838"]


# ─────────────────────────────────────────────────────────────────────────────
# 假 owner：所有会打网络 / 写库的域方法都是"记一次调用 + 返回桩结果"
# ─────────────────────────────────────────────────────────────────────────────


class FakeOwner:
    """离线 owner（鸭子类型，与 `IncrementalUpdater` 只共用被流程调用的入口）。

    ``sqlite`` 显式给 ``None``：`persist_step_progress` 会直接返回，于是本文件
    **不可能**写库（连临时库也不写）。
    """

    def __init__(
        self,
        *,
        check_report: dict[str, Any],
        retry_step: dict[str, Any] | None = None,
        retry_tasks: list[dict[str, Any]] | None = None,
        price_step: dict[str, Any] | None = None,
        expected_trading_date: str = TARGET_DATE,
    ) -> None:
        self.calls: Counter[str] = Counter()
        self.duck = object()
        self.sqlite = None
        self.research_statistics_parallel_workers = 1
        self._check_report = check_report
        self._retry_step = retry_step or {}
        self._retry_tasks = (
            retry_tasks if retry_tasks is not None else list(check_report.get("retry_tasks") or [])
        )
        self._price_step = price_step or {"status": "skipped", "reason": "test_stub"}
        self._expected_trading_date = expected_trading_date

    # ── 记录 + 默认桩 ───────────────────────────────────────────────
    def _hit(self, name: str, result: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls[name] += 1
        return dict(result) if result is not None else {
            "status": "skipped", "reason": "test_stub",
        }

    # ── 前置检查 / 价格 ────────────────────────────────────────────
    def run_incremental_check(self, *, include_announcements: bool = True) -> dict[str, Any]:
        self.calls["run_incremental_check"] += 1
        return self._check_report

    def _latest_expected_trading_date(self, today: str, *, now: Any = None) -> str:
        self.calls["_latest_expected_trading_date"] += 1
        return self._expected_trading_date

    def _update_trading_dates(self) -> dict[str, Any]:
        return self._hit("_update_trading_dates")

    def _update_prices_incremental(self, max_stocks: int, detail_cb: Any = None) -> dict[str, Any]:
        self.calls["_update_prices_incremental"] += 1
        return dict(self._price_step)

    def _load_tech_recompute_pending(self) -> list[str]:
        self.calls["_load_tech_recompute_pending"] += 1
        return []

    def _load_technical_pending(self) -> list[str]:
        self.calls["_load_technical_pending"] += 1
        return []

    # ── 股票池 / 公告 / 财务 ───────────────────────────────────────
    def _share_capital_fingerprint(self) -> str:
        self.calls["_share_capital_fingerprint"] += 1
        return "same"

    def _refresh_universe_metadata(self) -> dict[str, Any]:
        return self._hit("_refresh_universe_metadata")

    def _check_new_announcements(self, *, persist: bool = False, **kwargs: Any) -> dict[str, Any]:
        self.calls["_check_new_announcements"] += 1
        return {
            "status": "available", "checked_remote": True,
            "affected_stock_codes": [], "affected_announcements": {},
            "all_new_announcements": {}, "errors": [],
        }

    def _pending_announcement_items(self) -> list[dict[str, Any]]:
        self.calls["_pending_announcement_items"] += 1
        return []

    def _is_b_share_stock(self, code: str) -> bool:
        self.calls["_is_b_share_stock"] += 1
        return False

    def _mark_announcements_seen(self, code: str, announcements: Any) -> None:
        self._hit("_mark_announcements_seen")

    def _resolve_announcement_retries(self, code: str) -> None:
        self._hit("_resolve_announcement_retries")

    def _save_announcement_cursor(self) -> None:
        self._hit("_save_announcement_cursor")

    def _resolve_announcement_source_retries(self) -> None:
        self._hit("_resolve_announcement_source_retries")

    def _refresh_financials(self, codes: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls["_refresh_financials"] += 1
        return {"status": "success", "succeeded_codes": list(codes), "failed_codes": []}

    def _refresh_market_actions(self, codes: Any, **kwargs: Any) -> dict[str, Any]:
        return self._hit("_refresh_market_actions")

    def _refresh_financial_detail_backfill(self, **kwargs: Any) -> dict[str, Any]:
        self.calls["_refresh_financial_detail_backfill"] += 1
        return {"status": "skipped", "reason": "test_stub", "succeeded_codes": []}

    # ── 公司行动 / 宏观 / 补采域 ───────────────────────────────────
    def _refresh_buyback(self) -> dict[str, Any]:
        self.calls["_refresh_buyback"] += 1
        return {"status": "skipped", "reason": "test_stub", "changed_codes": []}

    def _refresh_funding(self) -> dict[str, Any]:
        self.calls["_refresh_funding"] += 1
        return {"status": "skipped", "reason": "test_stub", "changed_codes": []}

    def _resolve_legal_empty_funding_missing(self) -> int:
        self.calls["_resolve_legal_empty_funding_missing"] += 1
        return 0

    def _refresh_treasury_curve(self) -> dict[str, Any]:
        return self._hit("_refresh_treasury_curve")

    def _refresh_cashflow_supplement(self) -> dict[str, Any]:
        return self._hit("_refresh_cashflow_supplement")

    def _refresh_balance_sheet_ext(self) -> dict[str, Any]:
        return self._hit("_refresh_balance_sheet_ext")

    def _refresh_deducted_profit(self) -> dict[str, Any]:
        return self._hit("_refresh_deducted_profit")

    def _refresh_fixed_assets(self) -> dict[str, Any]:
        return self._hit("_refresh_fixed_assets")

    def _refresh_regulatory_metrics(self) -> dict[str, Any]:
        return self._hit("_refresh_regulatory_metrics")

    # ── 重试队列 ──────────────────────────────────────────────────
    def _cleanup_unretryable_tasks(self) -> int:
        self.calls["_cleanup_unretryable_tasks"] += 1
        return 0

    def _cleanup_completed_announcement_retries(self) -> int:
        self.calls["_cleanup_completed_announcement_retries"] += 1
        return 0

    def _cleanup_redundant_index_valuation_retries(self) -> int:
        self.calls["_cleanup_redundant_index_valuation_retries"] += 1
        return 0

    def _resolve_complete_missing_records(self) -> int:
        self.calls["_resolve_complete_missing_records"] += 1
        return 0

    def _cleanup_redundant_retries(self, expected_date: str) -> int:
        self.calls["_cleanup_redundant_retries"] += 1
        return 0

    def _check_retry_tasks(self) -> list[dict[str, Any]]:
        self.calls["_check_retry_tasks"] += 1
        return list(self._retry_tasks)

    def _retry_failed_tasks(self, tasks: list[dict]) -> dict[str, Any]:
        self.calls["_retry_failed_tasks"] += 1
        self.calls["_retry_failed_tasks_total"] += len(tasks)
        step = dict(self._retry_step)
        step["recompute_codes"] = list(step.get("recompute_codes") or [])
        return step

    # ── 派生域 / 指标 ─────────────────────────────────────────────
    def _refresh_indicator_ext(self) -> dict[str, Any]:
        return self._hit("_refresh_indicator_ext")

    def _refresh_roce(self) -> dict[str, Any]:
        return self._hit("_refresh_roce")

    def _stale_financial_snapshot_codes(self) -> list[str]:
        self.calls["_stale_financial_snapshot_codes"] += 1
        return []

    def _stale_price_snapshot_codes(self) -> list[str]:
        self.calls["_stale_price_snapshot_codes"] += 1
        return []

    def _finalize_tech_recompute(self, step: dict, pending: list[str]) -> int:
        self.calls["_finalize_tech_recompute"] += 1
        return 0

    def _finalize_technical_pending(self, step: dict, pending: list[str]) -> int:
        self.calls["_finalize_technical_pending"] += 1
        return 0

    # ── 独立低频域（尾部那些步骤）──────────────────────────────────
    def _refresh_business_overview(self, **kwargs: Any) -> dict[str, Any]:
        return self._hit("_refresh_business_overview")

    def _refresh_capital_history(self, **kwargs: Any) -> dict[str, Any]:
        return self._hit("_refresh_capital_history")

    def _refresh_research_statistics(self, **kwargs: Any) -> dict[str, Any]:
        return self._hit("_refresh_research_statistics")

    def _refresh_etf_prices(self) -> dict[str, Any]:
        return self._hit("_refresh_etf_prices")

    def _refresh_hk_prices(self) -> dict[str, Any]:
        return self._hit("_refresh_hk_prices")

    def _refresh_hk_dividends(self) -> dict[str, Any]:
        return self._hit("_refresh_hk_dividends")

    def _refresh_index_valuation(self) -> dict[str, Any]:
        return self._hit("_refresh_index_valuation")

    def _refresh_analyst_forecast(self) -> dict[str, Any]:
        return self._hit("_refresh_analyst_forecast")

    def _refresh_floating_blacklist(self) -> dict[str, Any]:
        return self._hit("_refresh_floating_blacklist")


# ─────────────────────────────────────────────────────────────────────────────
# 夹具构造
# ─────────────────────────────────────────────────────────────────────────────


def _check_report(
    *,
    new_trading_days: list[str] | None = None,
    retry_tasks: list[dict[str, Any]] | None = None,
    latest_local_price_date: str | None = TARGET_DATE,
) -> dict[str, Any]:
    """`run_incremental_check()` 的最小等价报告（字段与真实实现同名）。"""
    return {
        "new_trading_days": list(new_trading_days or []),
        "retry_tasks": [{"id": 1}] if retry_tasks is None else list(retry_tasks),
        "latest_local_price_date": latest_local_price_date,
        "announcement_check": {"status": "available", "checked_remote": False},
        "needs_update": True,
        "blocked": False,
        "missing_count": 0,
    }


def _retry_step(
    *,
    succeeded: int = 3,
    still_failing: int = 0,
    recompute_codes: list[str] | None = None,
) -> dict[str, Any]:
    """`_retry_failed_tasks()` 的返回形状（status 公式与 retry_tasks.py 一致）。"""
    return {
        "status": (
            "success" if still_failing == 0 else "failed" if succeeded == 0 else "partial"
        ),
        "total": succeeded + still_failing,
        "succeeded": succeeded,
        "resolved_unconfigured": 0,
        "resolved_non_retryable": 0,
        "still_failing": still_failing,
        "recompute_codes": (
            list(RETRY_CODES[:succeeded]) if recompute_codes is None else list(recompute_codes)
        ),
    }


def _stub_calculator(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """指标计算器替换成记录调用次数与代码集合的假实现（不碰 DuckDB）。"""
    recorder: dict[str, Any] = {"codes": [], "full": 0}

    class FakeCalculator:
        def __init__(self, **kwargs: Any) -> None:
            self.init_kwargs = kwargs

        def compute_snapshot_for_all(self, *, progress_cb: Any = None) -> dict[str, Any]:
            recorder["full"] += 1
            return {"status": "success", "success": 0, "failed": 0}

        def compute_snapshot_for_codes(
            self, codes: Any, *, progress_cb: Any = None,
        ) -> dict[str, Any]:
            recorder["codes"].append(list(codes))
            return {"status": "success", "success": len(list(codes)), "failed": 0}

        def compute_price_sensitive_for_codes(
            self, codes: Any, *, force_codes: Any = None, progress_cb: Any = None,
        ) -> dict[str, Any]:
            recorder["codes"].append(list(codes))
            return {"status": "success", "success": len(list(codes)), "failed": 0}

        def refresh_funding_dividend_fields(self, codes: Any) -> dict[str, Any]:
            recorder["codes"].append(list(codes))
            return {"status": "success"}

    monkeypatch.setattr("app.core.indicators.calculator.IndicatorCalculator", FakeCalculator)
    return recorder


def _stub_indicator_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """范围裁决换成"一条都不变"的离线桩（全量路径里唯一会扫指纹的地方）。"""
    plan = IndicatorScopePlan(
        mode="incremental", reason="test_stub", computation_version="test", listed_count=0,
    )
    monkeypatch.setattr(
        indicator_scope, "plan_indicator_scope",
        lambda owner, *args, **kwargs: plan,
    )
    monkeypatch.setattr(indicator_scope, "force_full_requested", lambda owner: False)
    monkeypatch.setattr(indicator_scope, "periodic_full_days", lambda: 30)
    monkeypatch.setattr(
        indicator_scope, "settle_trading_calendar_fingerprint",
        lambda owner, scope_plan: None,
    )
    monkeypatch.setattr(
        indicator_scope, "settle_treasury_curve_fingerprint",
        lambda owner, scope_plan: None,
    )
    monkeypatch.setattr(
        indicator_scope, "commit_indicator_scope",
        lambda owner, scope_plan, step: None,
    )


def _run_flow(
    owner: FakeOwner,
    *,
    max_stocks: int = 0,
    progress: Any = None,
) -> dict[str, Any]:
    """直接跑真实主流程（`update.py` 只是同名委托，这里省掉持锁/建库那层）。"""
    return run_incremental_update_flow(
        owner,
        max_stocks,
        progress,
        "job-retry-only",
        "2026-11-30T12:00:00+00:00",
        None,
        logger=logging.getLogger("app.core.update"),
        # 与 `update.py::_announcement_step_result` 同口径：available → success
        # （未登记的状态码在 aggregate_job_status 里按 partial 处理，别让它假降级）。
        announcement_step_result=lambda result: {
            "status": "success" if (result or {}).get("status") == "available" else "unavailable",
        },
        merge_indicator_steps=lambda *steps, reason=None, **extra: {
            "status": "success", "reason": reason, "sub_steps": list(steps), **extra,
        },
        classify_announcement=lambda title: "other",
        announcement_dividend_category="dividend",
    )


# ─────────────────────────────────────────────────────────────────────────────
# 1. 判据成立 → 只跑重试（价格/财务/业务概览一次都不跑）
# ─────────────────────────────────────────────────────────────────────────────


def test_retry_only_cycle_runs_retries_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = FakeOwner(check_report=_check_report(), retry_step=_retry_step())
    calculator = _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)
    events: list[str] = []

    report = _run_flow(owner, progress=lambda name, step: events.append(name))

    assert report["retry_only"] is True
    assert report["retry_only_evidence"] == {
        "retry_tasks": 1,
        "new_trading_days": 0,
        "latest_local_price_date": TARGET_DATE,
        "target_date": TARGET_DATE,
    }
    # 只有"重试 + 它要求的指标重算"产生了进度事件
    assert events == ["retries", "indicators"]
    assert owner.calls["_retry_failed_tasks"] == 1
    assert owner.calls["_retry_failed_tasks_total"] == 1
    # 价格全量 / 财务 / 业务概览 / ETF / 指数估值 …一次都没被调用
    for name in (
        "_update_prices_incremental",
        "_update_trading_dates",
        "_refresh_universe_metadata",
        "_check_new_announcements",
        "_refresh_financials",
        "_refresh_financial_detail_backfill",
        "_refresh_business_overview",
        "_refresh_capital_history",
        "_refresh_research_statistics",
        "_refresh_etf_prices",
        "_refresh_hk_prices",
        "_refresh_hk_dividends",
        "_refresh_index_valuation",
        "_refresh_analyst_forecast",
        "_refresh_floating_blacklist",
        "_refresh_cashflow_supplement",
        "_refresh_indicator_ext",
        "_refresh_roce",
    ):
        assert owner.calls[name] == 0, f"retry-only 快路径不该调用 {name}"
    # 其余已登记步骤如实记 skipped（reason 可检索）
    assert report["steps"]["prices"] == {
        "status": "skipped", "reason": RETRY_ONLY_SKIPPED_REASON,
    }
    assert report["steps"]["business_overview"]["reason"] == RETRY_ONLY_SKIPPED_REASON
    # 重算只针对"重试成功的那 3 只"，不是全市场
    assert calculator["codes"] == [RETRY_CODES]
    assert calculator["full"] == 0
    assert report["steps"]["retries"]["succeeded"] == 3
    assert report["status"] == "success"


# ─────────────────────────────────────────────────────────────────────────────
# 2. 判据成立但重试仍有失败 → 状态不得提升
# ─────────────────────────────────────────────────────────────────────────────


def test_retry_only_cycle_with_still_failing_stays_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = FakeOwner(
        check_report=_check_report(),
        retry_step=_retry_step(succeeded=2, still_failing=1),
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["retry_only"] is True
    assert report["steps"]["retries"]["still_failing"] == 1
    assert report["steps"]["retries"]["status"] == "partial"
    assert report["status"] == "partial"
    # prices 没有执行，也就没有任何"提升"证据
    assert report["steps"]["prices"]["status"] == "skipped"
    assert "promoted_after_retry" not in report["steps"]["prices"]


# ─────────────────────────────────────────────────────────────────────────────
# 3. 不是 retry-only（有交易日）→ 走完整流程
# ─────────────────────────────────────────────────────────────────────────────


def test_new_trading_days_keeps_full_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-11-30"]),
        retry_step=_retry_step(),
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert owner.calls["_update_prices_incremental"] == 1
    assert owner.calls["_update_trading_dates"] == 1
    assert owner.calls["_refresh_business_overview"] == 1
    assert owner.calls["_refresh_etf_prices"] == 1
    assert "retry_only" not in report
    assert owner.calls["_retry_failed_tasks"] == 1


# ─────────────────────────────────────────────────────────────────────────────
# 4. 重试补齐 → prices partial 提升为 success，整轮 status=success
# ─────────────────────────────────────────────────────────────────────────────


def test_partial_prices_promoted_after_successful_retry(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-11-30"]),
        retry_step=_retry_step(),
        price_step={
            "status": "partial", "success": 5426, "failed": 3,
            "failed_codes": RETRY_CODES,
        },
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = _run_flow(owner)

    prices = report["steps"]["prices"]
    assert prices["status"] == "success"
    assert prices["status_before_retry_promotion"] == "partial"
    assert prices["promoted_after_retry"] is True
    # 原始读数不被粉饰：失败 3 只仍然在步骤里
    assert prices["failed"] == 3
    assert report["status"] == "success"
    assert any(
        "增量更新状态提升: prices partial → success（重试 3/3 成功）" in message
        for message in caplog.messages
    ), caplog.messages


# ─────────────────────────────────────────────────────────────────────────────
# 5. retry-only 成功 → AutoUpdateController 真的写 last_success_at
# ─────────────────────────────────────────────────────────────────────────────


def test_retry_only_success_writes_last_success_at(
    monkeypatch: pytest.MonkeyPatch, duckdb_store, sqlite_store,
) -> None:
    owner = FakeOwner(check_report=_check_report(), retry_step=_retry_step())
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)
    retry_only_report = _run_flow(owner)
    assert retry_only_report["retry_only"] is True
    assert retry_only_report["status"] == "success"

    class FakeUpdater:
        """把上一步真实算出的 retry-only 报告回放给控制器（不跑任何域）。"""

        def __init__(self, **kwargs: Any) -> None:
            self.init_kwargs = kwargs

        def run_incremental_update(
            self, max_stocks: int = 0, *, progress_cb: Any = None, detail_cb: Any = None,
        ) -> dict[str, Any]:
            return retry_only_report

    monkeypatch.setattr("app.core.update.IncrementalUpdater", FakeUpdater)

    controller = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store)
    assert controller.status()["last_success_at"] is None

    controller.run_once()

    persisted = AutoUpdateController(
        duck=duckdb_store, sqlite=sqlite_store,
    ).persisted_status()
    assert persisted["last_success_at"] is not None, (
        "retry-only 快路径成功却没有写 last_success_at —— 数据好了、时间戳还是旧的"
    )
    assert persisted["current_stage"] == "finished"
    assert persisted["progress"]["status"] == "success"


# ─────────────────────────────────────────────────────────────────────────────
# 6. 重试仍有失败 → prices 不得提升（状态如实保留 partial）
# ─────────────────────────────────────────────────────────────────────────────


def test_still_failing_retry_does_not_promote_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-11-30"]),
        retry_step=_retry_step(succeeded=2, still_failing=1),
        price_step={"status": "partial", "success": 5427, "failed": 2},
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["steps"]["prices"]["status"] == "partial"
    assert "promoted_after_retry" not in report["steps"]["prices"]
    assert "status_before_retry_promotion" not in report["steps"]["prices"]
    assert report["steps"]["retries"]["status"] == "partial"
    assert report["status"] == "partial"


# ─────────────────────────────────────────────────────────────────────────────
# 7. 判据不成立 → 正常路径完全不受影响（价格步骤照跑）
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", ["price_target_not_reached", "bounded_update"])
def test_criterion_failure_falls_back_to_normal_path(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    if case == "price_target_not_reached":
        owner = FakeOwner(
            check_report=_check_report(latest_local_price_date="2026-11-25"),
            retry_step=_retry_step(),
        )
        max_stocks = 0
    else:
        # 判据三条都成立，但 --max-stocks 有界更新的语义是"抓 N 只价格"，
        # 跳掉价格步骤会让这个开关变成空操作。
        owner = FakeOwner(check_report=_check_report(), retry_step=_retry_step())
        max_stocks = 5
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner, max_stocks=max_stocks)

    assert owner.calls["_update_prices_incremental"] == 1, f"{case}: 价格步骤必须照跑"
    assert "retry_only" not in report
