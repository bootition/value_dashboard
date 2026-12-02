"""占位摘要（`_lightweight_summary`）的 `dates` 必须说真话（reports/199 §3）。

缺陷：摘要缓存冷启动 / 自动更新持有写锁期间，`/api/data-status/summary` 返回
占位摘要，其中 `data_quality.dates` 是空字典 `{}`。前端据此渲染

    数据可研究：价格截至 —，财报报告期截至 —。

请求是 200，于是页面上没有任何错误提示 —— 用户看到的是一个"看起来像事实的
破折号"。同时 `minimum_data_readiness` 原样复制 `startup_readiness`（预热完成后
是 `checking=False, ready=True`），与顶层 `checking=True` 自相矛盾，前端因此
走进"数据可研究"分支。

本文件钉死四件事：
1. 占位摘要真的去查 `MAX(trade_date)` / `MAX(report_date)`，且**只开一条** SQL；
2. duck 抛异常时退回 `dates == {}` 且**不抛** —— 占位摘要存在的全部意义就是
   "宁可少信息，绝不把页面打挂"；
3. `minimum_data_readiness.checking` 显式为 True（`ready` 保留原值）；
4. 其余占位字段的形状不变（`stale` / `stale_reason` / 计数与 `data_quality` 键集）。
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import app.web.api.data_status as data_status


class _DuckStub:
    """只提供 `_lightweight_summary` 需要的 `read_query`（并记录调用次数）。"""

    def __init__(self, row: dict | None = None, *, error: Exception | None = None) -> None:
        self.row = row
        self.error = error
        self.calls: list[str] = []

    def read_query(self, sql: str, params=None):  # 测试桩
        self.calls.append(sql)
        if self.error is not None:
            raise self.error
        return [self.row if self.row is not None else {}]


class _SqliteStub:
    """`job_logs` 与 `data_refresh_state` 都查不到东西。"""

    def query(self, sql: str, params=None):  # 测试桩
        return []


def _request(duck, startup_readiness: dict | None = None):
    """造一个最小 `request`（只用到 `request.app.state.{duck,sqlite,startup_readiness}`）。"""
    state = SimpleNamespace(
        duck=duck,
        sqlite=_SqliteStub(),
        startup_readiness=(
            startup_readiness
            if startup_readiness is not None
            else {"ready": True, "checking": False, "stock_count": 4923}
        ),
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def test_placeholder_summary_carries_real_dates_in_one_query() -> None:
    duck = _DuckStub({
        "price_latest": date(2026, 12, 1),
        "balance_latest": date(2026, 9, 30),
        "income_latest": date(2026, 9, 30),
        "cash_flow_latest": date(2026, 6, 30),
    })

    dates = data_status._lightweight_summary(_request(duck))["data_quality"]["dates"]

    assert dates["price"] == "2026-12-01"
    assert dates["balance_sheet"]["latest_complete"] == "2026-09-30"
    assert dates["income_statement"]["latest_complete"] == "2026-09-30"
    assert dates["cash_flow"]["latest_complete"] == "2026-06-30"
    # 形状与完整摘要一致：前端不该按摘要来源分叉解析。
    assert dates["balance_sheet"]["latest_record"] == "2026-09-30"
    assert dates["cash_flow"]["latest_record"] == "2026-06-30"
    # 写锁期间每次只读连接都要抢锁：四条日期必须一条 SQL 拿完。
    assert len(duck.calls) == 1


def test_placeholder_summary_swallows_duck_failure_and_keeps_shape() -> None:
    """查日期失败 → `dates == {}`，且**绝不**把占位摘要打挂。"""
    duck = _DuckStub(error=RuntimeError("write lock held by auto-update"))

    summary = data_status._lightweight_summary(_request(duck))

    assert summary["data_quality"]["dates"] == {}
    assert summary["checking"] is True


def test_placeholder_dates_are_null_not_missing_when_tables_are_empty() -> None:
    """空库也要给形状（值为 null），别让前端分不清"查过但没数据"和"字段没实现"。"""
    dates = data_status._lightweight_summary(_request(_DuckStub({})))["data_quality"]["dates"]

    assert dates["price"] is None
    assert dates["balance_sheet"] == {"latest_record": None, "latest_complete": None}
    assert dates["income_statement"] == {"latest_record": None, "latest_complete": None}
    assert dates["cash_flow"] == {"latest_record": None, "latest_complete": None}


def test_placeholder_readiness_is_explicitly_checking() -> None:
    """预热后的 `ready=True, checking=False` 不许直接透传（reports/199 §3）。"""
    summary = data_status._lightweight_summary(_request(_DuckStub({})))

    readiness = summary["data_quality"]["minimum_data_readiness"]
    assert readiness["checking"] is True
    # `ready` 保留原值：它是"上一次已知的判断"，不代表这次摘要算完了。
    assert readiness["ready"] is True
    assert readiness["stock_count"] == 4923
    assert summary["minimum_data_readiness"] is readiness
    assert summary["checking"] is True


def test_placeholder_summary_other_fields_unchanged() -> None:
    """占位摘要的其它契约没被顺手改坏。"""
    summary = data_status._lightweight_summary(_request(_DuckStub({})))

    assert summary["stale"] is True
    assert summary["stale_reason"] == "auto_update_active_no_cache"
    assert summary["checking"] is True
    assert summary["stock_count"] == 0
    assert summary["price_raw_count"] == 0
    assert summary["price_qfq_count"] == 0
    assert summary["retry_count"] == 0
    assert summary["missing_count"] == 0
    assert summary["recent_jobs"] == []
    assert summary["last_update"] is None
    assert set(summary["data_quality"]) == {
        "minimum_data_readiness",
        "dates",
        "dividends",
        "lineage",
        "code_identity",
        "operations",
        "warning_codes",
        "asset_health",
    }
    assert summary["data_quality"]["asset_health"]["tier"] == "cheap"
