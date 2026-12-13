"""reports/211 §3.3: a competing writer must never become a successful Web init."""

from __future__ import annotations

import multiprocessing
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.core.data_quality as data_quality_module
from app.core.config import Config
from app.core.storage.update_lock import _lock_path, exclusive_update, update_lock_active
from app.web.main import _run_startup_maintenance, create_app


def _external_lock_owner(db_path: str, ready, release) -> None:
    """Own only the lock file; no real database is opened in either process."""
    try:
        with exclusive_update(Path(db_path)):
            ready.put("acquired")
            if not release.wait(timeout=20):
                raise TimeoutError("test did not release the external lock owner")
    except BaseException as error:  # report failures across the process boundary
        ready.put(f"{type(error).__name__}: {error}",)
        raise


class _EmptyDuck:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def read_query(self, sql: str) -> list[dict]:
        assert "COUNT(*)" in sql
        return [{"count": 0}]


def _test_green_readiness() -> dict:
    return {"ready": True, "stock_count": 1, "missing": {}, "missing_counts": {}}


def _keep_later_refreshes_green(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Model another writer succeeding later, so a missing conflict would falsely go green."""
    monkeypatch.setattr(
        "app.core.data_quality.minimum_data_readiness", lambda *_: _test_green_readiness(),
    )
    persisted_inputs: list[dict] = []
    real_store = data_quality_module.store_cached_data_readiness

    def store(sqlite, current: dict) -> dict:
        persisted_inputs.append(deepcopy(current))
        return real_store(sqlite, current)

    monkeypatch.setattr("app.core.data_quality.store_cached_data_readiness", store)
    monkeypatch.setattr(
        "app.web.main._prewarm_screening_readiness",
        lambda *_args, **_kwargs: {"readiness": _test_green_readiness()},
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
    return persisted_inputs


def test_external_update_lock_blocks_init_and_stays_unready_after_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    database_paths, duckdb_store, sqlite_store,
) -> None:
    """Conflict runs no init I/O, steals no lock, and both readiness publications stay false."""
    db_path = tmp_path / "empty.duckdb"
    db_path.write_bytes(b"")
    duck = _EmptyDuck(db_path)
    persisted_inputs = _keep_later_refreshes_green(monkeypatch)

    def forbidden_init(_self):
        raise AssertionError("run_full_init must not run when another writer owns the lock")

    monkeypatch.setattr("app.core.init.DataInitializer.run_full_init", forbidden_init)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Queue()
    release = ctx.Event()
    owner = ctx.Process(
        target=_external_lock_owner, args=(str(db_path), ready, release),
        name="vd-test-external-update-lock", daemon=True,
    )
    published: list[dict] = []
    owner.start()
    try:
        assert ready.get(timeout=20) == "acquired", "external owner failed to acquire the test lock"
        assert update_lock_active(db_path) is True
        lock_contents = _lock_path(db_path).read_bytes()
        current = _run_startup_maintenance(
            duck, sqlite_store, {}, readiness_cb=lambda item: published.append(deepcopy(item)),
        )
        assert _lock_path(db_path).read_bytes() == lock_contents, "conflict must not steal the live lock"
        assert "initialization" not in current, "a refused lock is not an initialization report"
        assert current["ready"] is False
        assert "another incremental update is running" in current["missing"]["initialization"][0]
        assert len(published) == 2, "both the startup and post-update publication must be observed"
        assert [item["ready"] for item in published] == [False, False]
        assert all(item["missing_counts"]["initialization"] == 1 for item in published)
        assert [item["ready"] for item in persisted_inputs] == [False, False]
    finally:
        release.set()
        owner.join(timeout=20)
        if owner.is_alive():
            owner.terminate()
            owner.join(timeout=5)
        ready.close()
        ready.join_thread()

    assert owner.exitcode == 0
    app = create_app(
        paths=database_paths,
        config=Config({}, paths=database_paths),
        duck=duckdb_store,
        sqlite=sqlite_store,
        startup_readiness=current,
    )
    response = TestClient(app).get("/api/ready")
    assert response.status_code == 503
    assert response.json()["ready"] is False
    assert response.json()["missing_counts"]["initialization"] == 1
