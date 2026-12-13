"""自动更新控制器（PRD §7.3, §7.7, §16.1）

启动后自动执行增量更新，追赶上次运行之后缺失的数据。
- 生命周期状态：idle / running / paused / disabled / finished / failed
- 状态持久化到 SQLite（auto_update_state 表），供网页只读展示
- CLI 控制：enable / disable / run / pause / resume / status
- 与手动更新共用 IncrementalUpdater，同一时刻至多一个更新在运行
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.job_status import status_policy
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import DatabasePathSet, PathIsolationError
from app.core.storage.sqlite_store import SQLiteStore
from app.core.update_health import refresh_business_health
from app.core.update_steps import STEP_ORDER

logger = logging.getLogger(__name__)

STATE_TABLE = "auto_update_state"

# "enabled"/"disabled" 是持久化 state 列的实际取值（enable/disable 命令写入），
# 必须纳入合法状态集，否则 _load_persisted_state 会拒绝加载已持久化的状态。
VALID_STATES = {"idle", "running", "paused", "disabled", "enabled", "finished", "failed"}


def read_persisted_auto_update_status(sqlite: SQLiteStore) -> dict[str, Any]:
    """Read auto-update status from SQLite without opening DuckDB or writing schema.

    ``vd data auto-update status`` is a status query and must never run the full
    idempotent schema init: schema v17+ rebuilds the archive-hash set by scanning
    the multi-GB BLOB view and OOMs under the ordinary DuckDB memory budget.
    This helper mirrors ``AutoUpdateController.persisted_status`` but is
    strictly read-only.
    """
    rows = sqlite.query(
        f"SELECT state, paused, current_stage, progress_json, last_error, "
        f"last_success_at, updated_at FROM {STATE_TABLE} WHERE id = 1"
    )
    if not rows:
        return {
            "state": "enabled",
            "enabled": True,
            "paused": False,
            "current_stage": "idle",
            "progress": {},
            "last_error": None,
            "last_success_at": None,
            "last_result": None,
            "last_skip_reason": None,
            "updated_at": None,
        }
    row = rows[0]
    state = row.get("state")
    paused = bool(row.get("paused"))
    try:
        progress = json.loads(row.get("progress_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        progress = {}
    return {
        "state": "paused" if paused and state == "enabled" else state,
        "enabled": state != "disabled",
        "paused": paused,
        "current_stage": row.get("current_stage"),
        "progress": progress,
        "last_error": row.get("last_error"),
        "last_success_at": row.get("last_success_at"),
        "last_result": progress.get("status"),
        "last_skip_reason": progress.get("reason"),
        "updated_at": row.get("updated_at"),
    }


# 步骤名 → 中文展示（进度日志用）。
#
# 唯一来源是 `app/core/update_steps.py::STEP_ORDER`（26 步，每步自带 ``label``）：
# 这里**派生**，不再维护第二份清单。历史上本文件手写 18 个键、STEP_ORDER 26 步，
# 每加一步就有一步永远显示英文步骤名，两份清单还各自漂移（S8 收口）。
# ``check`` 不是 ``report_step`` 步骤（更新前置检查的独立进度事件），单独补充。
STEP_LABELS: dict[str, str] = {
    **{step.name: (step.label or step.name) for step in STEP_ORDER},
    "check": "更新检查",
}

_TERMINAL_REASON_LIMIT = 1000
_TERMINAL_FAILED_STEP_LIMIT = 20
_TERMINAL_STEP_SUMMARY_LIMIT = 64
_TERMINAL_NAME_LIMIT = 100


def _summary_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text[:_TERMINAL_REASON_LIMIT] + ("…" if len(text) > _TERMINAL_REASON_LIMIT else "")


def _bounded_step_summary(raw_name: Any, raw_step: Any) -> tuple[str, dict[str, Any]]:
    name = str(raw_name)[:_TERMINAL_NAME_LIMIT]
    step = raw_step if isinstance(raw_step, dict) else {"status": raw_step}
    raw_status = step.get("status")
    status = (
        str(raw_status).strip().lower()[:_TERMINAL_NAME_LIMIT]
        if raw_status is not None else "partial"
    )
    return name, {
        "status": status,
        "reason": _summary_text(step.get("reason")),
        "error": _summary_text(step.get("error")),
    }


def _failed_step_summaries(step_summaries: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "step": name,
            "status": summary["status"],
            "reason": summary["reason"] or summary["error"],
        }
        for name, summary in step_summaries.items()
        if status_policy(summary["status"]).rank >= status_policy("partial").rank
    ]


def _terminal_progress(
    report: dict[str, Any],
    *,
    job_id: str,
    started_at: str,
    previous: dict[str, Any],
) -> dict[str, Any]:
    """Bounded, restart-readable audit data independent of the 20-line detail ring."""
    raw_steps = report.get("steps") or {}
    if not isinstance(raw_steps, dict):
        raw_steps = {}
    step_summaries = dict(previous.get("step_summaries") or {})
    for raw_name, raw_step in raw_steps.items():
        name, summary = _bounded_step_summary(raw_name, raw_step)
        previous_summary = step_summaries.get(name, {})
        for key in ("reason", "error"):
            if summary[key] is None and previous_summary.get(key) is not None:
                summary[key] = previous_summary[key]
        step_summaries[name] = summary
    failed_steps = _failed_step_summaries(step_summaries)
    summaries_truncated = (
        len(step_summaries) > _TERMINAL_STEP_SUMMARY_LIMIT
        or bool((previous.get("terminal_summary") or {}).get("step_summaries_truncated"))
    )
    step_summaries = dict(list(step_summaries.items())[:_TERMINAL_STEP_SUMMARY_LIMIT])
    raw_status = report.get("status")
    status = (
        str(raw_status).strip().lower()[:_TERMINAL_NAME_LIMIT]
        if raw_status is not None else "partial"
    )
    terminal_reason = _summary_text(report.get("reason") or report.get("error"))
    if terminal_reason is None:
        terminal_reason = next(
            (step["reason"] for step in failed_steps if step["reason"]), None,
        )
    terminal_summary = {
        "status": status,
        "reason": terminal_reason,
        "finished_at": datetime.now(UTC).isoformat(),
        "failed_step_count": len(failed_steps),
        "failed_steps": failed_steps[:_TERMINAL_FAILED_STEP_LIMIT],
        "failed_steps_truncated": len(failed_steps) > _TERMINAL_FAILED_STEP_LIMIT,
        "step_summaries_truncated": summaries_truncated,
    }
    return {
        "phase": "done",
        "job_id": job_id,
        "started_at": started_at,
        "status": status,
        "reason": _summary_text(report.get("reason")),
        "steps": {name: step["status"] for name, step in step_summaries.items()},
        "step_summaries": step_summaries,
        "terminal_summary": terminal_summary,
        "log": list(previous.get("log", []))[-20:],
    }


class AutoUpdateController:
    """自动更新生命周期控制器（线程安全）。

    - 默认 enabled=True；disabled 时不自动触发，也不更新状态表
    - running 时其他触发请求被拒绝（单写者串行）
    - paused 时暂停推进；resume 后继续
    - P0-3修复: 构造时加载持久化状态（SQLite 为跨进程唯一真相源），
      新控制器（CLI/Web 各自实例）不会把用户已 disable/pause 的
      状态重置回 enabled；仅当从未持久化过时才使用构造参数默认值。
    """

    def __init__(
        self,
        duck: DuckDBStore | None = None,
        sqlite: SQLiteStore | None = None,
        *,
        paths: DatabasePathSet | None = None,
        enabled: bool = True,
    ) -> None:
        if paths is None and duck is None and sqlite is None:
            from app.core.storage.path_policy import resolve_and_validate_paths
            paths = resolve_and_validate_paths()
        if paths is None and (duck is None or sqlite is None):
            raise PathIsolationError("AutoUpdateController requires both stores or validated paths")
        if paths is not None:
            validated = paths.validate()
            duck = duck or DuckDBStore(paths=validated)
            sqlite = sqlite or SQLiteStore(paths=validated)
            if duck.db_path != validated.duckdb_path or sqlite.db_path != validated.sqlite_path:
                raise PathIsolationError("AutoUpdateController stores do not match injected paths")

        assert duck is not None and sqlite is not None
        self.duck = duck
        self.sqlite = sqlite
        self._lock = threading.Lock()
        self._state: str = "enabled" if enabled else "disabled"
        self._paused = False
        self._current_stage: str = "idle"
        self._progress: dict[str, Any] = {}
        self._last_error: str | None = None
        self._last_success_at: str | None = None
        self._ensure_state_table()
        self._load_persisted_state()

    # ─── 状态持久化 ──────────────────────────────────────────────

    def _ensure_state_table(self) -> None:
        with self.sqlite.transaction() as conn:
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    state TEXT NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0,
                    current_stage TEXT,
                    progress_json TEXT,
                    last_error TEXT,
                    last_success_at TEXT,
                    updated_at TEXT
                )"""
            )

    def _load_persisted_state(self) -> None:
        """Adopt the last persisted lifecycle state so a fresh controller in
        another process (CLI or web) never resurrects an explicitly disabled
        or paused update.

        A stale `running` marker from a crashed process is reset to idle so
        run_once can start a new cycle; terminal stages are kept for display.
        """
        rows = self.sqlite.query(f"SELECT * FROM {STATE_TABLE} WHERE id = 1")
        if not rows:
            return
        row = rows[0]
        state = row.get("state")
        if state not in VALID_STATES:
            return
        self._state = state
        self._paused = bool(row.get("paused"))
        stage = row.get("current_stage") or "idle"
        self._current_stage = "idle" if stage == "running" else stage
        try:
            self._progress = json.loads(row.get("progress_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            self._progress = {}
        self._last_error = row.get("last_error")
        self._last_success_at = row.get("last_success_at")

    def _persist(self) -> None:
        with self.sqlite.transaction() as conn:
            conn.execute(
                f"""INSERT INTO {STATE_TABLE}
                    (id, state, paused, current_stage, progress_json, last_error, last_success_at, updated_at)
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      state=excluded.state, paused=excluded.paused,
                      current_stage=excluded.current_stage,
                      progress_json=excluded.progress_json,
                      last_error=excluded.last_error,
                      last_success_at=excluded.last_success_at,
                      updated_at=excluded.updated_at""",
                [
                    self._state, int(self._paused), self._current_stage,
                    json.dumps(self._progress, ensure_ascii=False, default=str),
                    self._last_error, self._last_success_at,
                    datetime.now(UTC).isoformat(),
                ],
            )

    # ─── 状态查询 ────────────────────────────────────────────────

    def _status_unlocked(self) -> dict[str, Any]:
        """构造状态字典（调用方必须已持有 self._lock）。"""
        return {
            "state": "paused" if self._paused and self._state == "enabled" else self._state,
            "enabled": self._state == "enabled",
            "paused": self._paused,
            "current_stage": self._current_stage,
            "progress": dict(self._progress),
            "last_error": self._last_error,
            "last_success_at": self._last_success_at,
            "last_result": self._progress.get("status"),
            "last_skip_reason": self._progress.get("reason"),
        }

    def status(self) -> dict[str, Any]:
        """返回当前自动更新状态（网页只读展示用）。"""
        with self._lock:
            return self._status_unlocked()

    def persisted_status(self) -> dict[str, Any]:
        """从 SQLite 读取最近一次持久化状态（供跨进程/启动恢复）。"""
        rows = self.sqlite.query(f"SELECT * FROM {STATE_TABLE} WHERE id = 1")
        if not rows:
            return self.status()
        row = rows[0]
        state = row.get("state")
        paused = bool(row.get("paused"))
        progress = json.loads(row.get("progress_json") or "{}")
        return {
            "state": "paused" if paused and state == "enabled" else state,
            "enabled": state != "disabled",
            "paused": paused,
            "current_stage": row.get("current_stage"),
            "progress": progress,
            "last_error": row.get("last_error"),
            "last_success_at": row.get("last_success_at"),
            "last_result": progress.get("status"),
            "last_skip_reason": progress.get("reason"),
            "updated_at": row.get("updated_at"),
        }

    def recover_interrupted_run(self, *, reason: str = "update_interrupted") -> dict[str, Any]:
        """Clear a persisted ``running`` marker left by an abruptly killed child.

        正常失败会在 ``run_once`` 的异常分支写成 failed；但原生崩溃
        （2026-10-29 0xc0000409）、断电或控制台被关闭时没有机会执行
        finally，SQLite 中的 ``current_stage`` 会永久停在 running。
        旧逻辑只有“重新构造控制器”时才在内存中把 running 改成 idle，
        ``job_logs`` 仍是 running，重复打开 start.bat 的 trigger 端点也
        一直返回 already_running。本方法把持久化状态改成可重试的 idle
        并保留失败原因，使调度器/下一次 trigger 能真正启动新子进程。
        """
        with self._lock:
            rows = self.sqlite.query(
                f"SELECT state, paused, current_stage, progress_json "
                f"FROM {STATE_TABLE} WHERE id = 1"
            )
            if not rows or rows[0].get("current_stage") != "running":
                return self._status_unlocked()
            row = rows[0]
            try:
                progress = json.loads(row.get("progress_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                progress = {}
            progress["phase"] = "done"
            progress["status"] = "failed"
            progress["reason"] = reason
            self._progress = progress
            self._current_stage = "idle"
            self._last_error = reason
            state = row.get("state")
            if state in VALID_STATES:
                self._state = state
            self._paused = bool(row.get("paused"))
            self._persist()
            return self._status_unlocked()

    # ─── 控制命令 ────────────────────────────────────────────────

    def enable(self) -> dict[str, Any]:
        """开启自动更新（默认行为）。"""
        with self._lock:
            self._state = "enabled"
            self._paused = False
            self._persist()
            return self._status_unlocked()

    def disable(self) -> dict[str, Any]:
        """关闭自动更新（完全手动模式）。"""
        with self._lock:
            self._state = "disabled"
            self._paused = False
            self._current_stage = "idle"
            self._persist()
            return self._status_unlocked()

    def pause(self) -> dict[str, Any]:
        """暂停自动更新推进。"""
        with self._lock:
            if self._state != "enabled":
                return {"error": "auto update is disabled"}
            self._paused = True
            self._persist()
            return self._status_unlocked()

    def resume(self) -> dict[str, Any]:
        """继续自动更新推进。"""
        with self._lock:
            self._paused = False
            self._persist()
            return self._status_unlocked()

    # ─── 执行 ────────────────────────────────────────────────────

    def _publish_business_health(self) -> None:
        """Persist catch-up evidence separately from this round's process result."""
        try:
            health = refresh_business_health(self.duck, self.sqlite)
            if health.get("status") == "unknown":
                logger.warning("业务数据健康未知：%s", health.get("errors"))
        except Exception:  # noqa: BLE001 - health observation must not rewrite job outcome
            logger.exception("业务数据健康观察失败；不将其解释为已追平")

    def run_once(self, *, max_stocks: int = 0) -> dict[str, Any]:
        """立即执行一次增量更新（手动触发或启动后自动触发）。

        返回更新报告；同时更新持久化状态。
        P1修复: 每个步骤完成后即持久化当前阶段/进度（含 job_id 与
        started_at），页面在抓取过程中可见阶段与进度，而非只有
        starting/done 两个终态。
        """
        with self._lock:
            if self._state != "enabled":
                return {"status": "skipped", "reason": "auto_update_disabled"}
            if self._paused:
                return {"status": "skipped", "reason": "auto_update_paused"}
            if self._current_stage == "running":
                return {"status": "skipped", "reason": "already_running"}
            job_id = str(uuid.uuid4())
            started_at = datetime.now(UTC).isoformat()
            self._current_stage = "running"
            self._progress = {
                "phase": "starting",
                "job_id": job_id,
                "started_at": started_at,
                "steps": {},
            }
            self._last_error = None
            self._persist()

        from app.core.update import IncrementalUpdater

        last_persist = [0.0]
        live_started: dict[str, tuple[float, int]] = {}

        def _append_log(message: str) -> None:
            log = self._progress.get("log", [])
            log.append({
                "t": datetime.now().strftime("%H:%M:%S"),
                "msg": message,
            })
            self._progress["log"] = log[-20:]

        def progress(step_name: str, step: dict[str, Any]) -> None:
            with self._lock:
                previous = self._progress.get("steps", {})
                name, event_summary = _bounded_step_summary(step_name, step)
                status = event_summary["status"]
                policy = status_policy(status)
                step_summaries = dict(self._progress.get("step_summaries") or {})
                step_summaries[name] = event_summary
                event_failed_steps = _failed_step_summaries(step_summaries)
                terminal_summary = self._progress.get("terminal_summary")
                if policy.rank >= status_policy("partial").rank:
                    terminal_summary = {
                        "status": status,
                        "reason": event_summary["reason"] or event_summary["error"],
                        "finished_at": None,
                        "failed_step_count": len(event_failed_steps),
                        "failed_steps": event_failed_steps[:_TERMINAL_FAILED_STEP_LIMIT],
                        "failed_steps_truncated": (
                            len(event_failed_steps) > _TERMINAL_FAILED_STEP_LIMIT
                        ),
                        "step_summaries_truncated": (
                            len(step_summaries) > _TERMINAL_STEP_SUMMARY_LIMIT
                            or bool((terminal_summary or {}).get("step_summaries_truncated"))
                        ),
                    }
                step_summaries = dict(
                    list(step_summaries.items())[:_TERMINAL_STEP_SUMMARY_LIMIT]
                )
                self._progress = {
                    "phase": f"step:{step_name}",
                    "job_id": job_id,
                    "started_at": started_at,
                    "steps": {**previous, step_name: step.get("status")},
                    "step_summaries": step_summaries,
                    "terminal_summary": terminal_summary,
                    "log": self._progress.get("log", []),
                }
                label = STEP_LABELS.get(step_name, step_name)
                if policy.success_equivalent:
                    ok = step.get("success")
                    message = f"{label} 完成（成功 {step.get('success', 0)}，失败 {step.get('failed', 0)}）" if ok is not None else f"{label} 完成"
                    if status == "success_with_retries":
                        message += "；本轮失败已进入重试队列"
                    _append_log(message)
                elif status == "skipped":
                    _append_log(f"{label} 跳过：{step.get('reason', '无变化')}")
                elif status == "up_to_date":
                    _append_log(f"{label} 已最新：{step.get('reason') or '无待补数据'}")
                elif status == "deferred":
                    _append_log(f"{label} 顺延：{step.get('reason') or '等待下一轮预算/冷却'}")
                elif policy.rank >= status_policy("partial").rank:
                    _append_log(f"{label} {status}：{step.get('reason') or step.get('error') or ''}")
                else:
                    _append_log(f"{label} {status}")
                self._persist()
                last_persist[0] = time.monotonic()

        def detail_cb(step_name: str, info: dict[str, Any]) -> None:
            """细粒度进度：更新 live 快照并以时间节流持久化。"""
            with self._lock:
                done = int(info.get("done", 0))
                total = int(info.get("total", 0))
                first_sample = step_name not in live_started
                if first_sample:
                    live_started[step_name] = (time.monotonic(), 0)
                elif done <= live_started[step_name][1]:
                    live_started[step_name] = (time.monotonic(), done)
                step_started, initial_done = live_started[step_name]
                elapsed_seconds = max(time.monotonic() - step_started, 0.001)
                processed = max(done - initial_done, done if initial_done == 0 else 0)
                rate_per_minute = (
                    processed * 60 / elapsed_seconds
                    if not first_sample and processed >= 2
                    else 0.0
                )
                remaining = max(total - done, 0)
                eta_seconds = (
                    remaining * 60 / rate_per_minute if rate_per_minute > 0 else None
                )
                self._progress["live"] = {
                    "step": step_name,
                    "label": info.get("label", step_name),
                    "done": done,
                    "total": total,
                    "current": info.get("current"),
                    "rate_per_minute": round(rate_per_minute, 1),
                    "eta_seconds": round(eta_seconds) if eta_seconds is not None else None,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
                self._progress["phase"] = f"step:{step_name}"
                _append_log(
                    f"{info.get('label', step_name)} 进行中 {info.get('done', 0)}/{info.get('total', 0)}"
                    + (f" {info.get('current')}" if info.get("current") else "")
                )
                if time.monotonic() - last_persist[0] >= 0.7:
                    self._persist()
                    last_persist[0] = time.monotonic()

        try:
            updater = IncrementalUpdater(duck=self.duck, sqlite=self.sqlite)
            report = updater.run_incremental_update(
                max_stocks=max_stocks, progress_cb=progress, detail_cb=detail_cb
            )

            with self._lock:
                self._progress.pop("live", None)
                report_status = report.get("status")
                policy = status_policy(report_status)
                if policy.success_equivalent:
                    self._current_stage = "finished"
                    # A completed round is not evidence that raw/qfq/retry are caught up.
                    self._last_success_at = datetime.now(UTC).isoformat()
                    self._last_error = None
                    if str(report_status).strip().lower() == "success_with_retries":
                        _append_log("自动更新完成（本轮失败已登记重试，业务是否追平另核数据水位）")
                    else:
                        _append_log("自动更新完成")
                elif policy.benign_terminal:
                    # C9修复(报告41): 跨进程锁被拒/开关关闭等 skipped 状态不得误记
                    # failed——保持可查询的 idle，不产生错误。
                    self._current_stage = "idle"
                    self._last_error = None
                    normalized_status = str(report_status).strip().lower()
                    if normalized_status == "up_to_date":
                        _append_log("自动更新无需执行：各数据域均已最新")
                    elif normalized_status == "deferred":
                        _append_log(f"自动更新顺延：{report.get('reason') or '等待下一轮'}")
                    else:
                        _append_log(f"跳过更新：{report.get('reason')}")
                elif policy.rank == status_policy("partial").rank:
                    # 部分步骤降级（如 universe 源不可用但价格/指标正常）不是失败：
                    # readiness 门禁仍 PASS，失败股票已进 retry_list 由后续轮次重试。
                    # 不得设置 last_error，否则状态页误报"状态读取失败"。
                    self._current_stage = "finished"
                    self._last_error = None
                    _append_log("自动更新完成（部分步骤降级或状态未知，详见各步骤状态）")
                else:
                    self._current_stage = "failed"
                    self._last_error = f"update status: {report.get('status')}"
                    if report.get("error"):
                        _append_log(f"更新失败：{report['error']}")
                self._progress = _terminal_progress(
                    report,
                    job_id=job_id,
                    started_at=started_at,
                    previous=self._progress,
                )
                self._persist()
            self._publish_business_health()
            return report
        except Exception as error:
            logger.exception("自动更新失败")
            with self._lock:
                self._current_stage = "failed"
                self._last_error = str(error)
                failure = {
                    "status": "failed",
                    "error": str(error),
                    "steps": self._progress.get("step_summaries", self._progress.get("steps", {})),
                }
                self._progress = _terminal_progress(
                    failure,
                    job_id=job_id,
                    started_at=started_at,
                    previous=self._progress,
                )
                self._persist()
            self._publish_business_health()
            return {"status": "failed", "error": str(error)}
