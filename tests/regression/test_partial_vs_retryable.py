"""失败"可重试"与"真 partial"必须分开记账；retry-only 快路径不由覆盖率百分比决定。

事故出处：reports/197 / 2026-11-30（同一条链的上一段：重试把整轮拖下水 + 补好了仍记
partial）；现场取证 2026-12-08 生产日志（当天 4 轮更新里 3 轮 `partial`，而每轮价格阶段
都是 `成功 5574, 失败 1`，失败那只 `error_kind=source_unavailable` 且已进 `retry_list`）。

行为契约（本文件逐条钉住）：

1. 某步骤的失败代码**全部**进得了 `retry_list`（有剩余重试次数、错误类型可重试）→
   该步记 `success_with_retries`，整轮 `aggregate_job_status` 视为 `success`，
   **但失败清单与计数一个都不许删**（report 里仍看得见"这轮失败过 1 只"），并且
   整轮结束那行日志必须自己说出来：
   `增量更新完成: success（其中 1 只进入重试队列，来源：price_daily×1）`；
2. 失败**不可重试**（`legal_empty` / `source_unsupported`，根本没进 retry_list），
   或重试次数已耗尽 → 仍然 `partial`/`failed`。**不许**被"可重试"吞掉；
3. `rejected` 的顶端优先级语义不动：有 rejected 步骤时整轮绝不可能被抬成 success；
4. retry-only 快路径的判据从"本地价格水位已达目标交易日"改成"本轮没有其它真实工作"
   = `new_trading_days == 0` + 目标日价格覆盖率 ≥ 95%（与 `auto_update_due_reason`
   同一个口径）+ 各低频域都未到期。覆盖率 96% 走快路径（价格/财务/ETF 一次都不跑），
   覆盖率 50% 照实跑整轮；
5. 判据自己抛异常 → 回落完整流程且**不抛**（判据只提速，不决定"要不要更新"）；
6. 该门槛与 web 侧门禁的常量逐值一致（core 不许 import web，靠这条断言防漂移）。

全部离线：`owner` 是假的（`duck`/`sqlite` 只回答本文件需要的两条查询），
`IndicatorCalculator` 与 `plan_indicator_scope` 被 monkeypatch —— 不联网、不碰正式库、
不写 `data/`。
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.core.update_parts import indicator_scope
from app.core.update_parts.flow import (
    RETRY_ONLY_PRICE_COVERAGE_MIN,
    RETRY_ONLY_SKIPPED_REASON,
    run_incremental_update_flow,
)
from app.core.update_parts.indicator_scope import IndicatorScopePlan
from app.core.update_parts.retry import (
    RETRYABLE_ERROR_KINDS,
    WRITE_FAILED_ERROR_KIND,
)
from app.core.update_parts.retry_tasks import SUCCESS_WITH_RETRIES

#: 目标交易日（= `owner._latest_expected_trading_date()` 的返回值）。
TARGET_DATE = "2026-12-08"
#: 2026-12-08 生产日志里那只"成功 5574、失败 1"的股票（形状照抄，代码用样本值）。
FAILED_CODE = "600519"
NON_RETRYABLE_KINDS = ("legal_empty", "source_unsupported")
NON_RETRYABLE_KINDS_SET = frozenset(NON_RETRYABLE_KINDS)


# ─────────────────────────────────────────────────────────────────────────────
# 假 store：只回答覆盖率探针与 retry_list 核对这两条查询
# ─────────────────────────────────────────────────────────────────────────────


class FakeDuck:
    """价格库替身：只认"目标日覆盖率"那条聚合查询，别的查询一律空集。"""

    def __init__(self, coverage: tuple[int, int, int] | None) -> None:
        self.coverage = coverage
        self.queries: list[str] = []

    def read_query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        text = " ".join(str(sql).split())
        self.queries.append(text)
        if "price_daily_raw" in text and "listed_codes" in text:
            if self.coverage is None:
                raise RuntimeError("duckdb 打不开（模拟价格库报错）")
            raw_codes, qfq_codes, listed_codes = self.coverage
            return [{
                "raw_codes": raw_codes,
                "qfq_codes": qfq_codes,
                "listed_codes": listed_codes,
            }]
        return []


class FakeSqlite:
    """只有 `retry_list` 与"未知表一律空"的 sqlite 替身（不可能写库）。"""

    def __init__(self, retry_rows: list[dict[str, Any]] | None = None) -> None:
        self.retry_rows = list(retry_rows or [])
        self.queries: list[str] = []

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        text = " ".join(str(sql).split())
        self.queries.append(text)
        if "FROM retry_list" not in text:
            return []
        # 语义照抄 `retry_tasks.retryable_failure_codes` 的入队判据（2026-12-08
        # 复审 P0-2 之后是**白名单**）：data_type 对得上 + 还有剩余重试次数 +
        # error_kind ∈ RETRYABLE_ERROR_KINDS。参数形状 [data_type, *kinds, *codes]。
        args = list(params or [])
        data_type = args[0] if args else None
        kinds = sorted(RETRYABLE_ERROR_KINDS)
        wanted = {str(value) for value in args[1 + len(kinds):]}
        return [
            {"stock_code": str(row["stock_code"])}
            for row in self.retry_rows
            if str(row.get("data_type")) == str(data_type)
            and int(row.get("retry_count", 0)) < int(row.get("max_retries", 5))
            and str(row.get("error_kind") or "unknown") in RETRYABLE_ERROR_KINDS
            and str(row["stock_code"]) in wanted
        ]


def _retry_row(
    code: str = FAILED_CODE,
    *,
    data_type: str = "price_daily",
    retry_count: int = 0,
    max_retries: int = 5,
    error_kind: str = "source_unavailable",
) -> dict[str, Any]:
    """`retry_list` 一行的形状（真实表字段名）。"""
    return {
        "stock_code": code,
        "data_type": data_type,
        "retry_count": retry_count,
        "max_retries": max_retries,
        "error_kind": error_kind,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 假 owner：会打网络 / 写库的域方法全是"记一次调用 + 返回桩结果"
# ─────────────────────────────────────────────────────────────────────────────


class FakeOwner:
    """离线 owner（鸭子类型；与 `IncrementalUpdater` 只共用被流程调用的入口）。

    低频域的水位键常量与间隔属性**照抄真实类的形状**，这样
    `flow._low_freq_domains_due()` 能真的走一遍（它只 `getattr` 这些名字）。
    """

    _CASHFLOW_SUPPLEMENT_STATE_KEY = "cashflow_supplement_last_refresh"
    _BALANCE_SHEET_EXT_STATE_KEY = "balance_sheet_ext_last_refresh"
    _DEDUCTED_PROFIT_STATE_KEY = "deducted_profit_last_refresh"
    _FIXED_ASSETS_STATE_KEY = "fixed_assets_supplement_last_refresh"
    _REGULATORY_METRICS_STATE_KEY = "regulatory_metrics_last_refresh"
    _INDICATOR_EXT_STATE_KEY = "indicator_ext_last_refresh"
    _ETF_PRICES_STATE_KEY = "etf_prices_last_refresh"
    _HK_DIVIDENDS_STATE_KEY = "hk_dividends_last_refresh"

    def __init__(
        self,
        *,
        check_report: Any,
        retry_step: dict[str, Any] | None = None,
        retry_tasks: list[dict[str, Any]] | None = None,
        price_step: dict[str, Any] | None = None,
        expected_trading_date: str = TARGET_DATE,
        coverage: tuple[int, int, int] | None = None,
        retry_rows: list[dict[str, Any]] | None = None,
        due_state_keys: tuple[str, ...] = (),
    ) -> None:
        self.calls: dict[str, int] = {}
        self.duck: Any = FakeDuck(coverage)
        self.sqlite: Any = FakeSqlite(retry_rows)
        self.research_statistics_parallel_workers = 1
        # 低频域开关与间隔（值取 config/default.yaml 的默认档）
        self.cashflow_supplement_auto_enabled = True
        self.cashflow_supplement_refresh_interval_days = 7
        self.balance_sheet_ext_auto_enabled = True
        self.balance_sheet_ext_refresh_interval_days = 7
        self.deducted_profit_auto_enabled = True
        self.deducted_profit_refresh_interval_days = 7
        self.fixed_assets_auto_enabled = True
        self.fixed_assets_refresh_interval_days = 7
        self.regulatory_metrics_auto_enabled = True
        self.regulatory_metrics_refresh_interval_days = 7
        self.indicator_ext_max_age_days = 7
        self.etf_prices_auto_enabled = True
        self.etf_prices_refresh_interval_days = 1
        self.hk_dividends_auto_enabled = True
        self.hk_dividends_refresh_interval_days = 30
        self.buyback_refresh_interval_days = 7
        self._due_state_keys = set(due_state_keys)
        self._check_report = check_report
        self._retry_step = retry_step or {}
        self._retry_tasks = (
            retry_tasks if retry_tasks is not None
            else list(check_report.get("retry_tasks") or [])
        )
        self._price_step = price_step or {"status": "skipped", "reason": "test_stub"}
        self._expected_trading_date = expected_trading_date

    # ── 记录 + 默认桩 ───────────────────────────────────────────────
    def _hit(self, name: str, result: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls[name] = self.calls.get(name, 0) + 1
        if result is not None:
            return dict(result)
        return {"status": "skipped", "reason": "test_stub"}

    def _count(self, name: str) -> int:
        return int(self.calls.get(name, 0))

    # ── 前置检查 / 价格 / 到期判据 ─────────────────────────────────
    def run_incremental_check(self, *, include_announcements: bool = True) -> dict[str, Any]:
        self.calls["run_incremental_check"] = self._count("run_incremental_check") + 1
        return self._check_report

    def _latest_expected_trading_date(self, today: str, *, now: Any = None) -> str:
        self.calls["_latest_expected_trading_date"] = (
            self._count("_latest_expected_trading_date") + 1
        )
        return self._expected_trading_date

    def _refresh_due(self, key: str, interval_days: int) -> bool:
        """判据的唯一实现是真实的 `IncrementalUpdater._refresh_due`；这里只回放水位。"""
        self.calls["_refresh_due"] = self._count("_refresh_due") + 1
        return key in self._due_state_keys

    def _update_trading_dates(self) -> dict[str, Any]:
        return self._hit("_update_trading_dates")

    def _update_prices_incremental(
        self, max_stocks: int, detail_cb: Any = None,
    ) -> dict[str, Any]:
        self.calls["_update_prices_incremental"] = (
            self._count("_update_prices_incremental") + 1
        )
        return dict(self._price_step)

    def _load_tech_recompute_pending(self) -> list[str]:
        self.calls["_load_tech_recompute_pending"] = (
            self._count("_load_tech_recompute_pending") + 1
        )
        return []

    def _load_technical_pending(self) -> list[str]:
        self.calls["_load_technical_pending"] = self._count("_load_technical_pending") + 1
        return []

    # ── 股票池 / 公告 / 财务 ───────────────────────────────────────
    def _share_capital_fingerprint(self) -> str:
        self.calls["_share_capital_fingerprint"] = (
            self._count("_share_capital_fingerprint") + 1
        )
        return "same"

    def _refresh_universe_metadata(self) -> dict[str, Any]:
        return self._hit("_refresh_universe_metadata")

    def _check_new_announcements(self, *, persist: bool = False, **kwargs: Any) -> dict[str, Any]:
        self.calls["_check_new_announcements"] = self._count("_check_new_announcements") + 1
        return {
            "status": "available", "checked_remote": True,
            "affected_stock_codes": [], "affected_announcements": {},
            "all_new_announcements": {}, "errors": [],
        }

    def _pending_announcement_items(self) -> list[dict[str, Any]]:
        self.calls["_pending_announcement_items"] = (
            self._count("_pending_announcement_items") + 1
        )
        return []

    def _is_b_share_stock(self, code: str) -> bool:
        self.calls["_is_b_share_stock"] = self._count("_is_b_share_stock") + 1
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
        self.calls["_refresh_financials"] = self._count("_refresh_financials") + 1
        return {"status": "success", "succeeded_codes": list(codes), "failed_codes": []}

    def _refresh_market_actions(self, codes: Any, **kwargs: Any) -> dict[str, Any]:
        return self._hit("_refresh_market_actions")

    def _refresh_financial_detail_backfill(self, **kwargs: Any) -> dict[str, Any]:
        self.calls["_refresh_financial_detail_backfill"] = (
            self._count("_refresh_financial_detail_backfill") + 1
        )
        return {"status": "skipped", "reason": "test_stub", "succeeded_codes": []}

    # ── 公司行动 / 宏观 / 补采域 ───────────────────────────────────
    def _refresh_buyback(self) -> dict[str, Any]:
        self.calls["_refresh_buyback"] = self._count("_refresh_buyback") + 1
        return {"status": "skipped", "reason": "test_stub", "changed_codes": []}

    def _refresh_funding(self) -> dict[str, Any]:
        self.calls["_refresh_funding"] = self._count("_refresh_funding") + 1
        return {"status": "skipped", "reason": "test_stub", "changed_codes": []}

    def _resolve_legal_empty_funding_missing(self) -> int:
        self.calls["_resolve_legal_empty_funding_missing"] = (
            self._count("_resolve_legal_empty_funding_missing") + 1
        )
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
        self.calls["_cleanup_unretryable_tasks"] = (
            self._count("_cleanup_unretryable_tasks") + 1
        )
        return 0

    def _cleanup_completed_announcement_retries(self) -> int:
        self.calls["_cleanup_completed_announcement_retries"] = (
            self._count("_cleanup_completed_announcement_retries") + 1
        )
        return 0

    def _cleanup_redundant_index_valuation_retries(self) -> int:
        self.calls["_cleanup_redundant_index_valuation_retries"] = (
            self._count("_cleanup_redundant_index_valuation_retries") + 1
        )
        return 0

    def _resolve_complete_missing_records(self) -> int:
        self.calls["_resolve_complete_missing_records"] = (
            self._count("_resolve_complete_missing_records") + 1
        )
        return 0

    def _cleanup_redundant_retries(self, expected_date: str) -> int:
        self.calls["_cleanup_redundant_retries"] = (
            self._count("_cleanup_redundant_retries") + 1
        )
        return 0

    def _check_retry_tasks(self) -> list[dict[str, Any]]:
        self.calls["_check_retry_tasks"] = self._count("_check_retry_tasks") + 1
        return list(self._retry_tasks)

    def _retry_failed_tasks(self, tasks: list[dict]) -> dict[str, Any]:
        self.calls["_retry_failed_tasks"] = self._count("_retry_failed_tasks") + 1
        step = dict(self._retry_step)
        step["recompute_codes"] = list(step.get("recompute_codes") or [])
        return step

    # ── 派生域 / 指标 ─────────────────────────────────────────────
    def _refresh_indicator_ext(self) -> dict[str, Any]:
        return self._hit("_refresh_indicator_ext")

    def _refresh_roce(self) -> dict[str, Any]:
        return self._hit("_refresh_roce")

    def _stale_financial_snapshot_codes(self) -> list[str]:
        self.calls["_stale_financial_snapshot_codes"] = (
            self._count("_stale_financial_snapshot_codes") + 1
        )
        return []

    def _stale_price_snapshot_codes(self) -> list[str]:
        self.calls["_stale_price_snapshot_codes"] = (
            self._count("_stale_price_snapshot_codes") + 1
        )
        return []

    def _finalize_tech_recompute(self, step: dict, pending: list[str]) -> int:
        self.calls["_finalize_tech_recompute"] = self._count("_finalize_tech_recompute") + 1
        return 0

    def _finalize_technical_pending(self, step: dict, pending: list[str]) -> int:
        self.calls["_finalize_technical_pending"] = (
            self._count("_finalize_technical_pending") + 1
        )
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


def _price_step(failed: int = 1) -> dict[str, Any]:
    """价格步结果的形状（`prices_step._finalize_price_step` 的字段名）。"""
    codes = [FAILED_CODE] if failed else []
    return {
        "status": "partial",
        "reason": None,
        "total": 5575,
        "success": 5575 - failed,
        "failed": failed,
        "failed_codes": codes,
        "qfq_lag_count": 0,
        "xdxr_full_refetch": 0,
        "raw_full_refetch": False,
    }


def _stub_calculator(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """指标计算器替换成记录调用次数的假实现（不碰 DuckDB）。"""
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
        indicator_scope, "plan_indicator_scope", lambda owner, *args, **kwargs: plan,
    )
    monkeypatch.setattr(indicator_scope, "force_full_requested", lambda owner: False)
    monkeypatch.setattr(indicator_scope, "periodic_full_days", lambda: 30)
    monkeypatch.setattr(
        indicator_scope, "settle_trading_calendar_fingerprint", lambda owner, plan: None,
    )
    monkeypatch.setattr(
        indicator_scope, "settle_treasury_curve_fingerprint", lambda owner, plan: None,
    )
    monkeypatch.setattr(
        indicator_scope, "commit_indicator_scope", lambda owner, plan, step: None,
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
        "job-partial-vs-retryable",
        "2026-12-08T12:00:00+00:00",
        None,
        logger=logging.getLogger("app.core.update"),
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
# 1. 价格步失败 1 只且可重试 → success_with_retries / 整轮 success / 队列 1 条
# ─────────────────────────────────────────────────────────────────────────────


def test_retryable_price_failure_becomes_success_with_retries(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    owner = FakeOwner(
        # 现场形状：这一轮**开始时**队列是空的（所以不存在 retries 步骤），
        # 价格步自己失败了 1 只 → 它落进了 retry_list（下面 retry_rows 就是那 1 条）。
        check_report=_check_report(new_trading_days=["2026-12-08"], retry_tasks=[]),
        price_step=_price_step(failed=1),
        retry_rows=[_retry_row()],
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = _run_flow(owner)

    prices = report["steps"]["prices"]
    assert prices["status"] == SUCCESS_WITH_RETRIES
    assert prices["status_before_retryable_upgrade"] == "partial"
    # 失败清单/计数一个都不许删（不许用"可重试"把失败藏起来）
    assert prices["failed"] == 1
    assert prices["failed_codes"] == [FAILED_CODE]
    assert prices["retryable_failed"] == 1
    assert prices["retryable_failed_codes"] == [FAILED_CODE]
    assert prices["retry_data_types"] == ["price_daily"]
    # 整轮按 success 归并
    assert report["status"] == "success"
    # 披露：顶层也留了"哪些步骤、几个来源"
    assert report["retryable_failures"]["count"] == 1
    assert report["retryable_failures"]["by_data_type"] == {"price_daily": 1}
    # 日志自证：整轮结束那一行必须自己说出来
    assert "增量更新完成: success（其中 1 只进入重试队列，来源：price_daily×1）" in (
        caplog.messages
    ), caplog.messages


def test_retryable_upgrade_requires_a_live_queue_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`retry_list` 里查不到那只失败（例如查询报错/没入队）→ 不许升级。"""
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-12-08"], retry_tasks=[]),
        price_step=_price_step(failed=1),
        retry_rows=[],  # 队列里没有它
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["steps"]["prices"]["status"] == "partial"
    assert report["status"] == "partial"
    assert "retryable_failures" not in report


# ─────────────────────────────────────────────────────────────────────────────
# 1b. P0-2 白名单验收：确定性失败的 error_kind 一律不许升级（假绿红线）
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("case", "error_kind"),
    [
        # `_record_failure` 不传 kind 时的默认值；典型来源是**写库失败**。
        pytest.param("write_like_unknown", "unknown", id="unknown"),
        # 单票列缺失/解析失败：口径/格式坏了，重试同一份数据还是坏。
        pytest.param("per_symbol", "per_symbol_data_error", id="per_symbol_data_error"),
        # 2026-12-08 新增的独立取值：抓取成功、落库异常。
        pytest.param("write_failed", WRITE_FAILED_ERROR_KIND, id="write_failed"),
    ],
)
def test_deterministic_error_kinds_are_never_promoted(
    monkeypatch: pytest.MonkeyPatch, case: str, error_kind: str,
) -> None:
    """P0-2：`unknown` / `per_symbol_data_error` / `write_failed` → **仍然 partial**。

    复审实测（内存 sqlite 复现）：旧判据是黑名单
    `error_kind NOT IN {legal_empty, source_unsupported}`，而那两类在录入阶段就
    转成 `missing_list`、根本进不了 retry_list —— 黑名单对已进队的行等价于
    "什么都不挡"。于是 `unknown`（写库失败的默认值）与 `per_symbol_data_error`
    （永久性单票数据错误）都被判成"可重试"，整轮被记成 success 并推进
    `last_success_at`；**而且会自我续期**（耗尽 max_retries 时行被删转
    missing_list，下一轮同股再失败重新 INSERT → retry_count 回到 0 → 又"可重试"）。

    现在只有 `RETRYABLE_ERROR_KINDS = {source_unavailable, deadline}` 能升。
    """
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-12-08"], retry_tasks=[]),
        price_step=_price_step(failed=1),
        # 这只**确实**在队列里、也还有剩余重试次数 —— 唯一的问题就是错误种类。
        retry_rows=[_retry_row(error_kind=error_kind, retry_count=0)],
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["steps"]["prices"]["status"] == "partial", case
    assert report["status"] == "partial", case
    assert report["steps"]["prices"]["failed"] == 1, case
    assert "retryable_failures" not in report, case
    # 失败清单/计数一个都不许被"可重试"抹掉
    assert report["steps"]["prices"]["failed_codes"] == [FAILED_CODE], case


@pytest.mark.parametrize("error_kind", sorted(RETRYABLE_ERROR_KINDS))
def test_whitelisted_source_error_kinds_can_be_promoted(
    monkeypatch: pytest.MonkeyPatch, error_kind: str,
) -> None:
    """正例：白名单里的两类（源不可用 / 适配器预算耗尽）**必须**照旧能升。

    修 P0-2 不许顺手把"源侧真的会自己好起来"的那两类也堵掉 —— 那会让
    `source_unavailable`（生产常态：`fetch timeout after 45s`）重新把整轮拖成
    partial，正好是 D 这份改动要解决的问题。
    """
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-12-08"], retry_tasks=[]),
        price_step=_price_step(failed=1),
        retry_rows=[_retry_row(error_kind=error_kind)],
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["steps"]["prices"]["status"] == SUCCESS_WITH_RETRIES, error_kind
    assert report["steps"]["prices"]["retryable_failed_codes"] == [FAILED_CODE]
    assert report["status"] == "success"
    assert report["retryable_failures"]["by_data_type"] == {"price_daily": 1}


def test_whitelist_is_the_documented_two_kinds() -> None:
    """白名单内容本身也要钉住（防止有人"顺手加一个"扩大假绿面）。"""
    assert frozenset({"source_unavailable", "deadline"}) == RETRYABLE_ERROR_KINDS
    assert WRITE_FAILED_ERROR_KIND not in RETRYABLE_ERROR_KINDS
    assert "unknown" not in RETRYABLE_ERROR_KINDS
    assert "per_symbol_data_error" not in RETRYABLE_ERROR_KINDS
    assert not (NON_RETRYABLE_KINDS_SET & RETRYABLE_ERROR_KINDS)


# ─────────────────────────────────────────────────────────────────────────────
# 2. 不可重试的失败 → 仍然是 partial（不许被"可重试"吞掉）
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", ["legal_empty_no_queue_row", "retries_exhausted"])
def test_non_retryable_failure_stays_partial(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    retry_rows = (
        []
        # `legal_empty` 的失败在录入阶段就转成 missing_list，队列里根本没有它。
        if case == "legal_empty_no_queue_row"
        # 重试次数已经耗尽：`retry_count == max_retries` → 不在"还会补上"的集合里。
        else [_retry_row(error_kind="source_unavailable", retry_count=5, max_retries=5)]
    )
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-12-08"], retry_tasks=[]),
        price_step=_price_step(failed=1),
        retry_rows=retry_rows,
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["steps"]["prices"]["status"] == "partial", case
    assert report["status"] == "partial", case
    assert report["steps"]["prices"]["failed"] == 1, case
    assert "retryable_failures" not in report, case


def test_truncated_failed_code_list_cannot_prove_all_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`failed=3` 但清单只留 1 只（真实现的 `failed_codes[:20]` 截断）→ 不升级。"""
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-12-08"], retry_tasks=[]),
        price_step={
            "status": "partial", "total": 5575, "success": 5572,
            "failed": 3, "failed_codes": [FAILED_CODE],
        },
        retry_rows=[_retry_row()],
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["steps"]["prices"]["status"] == "partial"
    assert report["status"] == "partial"


def test_rejected_step_is_never_aggregated_into_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`rejected` 的顶端优先级不许被新状态动到。"""

    class RejectedOwner(FakeOwner):
        def _refresh_regulatory_metrics(self) -> dict[str, Any]:
            self.calls["_refresh_regulatory_metrics"] = (
                self._count("_refresh_regulatory_metrics") + 1
            )
            return {"status": "rejected", "reason": "publish_gate_blocked"}

    owner = RejectedOwner(
        check_report=_check_report(new_trading_days=["2026-12-08"], retry_tasks=[]),
        price_step=_price_step(failed=1),
        retry_rows=[_retry_row()],
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    # 价格步照样按新状态如实入册……
    assert report["steps"]["prices"]["status"] == SUCCESS_WITH_RETRIES
    assert report["steps"]["regulatory_metrics"]["status"] == "rejected"
    # ……但整轮绝不可能因此变成 success
    assert report["status"] == "partial"


# ─────────────────────────────────────────────────────────────────────────────
# 3. 重试成功后状态提升（`_promote_prices_after_retry`）也认识新状态
# ─────────────────────────────────────────────────────────────────────────────


def test_retry_completion_promotes_success_with_retries_to_success(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    owner = FakeOwner(
        check_report=_check_report(new_trading_days=["2026-12-08"]),
        price_step=_price_step(failed=1),
        retry_step={
            "status": "success", "total": 1, "succeeded": 1, "still_failing": 0,
            "recompute_codes": [FAILED_CODE],
        },
        retry_rows=[_retry_row()],
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = _run_flow(owner)

    prices = report["steps"]["prices"]
    assert prices["status"] == "success"
    assert prices["promoted_after_retry"] is True
    assert prices["status_before_retry_promotion"] == SUCCESS_WITH_RETRIES
    assert report["status"] == "success"
    assert any(
        "增量更新状态提升: prices success_with_retries → success（重试 1/1 成功）"
        in message
        for message in caplog.messages
    ), caplog.messages


# ─────────────────────────────────────────────────────────────────────────────
# 4. retry-only 快路径的新判据：覆盖率达标就只跑重试
# ─────────────────────────────────────────────────────────────────────────────


def test_retry_only_fast_path_when_coverage_meets_threshold(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # 5,575 只在上市，目标日 raw 覆盖 5,352 只 = 96%（旧判据"没到 100% 就别想走
    # 快路径"在这里必然失败；新判据只看"还有没有真实抓取工作"）。
    owner = FakeOwner(
        # 本地水位**停在 3 天前**也一样走快路径：判据是覆盖率，不是 MAX(trade_date)。
        check_report=_check_report(latest_local_price_date="2026-12-05"),
        retry_tasks=[{"id": 1}],
        retry_step={
            "status": "success", "total": 1, "succeeded": 1, "still_failing": 0,
            "recompute_codes": [],
        },
        coverage=(5352, 5352, 5575),
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)
    events: list[str] = []

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = _run_flow(owner, progress=lambda name, step: events.append(name))

    assert report["retry_only"] is True
    evidence = report["retry_only_evidence"]
    assert evidence["price_coverage"]["raw_ratio"] == 0.96
    assert evidence["latest_local_price_date"] == "2026-12-05"
    assert evidence["target_date"] == TARGET_DATE
    # 价格 / 财务 / ETF / 业务概览一次都不跑
    for name in (
        "_update_prices_incremental",
        "_update_trading_dates",
        "_refresh_financials",
        "_refresh_business_overview",
        "_refresh_etf_prices",
        "_refresh_index_valuation",
        "_refresh_floating_blacklist",
    ):
        assert owner._count(name) == 0, f"retry-only 快路径不该调用 {name}"
    assert events == ["retries"], events
    assert report["steps"]["prices"] == {
        "status": "skipped", "reason": RETRY_ONLY_SKIPPED_REASON,
    }
    # 快路径生效这件事本身也要能自证
    assert any("retry-only 快路径生效" in message for message in caplog.messages), (
        caplog.messages
    )


def test_low_price_coverage_keeps_the_full_round(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # 50% 覆盖率 = 还有真抓取工作（`auto_update_due_reason() == "raw"` 的那种轮次）
    owner = FakeOwner(
        check_report=_check_report(),
        retry_tasks=[{"id": 1}],
        coverage=(2787, 2787, 5575),
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = _run_flow(owner)

    assert "retry_only" not in report
    assert owner._count("_update_prices_incremental") == 1
    assert owner._count("_refresh_business_overview") == 1
    assert owner._count("_refresh_etf_prices") == 1
    assert any("价格覆盖率" in message and "跑整轮" in message for message in caplog.messages), (
        caplog.messages
    )


def test_due_low_frequency_domain_keeps_the_full_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖率达标但某个低频域到期 → 不许用快路径把它的更新吞掉。"""
    owner = FakeOwner(
        check_report=_check_report(),
        retry_tasks=[{"id": 1}],
        coverage=(5575, 5575, 5575),
        due_state_keys=(FakeOwner._ETF_PRICES_STATE_KEY,),
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert "retry_only" not in report
    assert owner._count("_update_prices_incremental") == 1
    assert owner._count("_refresh_etf_prices") == 1


# ─────────────────────────────────────────────────────────────────────────────
# 5. 判据抛异常 → 回落整轮且不抛
# ─────────────────────────────────────────────────────────────────────────────


def test_evidence_exception_falls_back_to_full_round(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """判据自己炸了（价格库查询报错）→ 跑整轮，异常不许冒到调用方。"""

    class RaisingCheckReport(dict):
        """`check_report` 的 `.get()` 直接炸（模拟判据内部异常）。"""

        def get(self, key: str, default: Any = None) -> Any:  # noqa: D401
            raise RuntimeError("交易日历读不出来（模拟）")

    owner = FakeOwner(
        check_report=RaisingCheckReport(_check_report()),
        retry_tasks=[{"id": 1}],
        coverage=(5575, 5575, 5575),
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = _run_flow(owner)  # 不许抛

    assert "retry_only" not in report
    assert owner._count("_update_prices_incremental") == 1
    assert any("retry-only 判据异常，回落完整流程" in message for message in caplog.messages), (
        caplog.messages
    )


def test_price_library_error_falls_back_to_full_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖率查询报错（价格库在但查不了）→ 回落整轮，绝不"看起来没事"。"""
    owner = FakeOwner(
        check_report=_check_report(),
        retry_tasks=[{"id": 1}],
        coverage=None,  # FakeDuck 在覆盖率查询上抛 RuntimeError
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert "retry_only" not in report
    assert owner._count("_update_prices_incremental") == 1


# ─────────────────────────────────────────────────────────────────────────────
# 6. 门槛与 web 侧门禁同一口径（core 不许 import web，靠这条断言防漂移）
# ─────────────────────────────────────────────────────────────────────────────


def test_coverage_threshold_matches_auto_update_due_gate() -> None:
    web_main = pytest.importorskip("app.web.main")
    gate_threshold = getattr(web_main, "_AUTO_UPDATE_PRICE_COVERAGE_MIN", None)
    if gate_threshold is None:
        pytest.skip("web 侧门禁常量已改名/搬家，请同步 flow.py 的复用来源")
    assert gate_threshold == RETRY_ONLY_PRICE_COVERAGE_MIN, (
        "retry-only 快路径的覆盖率门槛与 auto_update_due_reason 漂移了："
        f"{RETRY_ONLY_PRICE_COVERAGE_MIN} != {gate_threshold}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 7. `success_with_retries` 必须登记进严重度表（P1-6：否则任何别的消费者按 partial）
# ─────────────────────────────────────────────────────────────────────────────


def test_success_with_retries_is_registered_in_job_status_severity() -> None:
    """`success_with_retries` 的 rank 必须与 success 同级、且**区别于** partial。

    事故同源：`job_status.py` 对**未登记**的状态一律按 partial（rank 3）处理，
    `up_to_date` 踩过同一个坑。而 `success_with_retries` 会随 `progress_json` /
    `job_logs.details_json` 一起落库并被前端与后续代码消费 —— 没登记就等于
    "任何不看整轮 report['status'] 的消费者都把这一轮当降级"。

    ``_aggregate_report_status`` 的归一（success_with_retries → success）保留为
    **第二道防线**，不是唯一防线。
    """
    from app.core import job_status

    severity = job_status._STATUS_SEVERITY
    assert "success_with_retries" in severity, "新状态必须登记进严重度表"
    assert severity["success_with_retries"] == severity["success"]
    assert severity["success_with_retries"] < severity["partial"], (
        "rank 必须与 partial 区分：它表示'失败都会在下一轮自动补上'，不是降级"
    )
    # 未经 `_aggregate_report_status` 归一也要能正确归并
    assert job_status.aggregate_job_status(
        {"prices": {"status": SUCCESS_WITH_RETRIES}, "indicators": {"status": "success"}}
    ) == "success"
    # 与真 partial 混在一起仍然 partial（不许被抬成 success）
    assert job_status.aggregate_job_status(
        {"prices": {"status": SUCCESS_WITH_RETRIES}, "etf_prices": {"status": "partial"}}
    ) == "partial"
    # rejected 的顶端优先级一字不动
    assert job_status.merge_step_status(
        {"status": "rejected", "reason": "publish_gate_blocked"},
        {"status": SUCCESS_WITH_RETRIES},
    )["status"] == "rejected"
