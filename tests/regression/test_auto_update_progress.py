"""自动更新进度契约：逐股 detail_cb → live/log 持久化 → 只读展示。"""

from __future__ import annotations

from typing import Any

from app.core.auto_update import AutoUpdateController
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.sqlite_store import SQLiteStore
from app.core.update import IncrementalUpdater


def test_run_incremental_update_accepts_detail_cb() -> None:
    import inspect

    signature = inspect.signature(IncrementalUpdater.run_incremental_update)
    assert "detail_cb" in signature.parameters
    assert signature.parameters["detail_cb"].default is None


class FakeUpdater:
    def __init__(self, *, duck: DuckDBStore, sqlite: SQLiteStore) -> None:
        self.duck = duck
        self.sqlite = sqlite

    def run_incremental_update(
        self,
        max_stocks: int = 0,
        *,
        progress_cb=None,
        detail_cb=None,
    ) -> dict[str, Any]:
        progress_cb("trading_dates", {"status": "success", "success": 1, "failed": 0})
        progress_cb("prices", {"status": "success", "success": 2, "failed": 0})
        for done in (1, 2):
            detail_cb("price", {
                "done": done, "total": 2, "current": "600519",
                "label": "股票价格",
            })
        return {"status": "success", "steps": {
            "trading_dates": {"status": "success"},
            "prices": {"status": "success"},
        }}


def test_auto_update_progress_logs_and_live_are_persisted_and_readable(
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "app.core.update.IncrementalUpdater",
        FakeUpdater,
    )
    controller = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store)

    report = controller.run_once()

    assert report["status"] == "success"
    persisted = controller.persisted_status()
    assert persisted["current_stage"] == "finished"
    assert persisted["progress"]["phase"] == "done"
    log = persisted["progress"].get("log", [])
    assert any("股票价格 进行中" in entry["msg"] for entry in log)
    assert any("股票价格 完成" in entry["msg"] for entry in log)
    # live 是运行中的瞬时快照，终态必须清除
    assert "live" not in persisted["progress"]
    assert len(log) <= 20


def test_auto_update_live_snapshot_is_visible_while_running(
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch,
) -> None:
    holder: dict[str, Any] = {}

    class PausingUpdater:
        def __init__(self, *, duck: DuckDBStore, sqlite: SQLiteStore) -> None:
            self.duck = duck
            self.sqlite = sqlite

        def run_incremental_update(self, max_stocks: int = 0, *, progress_cb=None, detail_cb=None):
            detail_cb("price", {
                "done": 3, "total": 10, "current": "000001", "label": "股票价格",
            })
            holder["live"] = holder["controller"].status()["progress"].get("live")
            return {"status": "success", "steps": {}}

    monkeypatch.setattr("app.core.update.IncrementalUpdater", PausingUpdater)
    controller = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store)
    holder["controller"] = controller
    controller.run_once()

    assert holder["live"]["done"] == 3
    assert holder["live"]["total"] == 10
    assert holder["live"]["current"] == "000001"
    assert holder["live"]["rate_per_minute"] == 0
    assert holder["live"]["eta_seconds"] is None


def test_step_labels_cover_update_steps() -> None:
    from app.core.auto_update import STEP_LABELS

    for step in ("check", "trading_dates", "prices", "indicators", "universe", "financials"):
        label = STEP_LABELS[step]
        # 具体期望（`STEP_LABELS` 的实现是 `step.label or step.name`）：缺 label
        # 会**静默退回英文 step 名**，只断言"非空"永远抓不到"忘了写标签"。
        assert isinstance(label, str), f"{step} 的标签必须是 str，实际 {type(label).__name__}"
        assert label != step, f"{step} 退回了英文 step 名 —— 缺中文标签"
        assert label.strip() == label and label, f"{step} 标签为空或带首尾空白: {label!r}"
        assert any("\u4e00" <= ch <= "\u9fff" for ch in label), (
            f"{step} 的标签必须含中文（面向用户）: {label!r}"
        )


class TerminalUpdater:
    report_status = "success_with_retries"

    def __init__(self, *, duck: DuckDBStore, sqlite: SQLiteStore) -> None:
        self.duck = duck
        self.sqlite = sqlite

    def run_incremental_update(self, max_stocks=0, *, progress_cb=None, detail_cb=None):
        progress_cb("prices", {
            "status": "success_with_retries", "success": 2, "failed": 1,
        })
        progress_cb("hk_prices", {"status": "up_to_date", "reason": "no_pending"})
        return {"status": self.report_status, "steps": {}}


def test_controller_logs_retry_success_and_benign_terminal_and_recovers(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch,
) -> None:
    monkeypatch.setattr("app.core.update.IncrementalUpdater", TerminalUpdater)
    controller = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store)

    report = controller.run_once()

    assert report["status"] == "success_with_retries"
    recovered = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store).persisted_status()
    assert recovered["current_stage"] == "finished"
    assert recovered["last_result"] == "success_with_retries"
    assert recovered["last_error"] is None
    assert recovered["last_success_at"] is not None
    messages = [entry["msg"] for entry in recovered["progress"]["log"]]
    assert any("本轮失败已进入重试队列" in message for message in messages)
    assert any("已最新" in message for message in messages)
    assert any("业务是否追平另核数据水位" in message for message in messages)


def test_controller_top_level_up_to_date_is_benign_not_failed(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch,
) -> None:
    class UpToDateUpdater(TerminalUpdater):
        report_status = "up_to_date"

    monkeypatch.setattr("app.core.update.IncrementalUpdater", UpToDateUpdater)
    controller = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store)
    controller.run_once()

    persisted = controller.persisted_status()
    assert persisted["current_stage"] == "idle"
    assert persisted["last_result"] == "up_to_date"
    assert persisted["last_error"] is None
    assert persisted["last_success_at"] is None
    messages = [entry["msg"] for entry in persisted["progress"]["log"]]
    assert any("各数据域均已最新" in message for message in messages)


def test_controller_step_logs_cover_rejected_error_and_deferred(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch,
) -> None:
    class AllTerminalUpdater(TerminalUpdater):
        report_status = "partial"

        def run_incremental_update(self, max_stocks=0, *, progress_cb=None, detail_cb=None):
            progress_cb("prices", {"status": "rejected", "reason": "gate"})
            progress_cb("financials", {"status": "error", "error": "source"})
            progress_cb("cashflow_supplement", {"status": "deferred", "reason": "cooldown"})
            return {"status": "partial", "steps": {}}

    monkeypatch.setattr("app.core.update.IncrementalUpdater", AllTerminalUpdater)
    controller = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store)
    controller.run_once()

    messages = [entry["msg"] for entry in controller.status()["progress"]["log"]]
    assert any("rejected：gate" in message for message in messages)
    assert any("error：source" in message for message in messages)
    assert any("顺延：cooldown" in message for message in messages)


def test_rejection_audit_survives_detail_ring_and_controller_restart(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch,
) -> None:
    class RejectedAfterDetails(TerminalUpdater):
        report_status = "rejected"

        def run_incremental_update(self, max_stocks=0, *, progress_cb=None, detail_cb=None):
            progress_cb("indicators", {"status": "rejected", "reason": "publish_gate_failed"})
            for index in range(25):
                detail_cb("price", {
                    "done": index + 1, "total": 25,
                    "current": f"{index:06d}", "label": "股票价格",
                })
            return {"status": "rejected", "steps": {
                "indicators": {
                    "status": "rejected", "reason": "publish_gate_failed",
                    "large_payload": "must-not-be-persisted" * 100,
                },
            }}

    monkeypatch.setattr("app.core.update.IncrementalUpdater", RejectedAfterDetails)
    AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store).run_once()

    recovered = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store).persisted_status()
    progress = recovered["progress"]
    assert len(progress["log"]) == 20
    terminal = progress["terminal_summary"]
    assert terminal["status"] == "rejected"
    assert terminal["reason"] == "publish_gate_failed"
    assert terminal["failed_step_count"] == 1
    assert terminal["failed_steps"] == [{
        "step": "indicators", "status": "rejected", "reason": "publish_gate_failed",
    }]
    assert "large_payload" not in progress["step_summaries"]["indicators"]
    assert progress["step_summaries"]["indicators"] == {
        "status": "rejected", "reason": "publish_gate_failed", "error": None,
    }
    assert "publish_gate_failed" not in [entry["msg"] for entry in progress["log"]]


def test_rejection_event_reason_survives_upstream_crash_details_and_api_reopen(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch,
) -> None:
    class RejectedThenCrash(TerminalUpdater):
        def run_incremental_update(self, max_stocks=0, *, progress_cb=None, detail_cb=None):
            progress_cb("indicators", {
                "status": "rejected", "reason": "publish_gate_failed",
                "large_payload": "must-not-be-persisted" * 100,
            })
            for index in range(25):
                detail_cb("price", {
                    "done": index + 1, "total": 25,
                    "current": f"{index:06d}", "label": "股票价格",
                })
            raise RuntimeError("upstream_crash")

    monkeypatch.setattr("app.core.update.IncrementalUpdater", RejectedThenCrash)
    report = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store).run_once()
    assert report == {"status": "failed", "error": "upstream_crash"}

    # A fresh controller and the actual API reader must recover the event-time
    # reason after exception finalization, not a fallback reconstructed from status.
    reopened = AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store).persisted_status()
    assert reopened["progress"]["step_summaries"]["indicators"]["reason"] == "publish_gate_failed"
    assert "large_payload" not in reopened["progress"]["step_summaries"]["indicators"]

    from types import SimpleNamespace

    from app.web.api.data_status import get_auto_update_status

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(sqlite=sqlite_store)))
    api_progress = get_auto_update_status(request)["progress"]
    terminal = api_progress["terminal_summary"]
    assert terminal["status"] == "failed"
    assert terminal["reason"] == "upstream_crash"
    assert terminal["failed_steps"] == [{
        "step": "indicators", "status": "rejected", "reason": "publish_gate_failed",
    }]
    assert api_progress["step_summaries"]["indicators"] == {
        "status": "rejected", "reason": "publish_gate_failed", "error": None,
    }
