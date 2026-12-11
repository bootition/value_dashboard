"""Truthful aggregation for multi-step job outcomes."""

from __future__ import annotations

from typing import Any

__all__ = ["aggregate_job_status", "merge_step_status"]

# 2026-11-12 契约 §2：严重度阶梯。数值越大越严重，用于"最坏步骤"归并。
# rejected 位于顶端：一次被门禁拒绝的步骤绝不能被后续 success 覆盖。
_STATUS_SEVERITY: dict[str, int] = {
    "rejected": 5,
    "failed": 4,
    "error": 4,
    "partial": 3,
    "success": 2,
    "ok": 2,
    # 2026-12-08 复审 P1-6：`success_with_retries` = "本步有失败，但每一条失败都已进
    # `retry_list` 且还有剩余重试次数"（定义在
    # `app/core/update_parts/retry_tasks.py::SUCCESS_WITH_RETRIES`）。
    # 它**与 success 同级**（rank 2，不是 3）：语义上"数据会在下一轮自动补上"，
    # 失败清单/计数仍原样留在步骤字典里可查。此前未登记 → 落到
    # `_UNKNOWN_STATUS_RANK` = partial，任何按 rank 归并/展示的消费者（不只是整轮那
    # 一个归并点）都会把它当降级——正是 `up_to_date` 踩过的同一个坑。
    "success_with_retries": 2,
    # 2026-12-04：`up_to_date` 是"没有待补数据"的**良性**终止态（hk_prices 等
    # 按数据侧判待补的低频域会产生它）。此前未登记 → 落到 _UNKNOWN_STATUS_RANK
    # = partial → 前端显示"未知状态"且 last_success_at 不写。与 skipped 同级。
    # ⚠️ 2026-12-11：只登记 rank **不够**。`aggregate_job_status` 的"全部成功"
    # 判据按 `_SUCCESS_EQUIVALENT` 走、`executed` 又只排除 skipped/deferred，
    # 于是 `up_to_date` 仍被当成降级 —— 见 `_BENIGN_TERMINAL_STATUSES`。
    "up_to_date": 1,
    "skipped": 1,
}
# 与 success 同义的状态（`success_with_retries` 归并后仍是 success）。
# `aggregate_job_status` 的"全部成功"判据必须按这个集合走，否则登记了 rank 也
# 白搭：它原来只认 {"success", "ok"} → 整轮仍会被判成 partial。
_SUCCESS_EQUIVALENT: frozenset[str] = frozenset(
    {"success", "ok", "success_with_retries"}
)
#: **良性终止态**：这些状态既不说明"跑成功了"，也不说明"降级了"，因此不参与
#: 整轮归并（`aggregate_job_status` 的 executed 集合把它们当"没执行"）。
#:
#: * ``skipped`` / ``deferred`` —— 未执行 / 预算或冷却用完顺延（有界续传）；
#: * ``up_to_date`` —— "这一域没有待补数据"（2026-12-11 追加）。它是
#:   `scripts/fetch_hk_prices.py` 无待补时的返回值，由
#:   `update.py::_refresh_hk_prices` 原样写进步骤字典，**每轮都会出现**。
#:   只登记 `_STATUS_SEVERITY` 的 rank 而漏了这一处，就会出现 2026-12-11 线上
#:   那一幕：价格步的 5 只失败**全部**已进 retry_list、升级日志也打了
#:   （`增量更新完成: partial（其中 5 只进入重试队列…）`），整轮却因为 hk_prices
#:   报了 `up_to_date` 而永远 `partial`、`last_success_at` 不写。
_BENIGN_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"skipped", "deferred", "up_to_date"}
)
# 未登记的状态码按 partial 处理（保守：不认识的情况不允许显示为成功）。
_UNKNOWN_STATUS_RANK = _STATUS_SEVERITY["partial"]


def _step_status(step: dict[str, Any] | None) -> str:
    """Normalize one step's status without inventing a success."""
    raw = step.get("status") if isinstance(step, dict) else step
    text = str(raw).strip().lower() if raw is not None else ""
    return text or "partial"


def _status_rank(status: str) -> int:
    return _STATUS_SEVERITY.get(status, _UNKNOWN_STATUS_RANK)


def aggregate_job_status(steps: dict[str, Any]) -> str:
    """Derive a parent status without hiding failed or incomplete steps."""
    statuses = [
        str(step.get("status", "partial")) if isinstance(step, dict) else str(step)
        for step in steps.values()
    ]
    # 文本归一与 :func:`_step_status` 同口径：大小写/首尾空白不改变语义
    # （`" UP_TO_DATE "` 不是降级）；未登记/空值仍按未知 → partial 档处理。
    normalized = [status.strip().lower() for status in statuses]
    # `deferred` = 本轮预算/冷却用完、顺延到下一轮继续（有界续传），**不是失败**。
    # 2026-11-21 实测：cashflow_supplement / balance_sheet_ext / deducted_profit /
    # fixed_assets 常态 `deferred`（`all_pending_in_cooldown`），旧聚合把它们当
    # "非 success" → 整轮永远 partial → 真失败被淹没。按 `skipped` 同级处理，
    # deferred 的数量仍在各自 step 的 details 里如实可查。
    # 2026-12-11：`up_to_date`（hk_prices 等按数据侧判待补的域"没有待补数据"）
    # 与它们同级，同样**不参与**归并 —— 见 :data:`_BENIGN_TERMINAL_STATUSES`。
    executed = [
        status for status in normalized if status not in _BENIGN_TERMINAL_STATUSES
    ]
    if not executed or all(status in _SUCCESS_EQUIVALENT for status in executed):
        return "success"
    if all(status in {"failed", "error"} for status in executed):
        return "failed"
    return "partial"


def merge_step_status(
    *steps: dict[str, Any] | None,
    reason: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Merge child step results into one truthful parent step (contract §2).

    2026-11-12 P0 修复：此前 update.py 用
    ``{**后一个子步骤, "full_recompute": 前一个}`` 覆盖外层 status，
    于是"国债利差刷新成功"抹掉了"指标快照被门禁 rejected"的事实。
    这里按严重度取最坏值，``rejected`` 永远赢，再也不会被 ``success`` 掩盖。

    Args:
        *steps: 已执行的子步骤结果（dict；允许 ``None`` / 纯状态字符串）。
            ``status`` 缺失按 ``partial`` 处理。
        reason: 兜底 reason；只有在最坏步骤自身没有 reason 时才使用。
        **extra: 追加到返回值的字段（如 ``full_recompute``）。

    Returns:
        ``{"status": 最坏状态, "reason": 最坏步骤的 reason, "sub_steps": [...], **extra}``

    严重度：``rejected > failed/error > partial > success/ok/success_with_retries
    > skipped``；``skipped``（未执行）不参与最坏值计算，全部 skipped 时结果为
    ``skipped``。``success_with_retries`` 与 ``success`` 同级（"失败都排在下一轮"），
    见 :data:`_STATUS_SEVERITY` 的 2026-12-08 说明。
    """
    executed: list[dict[str, Any]] = []
    for step in steps:
        if step is None:
            continue
        normalized = dict(step) if isinstance(step, dict) else {"status": str(step)}
        if _step_status(normalized) == "skipped":
            continue
        normalized.setdefault("status", "partial")
        executed.append(normalized)

    if not executed:
        return {"status": "skipped", "reason": reason, "sub_steps": [], **extra}

    worst = executed[0]
    for step in executed[1:]:
        if _status_rank(_step_status(step)) > _status_rank(_step_status(worst)):
            worst = step

    worst_status = _step_status(worst)
    worst_reason = reason
    for step in executed:
        if _step_status(step) != worst_status:
            continue
        candidate = step.get("reason")
        if candidate:
            worst_reason = candidate
            break

    merged: dict[str, Any] = {
        "status": worst_status,
        "reason": worst_reason,
        "sub_steps": executed,
    }
    merged.update(extra)
    return merged
