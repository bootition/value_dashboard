"""端到端：真实 `retry_list` 写入 → 真实主流程 → 整轮状态（`success_with_retries`）。

## 事故出处（2026-12-11 线上那轮，59 分钟）

```
17:28:39  [增量] 价格更新完成: 成功 5574, 失败 5
17:28:40  [增量] 源侧尚未发布到目标日 2026-12-11：raw 未到 6 只 / qfq 未到 2480 只
17:49:52  增量更新完成: partial（其中 5 只进入重试队列，来源：price_daily×5）  ← 期望 success
17:01:27  [增量] 价格失败 002752: tencent price request failed: (...) (error_kind=source_unavailable)
```

## 根因：**升级成功了，是整轮归并把它扔了**

`_promote_retryable_failures` 的四个条件（`update_parts/flow.py:1457-1476`）**全部成立**：

1. `status_before == "partial"` —— `prices_step._finalize_price_step` 在 `fail_count != 0` 时
   就这么写（`prices_step.py:2175`）；
2. `failed == len(failed_codes)` —— 现场 5 == 5（`failed_codes[:20]` 只在 >20 只时才截断）；
3. `retryable_failure_codes` 的 SQL（`retry_tasks.py:113-119`：`data_type='price_daily'`
   + `retry_count < max_retries` + `error_kind ∈ {source_unavailable, deadline}`）逐条命中
   —— 写入点 `update.py:5114` 的裸 INSERT 落的正是 `data_type='price_daily'` /
   `error_kind='source_unavailable'` / `max_retries=5`(表默认) / `retry_count=0`；
4. 所以 `step["status"] = SUCCESS_WITH_RETRIES`。

**证据**：整轮结束那行的尾巴 `（其中 5 只进入重试队列，来源：price_daily×5）` 由
`_retryable_summary_suffix` 打印，而 `count` 只在升级分支里 `total += len(covered)` 之后
才 >0（`flow.py:1481`）。尾巴能打出来 = 升级**已经发生**。

真正丢状态的是 `app/core/job_status.py::aggregate_job_status`：它的"全部成功"判据在
`_SUCCESS_EQUIVALENT` 里只认 `{success, ok, success_with_retries}`，`executed` 又只排除
`{skipped, deferred}` —— 于是**良性终止态 `up_to_date` 被当成降级**。而 `up_to_date` 是
`hk_prices` 步的常态：`scripts/fetch_hk_prices.py:278`（无待补）/`:420`（脚本主路径）
都返回它，`update.py:1603` 原样写进步骤字典。一轮里只要 hk_prices 没有待补，
整轮就永远 `partial`，与价格那 5 只无关。

## 本文件钉住什么

* 正例：真实 `_record_failure_or_missing`（`update.py:5143`）+ 真实 SQLite 表 + 真实主流程
  → `steps.prices.status == success_with_retries`、整轮 `success`、`failed == 5`、
  `retryable_failures.count == 5`、`retry_list` 里 5 条一条不少；
* 四个**反向**例（不许假绿）：失败没进队列 / `error_kind` 不在白名单 / 失败数 >20 被截断 /
  有 `rejected` 步骤 → 一律仍是 `partial`；
* `up_to_date` 单独一条：它只描述"没有待补数据"，不许把整轮拖成 partial，也不许吞掉真降级。

全部离线：`owner` 复用 `test_partial_vs_retryable.py` 的假域实现（不联网、不碰 `data/`），
但 `sqlite` 是 `conftest.sqlite_store` 给的**真库**（唯一能证明"写入点 ↔ 升级查询点"一致
的东西 —— 假 sqlite 把那条 SQL 用 Python 重写了一遍，正是它掩盖了这个 bug）。
"""

from __future__ import annotations

import json
import logging
import types
from typing import Any

import pytest

from app.core.job_status import aggregate_job_status
from app.core.storage.sqlite_store import SQLiteStore
from app.core.update import IncrementalUpdater
from app.core.update_parts.flow import run_incremental_update_flow
from app.core.update_parts.retry_tasks import SUCCESS_WITH_RETRIES
from tests.regression.test_partial_vs_retryable import (
    FakeOwner,
    _check_report,
    _stub_calculator,
    _stub_indicator_scope,
)

#: 现场那一轮的目标交易日（2026-12-11）。
TARGET_DATE = "2026-12-11"
#: 现场日志里那 5 只失败代码（`价格失败代码 5 只: 000001, 000869, 002752, 003013, 300098`）。
FAILED_CODES = ("000001", "000869", "002752", "003013", "300098")
#: 现场 `价格更新完成: 成功 5574, 失败 5`。
SUCCESS_COUNT = 5574
#: 现场逐只 WARNING 的形状（腾讯连接失败 → `error_kind=source_unavailable`）。
FAILURE_ERROR = "tencent price request failed: ('Connection aborted.', OSError(10054))"
#: `prices_step.handle_price_result` 写队列时带的 extra_json（`prices_step.py:1825-1830`）。
FAILURE_EXTRA_JSON = json.dumps({"adjust": "both"})


# ─────────────────────────────────────────────────────────────────────────────
# 真实写入链路：`prices_step.handle_price_result` → `owner._record_failure_or_missing`
#   → `_record_failure` → INSERT INTO retry_list
# ─────────────────────────────────────────────────────────────────────────────


def _wire_real_queue(owner: FakeOwner, sqlite_store: SQLiteStore) -> FakeOwner:
    """把假 owner 的 sqlite 换成**真库**，并把录入三件套绑回 `IncrementalUpdater`。

    只替换存储与录入实现，域方法仍是假 owner（离线）。这样"写入点"与
    "升级查询点"跑的是同一份生产代码，只有消费者（域刷新）是桩。
    """
    owner.sqlite = sqlite_store
    for name in ("_record_failure", "_record_missing", "_record_failure_or_missing"):
        setattr(owner, name, types.MethodType(getattr(IncrementalUpdater, name), owner))
    return owner


def _queue_price_failures(
    owner: FakeOwner,
    codes: tuple[str, ...] = FAILED_CODES,
    *,
    error_kind: str = "source_unavailable",
) -> None:
    """复刻 `prices_step.handle_price_result` 的失败分支（参数逐字对齐 `prices_step.py:1825`）。"""
    for code in codes:
        owner._record_failure_or_missing(
            code,
            "price_daily",
            "manager",
            FAILURE_ERROR,
            extra_json=FAILURE_EXTRA_JSON,
            error_kind=error_kind,
        )


def _price_step(*, success: int, failed: int, failed_codes: tuple[str, ...]) -> dict[str, Any]:
    """`prices_step._finalize_price_step` 的返回形状（`prices_step.py:2217-2224`）。

    ⚠️ `failed_codes` 在真实实现里是 `failed_codes[:20]` —— 反向用例靠这个截断证明
    "证明不了全部可重试"。
    """
    return {
        "status": "partial" if failed else "success",
        "reason": None,
        "total": success + failed,
        "success": success,
        "failed": failed,
        "failed_codes": list(failed_codes[:20]),
        "qfq_lag_count": 0,
        "xdxr_full_refetch": 0,
        "raw_full_refetch": False,
    }


def _run_flow(owner: FakeOwner) -> dict[str, Any]:
    """跑真实主流程（`max_stocks=0` 全量路径；判据不成立时必走整轮）。"""
    return run_incremental_update_flow(
        owner,
        0,
        None,
        "job-promote-e2e",
        "2026-12-11T09:28:00+00:00",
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


def _make_owner(
    sqlite_store: SQLiteStore,
    *,
    price_step: dict[str, Any],
) -> FakeOwner:
    """现场形状的 owner：本轮**开始时**队列为空（没有 retries 步）。

    `hk_prices` 返回 `up_to_date`（`scripts/fetch_hk_prices.py:278` 无待补时的常态）——
    2026-12-11 那轮 hk_prices 已经并入 26 步日常更新（`f3eb847`，config 默认启用）。
    """
    owner = FakeOwner(
        check_report=_check_report(
            new_trading_days=["2026-12-11"],
            retry_tasks=[],
            latest_local_price_date=TARGET_DATE,
        ),
        price_step=price_step,
        retry_rows=[],
        expected_trading_date=TARGET_DATE,
    )
    _wire_real_queue(owner, sqlite_store)
    owner._refresh_hk_prices = lambda: {
        "status": "up_to_date",
        "reason": None,
        "updated": 0,
        "failed": 0,
        "rows_written": 0,
    }
    return owner


def _retry_rows(sqlite_store: SQLiteStore) -> list[dict[str, Any]]:
    return sqlite_store.query(
        "SELECT stock_code, data_type, retry_count, max_retries, error_kind, next_retry_at "
        "FROM retry_list ORDER BY stock_code"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 正例：5574 成功 / 5 失败且 5 只全部进队列 → success_with_retries + 整轮 success
# ─────────────────────────────────────────────────────────────────────────────


def test_promote_e2e_production_shape_round_is_success(
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = _make_owner(
        sqlite_store,
        price_step=_price_step(
            success=SUCCESS_COUNT, failed=len(FAILED_CODES), failed_codes=FAILED_CODES,
        ),
    )
    _queue_price_failures(owner)
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        report = _run_flow(owner)

    prices = report["steps"]["prices"]
    # ① 步骤级：失败清单/计数一个都不删，只多一个"可重试"结论
    assert prices["status"] == SUCCESS_WITH_RETRIES
    assert prices["status_before_retryable_upgrade"] == "partial"
    assert prices["failed"] == 5
    assert prices["success"] == SUCCESS_COUNT
    assert prices["failed_codes"] == list(FAILED_CODES)
    assert prices["retryable_failed"] == 5
    assert prices["retryable_failed_codes"] == list(FAILED_CODES)
    assert prices["retry_data_types"] == ["price_daily"]
    # ② 整轮：不许被"良性终止态"（hk_prices 的 up_to_date）拖成 partial
    assert report["status"] == "success", report["steps"]
    # ③ 披露：5 只一只不少
    assert report["retryable_failures"]["count"] == 5
    assert report["retryable_failures"]["by_data_type"] == {"price_daily": 5}
    # ④ 队列：5 条都在，且都还"有剩余次数 + 错误种类在白名单"
    rows = _retry_rows(sqlite_store)
    assert [row["stock_code"] for row in rows] == list(FAILED_CODES)
    assert {row["data_type"] for row in rows} == {"price_daily"}
    assert {row["error_kind"] for row in rows} == {"source_unavailable"}
    assert all(row["retry_count"] < row["max_retries"] for row in rows)
    # ⑤ 日志自证
    assert "增量更新完成: success（其中 5 只进入重试队列，来源：price_daily×5）" in (
        caplog.messages
    ), caplog.messages


def test_promote_e2e_queue_is_immediately_retryable(
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`next_retry_at` 的实际取值必须被钉住（决定 5 分钟后走快路径还是又跑整轮）。

    `_record_failure` 是裸 INSERT，不写 `next_retry_at` → NULL；而调度器
    `auto_update_due_reason()` 的判据是 `next_retry_at IS NULL OR <= CURRENT_TIMESTAMP`
    （`app/web/main.py:517-524`）。NULL = **立即到期** → 下一次 5 分钟 tick 得到
    `reason="retry"` → 主流程 `_retry_only_evidence` 走 retry-only 快路径（覆盖率
    ≥95% 时只跑那几只，不重抓 5574 只）。所以这里断言的是"NULL 且到期"，不是
    "排到未来"——排到未来反而会让这 5 只在该窗口内无人补。
    """
    owner = _make_owner(
        sqlite_store,
        price_step=_price_step(
            success=SUCCESS_COUNT, failed=len(FAILED_CODES), failed_codes=FAILED_CODES,
        ),
    )
    _queue_price_failures(owner)
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    _run_flow(owner)

    rows = _retry_rows(sqlite_store)
    assert [row["next_retry_at"] for row in rows] == [None] * len(FAILED_CODES)
    due = sqlite_store.query(
        "SELECT COUNT(*) AS due FROM retry_list "
        "WHERE retry_count < max_retries "
        "AND (next_retry_at IS NULL OR next_retry_at <= CURRENT_TIMESTAMP)"
    )
    assert due[0]["due"] == 5


# ─────────────────────────────────────────────────────────────────────────────
# 反向例 1：失败没进队列（查询不到 / 根本没写） → partial
# ─────────────────────────────────────────────────────────────────────────────


def test_reverse_failure_without_queue_row_stays_partial(
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _make_owner(
        sqlite_store,
        price_step=_price_step(
            success=SUCCESS_COUNT, failed=len(FAILED_CODES), failed_codes=FAILED_CODES,
        ),
    )
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)  # 一条都没入队

    assert _retry_rows(sqlite_store) == []
    assert report["steps"]["prices"]["status"] == "partial"
    assert report["status"] == "partial"
    assert "retryable_failures" not in report


# ─────────────────────────────────────────────────────────────────────────────
# 反向例 2：error_kind 不在白名单（确定性失败，重试同一份数据还是失败） → partial
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error_kind",
    ["unknown", "write_failed", "per_symbol_data_error"],
)
def test_reverse_non_whitelisted_error_kind_stays_partial(
    error_kind: str,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _make_owner(
        sqlite_store,
        price_step=_price_step(
            success=SUCCESS_COUNT, failed=len(FAILED_CODES), failed_codes=FAILED_CODES,
        ),
    )
    _queue_price_failures(owner, error_kind=error_kind)
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    # 队列里确实有 5 条，只是"错误种类本身不可重试" → 不许升级
    assert {row["error_kind"] for row in _retry_rows(sqlite_store)} == {error_kind}
    assert report["steps"]["prices"]["status"] == "partial"
    assert report["status"] == "partial"
    assert "retryable_failures" not in report


# ─────────────────────────────────────────────────────────────────────────────
# 反向例 3：失败数 >20 → `failed_codes[:20]` 截断 → 证明不了"全部可重试" → partial
# ─────────────────────────────────────────────────────────────────────────────


def test_reverse_truncated_failed_codes_stays_partial(
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codes = tuple(f"{index:06d}" for index in range(1, 22))  # 21 只 > 20 的截断线
    owner = _make_owner(
        sqlite_store,
        price_step=_price_step(success=SUCCESS_COUNT, failed=len(codes), failed_codes=codes),
    )
    _queue_price_failures(owner, codes=codes)
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    prices = report["steps"]["prices"]
    # 队列里 21 条全在、全部可重试，但清单只留得下 20 只 → 数目对不上就不许升
    assert len(_retry_rows(sqlite_store)) == 21
    assert prices["failed"] == 21
    assert len(prices["failed_codes"]) == 20
    assert prices["status"] == "partial"
    assert report["status"] == "partial"
    assert "retryable_failures" not in report


# ─────────────────────────────────────────────────────────────────────────────
# 反向例 4：有 rejected 步骤 → 价格步可以升，整轮绝不许 success
# ─────────────────────────────────────────────────────────────────────────────


def test_reverse_rejected_step_keeps_round_partial(
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _make_owner(
        sqlite_store,
        price_step=_price_step(
            success=SUCCESS_COUNT, failed=len(FAILED_CODES), failed_codes=FAILED_CODES,
        ),
    )
    _queue_price_failures(owner)
    owner._refresh_etf_prices = lambda: {
        "status": "rejected",
        "reason": "screening_gate_rejected",
    }
    _stub_calculator(monkeypatch)
    _stub_indicator_scope(monkeypatch)

    report = _run_flow(owner)

    assert report["steps"]["prices"]["status"] == SUCCESS_WITH_RETRIES
    assert report["steps"]["etf_prices"]["status"] == "rejected"
    assert report["status"] == "partial"
    assert report["retryable_failures"]["count"] == 5


# ─────────────────────────────────────────────────────────────────────────────
# 根因单测：`up_to_date` 是良性终止态，不是降级
# ─────────────────────────────────────────────────────────────────────────────


def test_up_to_date_step_never_degrades_the_round() -> None:
    """`hk_prices` 无待补时返回 `up_to_date`（rank 1，与 skipped 同级）。

    它只说明"这一域没有待补数据"，和 `skipped`/`deferred` 一样**不参与**整轮归并；
    它既不许把整轮拖成 partial（2026-12-11 现场），也不许吞掉真降级。
    """
    assert aggregate_job_status({
        "prices": {"status": SUCCESS_WITH_RETRIES},
        "hk_prices": {"status": "up_to_date"},
        "hk_dividends": {"status": "skipped"},
        "indicators": {"status": "success"},
    }) == "success"
    # 只有 up_to_date 的一轮 = 没有任何待补数据 = 成功（`last_success_at` 必须能写）
    assert aggregate_job_status({"hk_prices": {"status": "up_to_date"}}) == "success"
    # 真降级照旧
    assert aggregate_job_status({"hk_prices": {"status": "up_to_date"},
                                 "prices": {"status": "partial"}}) == "partial"
    assert aggregate_job_status({"hk_prices": {"status": "up_to_date"},
                                 "etf_prices": {"status": "failed"}}) == "failed"
    assert aggregate_job_status({"hk_prices": {"status": "up_to_date"},
                                 "etf_prices": {"status": "rejected"}}) == "partial"
