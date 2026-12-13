"""reports/211 §3.3: Web/CLI initialization shares one whole-operation lock."""

from __future__ import annotations

import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.cli.main import _with_update_lock
from app.core.init import DataInitializer
from app.core.storage import update_lock as update_lock_module
from app.core.storage.update_lock import _lock_path
from app.web.main import _run_startup_maintenance


class _EmptyDuck:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def read_query(self, sql: str) -> list[dict]:
        assert "COUNT(*)" in sql
        return [{"count": 0}]


def _green_readiness() -> dict:
    return {"ready": True, "stock_count": 1, "missing": {}, "missing_counts": {}}


def _isolate_maintenance(monkeypatch: pytest.MonkeyPatch, published: list[dict]) -> None:
    """Avoid network, scheduling, and real DB work outside the initialization boundary."""
    monkeypatch.setattr("app.core.data_quality.minimum_data_readiness", lambda *_: _green_readiness())
    monkeypatch.setattr(
        "app.core.data_quality.store_cached_data_readiness",
        lambda _sqlite, current: deepcopy(current),
    )
    monkeypatch.setattr(
        "app.web.main._prewarm_screening_readiness",
        lambda *_args, **_kwargs: {"readiness": _green_readiness()},
    )
    monkeypatch.setattr("app.web.main._with_quality_warning_codes", lambda current, *_: current)
    monkeypatch.setattr("app.web.main._start_auto_update_scheduler", lambda *_: None)
    monkeypatch.setattr("app.web.api.etf_strategy.warm_etf_read_cache", lambda *_: None)
    monkeypatch.setattr("app.web.api.index_dashboard.warm_index_read_cache", lambda *_: None)

    class DisabledController:
        def __init__(self, **_kwargs) -> None:
            pass

        def status(self) -> dict:
            return {"enabled": False, "paused": False}

    monkeypatch.setattr("app.core.auto_update.AutoUpdateController", DisabledController)

    def publish(current: dict) -> None:
        published.append(deepcopy(current))

    return publish


def _instrument_minimal_init(
    monkeypatch: pytest.MonkeyPatch, path: Path, events: list[tuple[str, bool, bool]],
) -> None:
    """Run the real multi-step orchestration but replace each external I/O step."""
    def record(self, name: str) -> None:
        lock_path = _lock_path(path)
        events.append((name, lock_path.exists(), lock_path.read_text().startswith(f"pid={os.getpid()}\n")))

    for name, result in (
        ("_fetch_stock_universe", {"status": "success", "count": 1}),
        ("_fetch_listing_info", {"status": "success", "count": 1}),
        ("_fetch_trading_dates", {"status": "success", "count": 1}),
    ):
        def step(self, _name=name, _result=result):
            record(self, _name)
            return _result

        monkeypatch.setattr(DataInitializer, name, step)

    monkeypatch.setattr(DataInitializer, "_log_job_start", lambda self, _kind: (record(self, "job_start"), 1)[1])

    def finish(self, _job_id: int, _status: str, _details: dict) -> None:
        record(self, "job_finish")

    monkeypatch.setattr(DataInitializer, "_log_job_finish", finish)
    original_run = DataInitializer.run_full_init

    def minimal_run(self, **_kwargs):
        return original_run(self, skip_prices=True, skip_financials=True, skip_csrc=True)

    monkeypatch.setattr(DataInitializer, "run_full_init", minimal_run)


@pytest.mark.parametrize("cli_owns_lock", [False, True], ids=["web-owner", "cli-owner-web-reentry"])
def test_initialization_steps_share_one_lock_and_cli_reentry_does_not_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli_owns_lock: bool,
) -> None:
    """Acquisition precedes job_start; job_finish is covered; only the outer owner releases."""
    db_path = tmp_path / "empty.duckdb"
    db_path.write_bytes(b"")
    duck = _EmptyDuck(db_path)
    sqlite = SimpleNamespace(db_path=tmp_path / "ops.sqlite")
    published: list[dict] = []
    publish = _isolate_maintenance(monkeypatch, published)
    events: list[tuple[str, bool, bool]] = []
    _instrument_minimal_init(monkeypatch, db_path, events)
    real_open = update_lock_module.os.open
    acquisitions: list[str] = []

    def counted_open(path, *args, **kwargs):
        acquisitions.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(update_lock_module.os, "open", counted_open)
    def maintain() -> dict:
        current = _run_startup_maintenance(duck, sqlite, {}, readiness_cb=publish)
        assert _lock_path(db_path).exists() is cli_owns_lock
        return current

    # Exercise the actual CLI wrapper rather than a look-alike context manager.
    current = _with_update_lock(duck, maintain) if cli_owns_lock else maintain()
    assert not _lock_path(db_path).exists()

    assert [name for name, _, _ in events] == [
        "job_start", "_fetch_stock_universe", "_fetch_listing_info",
        "_fetch_trading_dates", "job_finish",
    ]
    assert all(exists and owned for _, exists, owned in events), events
    assert acquisitions == [str(_lock_path(db_path))], acquisitions
    assert len(published) == 2
    assert all(item["ready"] is True for item in published)
    assert current["initialization"]["status"] == "success"
