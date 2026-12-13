"""Truthful aggregation for multi-step job outcomes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    "STATUS_POLICY",
    "StatusPolicy",
    "aggregate_job_status",
    "is_benign_terminal",
    "is_success_equivalent",
    "merge_step_status",
    "status_policy",
]


@dataclass(frozen=True)
class StatusPolicy:
    """All aggregation semantics for one registered step status.

    ``wholly_failed`` is deliberately narrower than "failed": only failed/error
    make an otherwise empty round wholly failed. ``rejected`` and a mixture with
    successful steps retain the historical ``partial`` result.
    """

    rank: int
    success_equivalent: bool = False
    benign_terminal: bool = False
    wholly_failed: bool = False


# The single registration point. Rank, success equivalence and benign termination
# must not drift into three independently maintained lists (reports/211 §2.2).
STATUS_POLICY: dict[str, StatusPolicy] = {
    "rejected": StatusPolicy(rank=5),
    "failed": StatusPolicy(rank=4, wholly_failed=True),
    "error": StatusPolicy(rank=4, wholly_failed=True),
    "partial": StatusPolicy(rank=3),
    "success": StatusPolicy(rank=2, success_equivalent=True),
    "ok": StatusPolicy(rank=2, success_equivalent=True),
    "success_with_retries": StatusPolicy(rank=2, success_equivalent=True),
    "up_to_date": StatusPolicy(rank=1, benign_terminal=True),
    "skipped": StatusPolicy(rank=1, benign_terminal=True),
    "deferred": StatusPolicy(rank=1, benign_terminal=True),
}

# Read-only compatibility views for existing consumers. They are derived, not
# additional status registries.
_STATUS_SEVERITY = {name: policy.rank for name, policy in STATUS_POLICY.items()}
_SUCCESS_EQUIVALENT = frozenset(
    name for name, policy in STATUS_POLICY.items() if policy.success_equivalent
)
_BENIGN_TERMINAL_STATUSES = frozenset(
    name for name, policy in STATUS_POLICY.items() if policy.benign_terminal
)


def _step_status(step: dict[str, Any] | None) -> str:
    """Normalize one step's status without inventing a success."""
    raw = step.get("status") if isinstance(step, dict) else step
    text = str(raw).strip().lower() if raw is not None else ""
    return text or "partial"


def status_policy(status: Any) -> StatusPolicy:
    """Return registered semantics; unknown/missing values conservatively use partial."""
    text = str(status).strip().lower() if status is not None else ""
    return STATUS_POLICY.get(text, STATUS_POLICY["partial"])


def is_success_equivalent(status: Any) -> bool:
    return status_policy(status).success_equivalent


def is_benign_terminal(status: Any) -> bool:
    return status_policy(status).benign_terminal


def _status_rank(status: str) -> int:
    return status_policy(status).rank


def aggregate_job_status(steps: dict[str, Any]) -> str:
    """Derive a parent status without hiding failed or incomplete steps."""
    normalized = [_step_status(step) for step in steps.values()]
    executed = [status for status in normalized if not is_benign_terminal(status)]
    if not executed or all(is_success_equivalent(status) for status in executed):
        return "success"
    if all(status_policy(status).wholly_failed for status in executed):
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
        skipped = {"status": "skipped", "reason": reason, "sub_steps": [], **extra}
        skipped.update({"status": "skipped", "reason": reason, "sub_steps": []})
        return skipped

    worst = executed[0]
    for step in executed[1:]:
        if _status_rank(_step_status(step)) > _status_rank(_step_status(worst)):
            worst = step

    raw_worst_status = _step_status(worst)
    worst_status = (
        raw_worst_status if raw_worst_status in STATUS_POLICY else "partial"
    )
    worst_reason = reason
    for step in executed:
        step_status = _step_status(step)
        canonical_status = step_status if step_status in STATUS_POLICY else "partial"
        if canonical_status != worst_status:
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
    # Derived status/reason/evidence cannot be overwritten by an arbitrary extra
    # payload; unrelated compatibility fields still pass through unchanged.
    merged.update({
        "status": worst_status,
        "reason": worst_reason,
        "sub_steps": executed,
    })
    return merged
