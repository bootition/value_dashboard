"""Typed boundary between update orchestration and persistent step progress.

The reporter owns three related operations: registering a step in the report,
emitting the existing callback, and best-effort persistence to the running job.
Persistence is observational: storage failures are logged and never escape.
Callback failures deliberately still propagate, as they did in the flow helper.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, TypeAlias

StepResult: TypeAlias = dict[str, Any]
StepProgressState: TypeAlias = Literal["started", "finished"]
ProgressCallback: TypeAlias = Callable[[str, StepResult], None]

_SUMMARY_FIELDS = ("status", "reason", "success", "failed", "skipped", "targeted")


class ProgressStore(Protocol):
    """The two SQLite operations needed by running-job progress persistence."""

    def query(
        self, sql: str, params: Sequence[Any] | None = None,
    ) -> Sequence[Mapping[str, Any]]: ...

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> object: ...


class StepProgressReporter:
    """Record report steps and mirror compact progress to one running job.

    ``steps`` is the actual ``report["steps"]`` mapping, not a copy. This lets
    conditional retry-only paths continue to write skipped entries directly
    while persisted summaries always reflect the latest complete report state.
    """

    def __init__(
        self,
        *,
        steps: dict[str, StepResult],
        job_id: str,
        store: ProgressStore | None,
        registered_steps: Collection[str],
        progress_cb: ProgressCallback | None,
        logger: logging.Logger,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._steps = steps
        self._job_id = job_id
        self._store = store
        self._registered_steps = registered_steps
        self._progress_cb = progress_cb
        self._logger = logger
        self._clock = clock or (lambda: datetime.now(UTC))

    def record(self, name: str, step: StepResult) -> StepResult:
        """Register, notify, then persist; return the identical result object."""
        if name not in self._registered_steps:
            self._logger.warning(
                "步骤 %r 未登记在 app/core/update_steps.py::STEP_ORDER", name,
            )
        self._steps[name] = step
        if self._progress_cb is not None:
            self._progress_cb(name, step)
        self.persist(name, state="finished")
        return step

    def persist(self, name: str, *, state: StepProgressState = "finished") -> None:
        """Best-effort update of this job only; never change update behavior."""
        if self._store is None:
            return
        updated_at = self._clock().isoformat()
        summary = {
            key: {
                field: value.get(field)
                for field in _SUMMARY_FIELDS
                if isinstance(value, dict) and field in value
            }
            for key, value in self._steps.items()
        }
        try:
            rows = self._store.query(
                "SELECT id, details_json FROM job_logs "
                "WHERE job_type = 'incremental_update' AND status = 'running'"
            )
            for row in rows:
                try:
                    details = json.loads(row.get("details_json") or "{}")
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(details, dict) or details.get("job_id") != self._job_id:
                    continue
                details["current_step"] = name
                details["current_step_state"] = state
                details["progress_at"] = updated_at
                details["steps"] = summary
                self._store.execute(
                    "UPDATE job_logs SET details_json = ? WHERE id = ? AND status = 'running'",
                    [json.dumps(details, ensure_ascii=False, default=str), row["id"]],
                )
        except Exception as error:  # noqa: BLE001 - observation must not fail updates
            self._logger.warning("步骤进度回写 job_logs 失败（不影响更新）: %s", error)
