"""多子步骤状态的**归并**（契约 §2）：rejected 不得被 success 覆盖。

## 为什么单独一个模块（依据 S15，reports/140 §2.5 拆分第 6 块）

2026-11-12 P0：旧写法 ``{**后一个子步骤, "full_recompute": 前一个}`` 会让后一个
子步骤的 status 覆盖前一个——于是 ``refresh_treasury_spreads`` 的 success 抹掉了
价格域/财务域重算的 ``rejected``，状态页假绿。修法是把状态裁决交给
:func:`app.core.job_status.merge_step_status`（严重度阶梯），本模块只额外把
success/failed 计数汇总到外层便于观测。

它原本是 `update.py` 顶部的 `_merge_indicator_steps` / `_as_counter`：无状态、
不碰存储，唯一的依赖是 `app.core.job_status`，所以整块平移；`update.py` 里只留
导入别名（既有模式，同 `_NON_RETRYABLE_ERROR_KINDS`），既有调用点与测试
（`tests/regression/test_update_orchestration.py`）一行都不用改。

本包铁律：**禁止** `from app.core.update import ...`（会成循环依赖）；
`app.core.job_status` 不 import 本包，因此这里没有环。
"""

from __future__ import annotations

from typing import Any

from app.core.job_status import merge_step_status


def as_counter(value: Any) -> int:
    """Coerce a step counter to int without letting bad data break a merge."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def merge_indicator_steps(*steps: dict[str, Any] | None) -> dict[str, Any]:
    """Merge indicator sub-steps by severity (contract §2) keeping counters.

    2026-11-12 P0：历史写法 ``{**后一个子步骤, "full_recompute": 前一个}``
    会让后一个子步骤的 status 覆盖前一个——于是 ``refresh_treasury_spreads``
    的 success 抹掉了价格域/财务域重算的 ``rejected``，状态页假绿。
    状态一律交给 :func:`app.core.job_status.merge_step_status`（rejected 最高
    优先级），本函数只额外把 success/failed 计数汇总到外层便于观测。
    """
    merged = merge_step_status(*steps)
    for counter in ("success", "failed"):
        merged[counter] = sum(
            as_counter(step.get(counter)) for step in steps if isinstance(step, dict)
        )
    return merged
