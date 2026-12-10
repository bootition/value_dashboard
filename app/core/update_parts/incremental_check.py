"""增量检查的**裁决口径**（2026-12-10 P0：`needs_update=False` 误判）。

`IncrementalUpdater.run_incremental_check()` 只负责把事实收集齐
（`new_trading_days` / `latest_local_price_date` / 公告 / 重试），"要不要更新"的
裁决集中在这里，理由：

* 它必须与 Web 侧 `app/web/main.py::auto_update_due_reason()` **同口径** ——
  目标交易日来自 `update_parts.calendar.latest_expected_trading_date()` 这唯一
  一份算法，价格缺口来自 `flow.target_date_price_gap()`（同一个 95% 覆盖率门槛
  与同一份覆盖率查询）。本模块只做"或"运算，不复制任何字面量/阈值/SQL。
* 两边结论不一致时**以缺数据为准**（宁可多跑一轮，不许漏一天行情）：
  日历算不出目标日 / 覆盖率测不了 → 回落到"本地水位 < 目标日"的旧判据。

事故原句（2026-12-10，已在 `calendar.py` 记录完整算式）：旧 `_check_new_trading_days`
拿"远端日历 − 本地日历表"，12-09/12-10 早已写进本地日历 → 差集为空 → 报
`needs_update=False, new_trading_days=0`，而 Web 侧同一时刻算出
`到期(raw)：2026-12-10 覆盖率 raw=0.0%`。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from app.core.financial_period import cn_now
from app.core.update_parts import calendar, flow

__all__ = ["apply_verdict"]


def apply_verdict(
    report: dict[str, Any],
    owner: Any,
    *,
    now: datetime | None = None,
    logger: logging.Logger,
) -> dict[str, Any]:
    """补齐 `target_trade_date` / `price_coverage` / `needs_update` / `blocked`。

    入参 `report` 必须已有：`new_trading_days`、`latest_local_price_date`、
    `retry_tasks`、`announcement_check`（`run_incremental_check()` 的前 3 步）。
    """
    local_now = now or cn_now()
    report["target_trade_date"] = calendar.latest_expected_trading_date(
        owner.sqlite, now=local_now, logger=logger,
    )
    price_gap, coverage = flow.target_date_price_gap(
        owner, report["target_trade_date"], report["latest_local_price_date"],
        logger=logger,
    )
    report["price_coverage"] = coverage
    report["needs_update"] = bool(
        report["new_trading_days"]
        or report["retry_tasks"]
        or report["latest_local_price_date"] is None
        or report["announcement_check"]["status"] in {"unavailable", "partial"}
        or price_gap
    )
    report["blocked"] = report["announcement_check"]["status"] in {"unavailable", "partial"}
    logger.info(
        "增量检查完成: needs_update=%s, new_trading_days=%d, retry_tasks=%d, "
        "目标交易日=%s, 本地最新=%s, 覆盖率=%s",
        report["needs_update"], len(report["new_trading_days"]),
        len(report["retry_tasks"]), report["target_trade_date"],
        report["latest_local_price_date"],
        None if coverage is None else (
            f"raw={coverage['raw_ratio'] * 100:.1f}%"
            f"/qfq={coverage['qfq_ratio'] * 100:.1f}%"
        ),
    )
    return report
