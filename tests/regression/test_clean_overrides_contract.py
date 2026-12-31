"""`_clean_overrides.py` 的导入安全与写前确认/备份契约（reports/211/224）。

移植自 a3a13ba 分支 `f6f3571` 时只保留本脚本的 7 条行为测试，不引入该分支
的 SQL 守卫框架。旧版在模块顶层就 import 正式库并 DELETE；这些测试在旧版上
会失败（AST 顶层调用、缺少 `clean_pending_overrides` 等）。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_cleanup_module():
    path = Path(__file__).parents[2] / "scripts" / "_clean_overrides.py"
    spec = importlib.util.spec_from_file_location("_safe_clean_overrides_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _TemporarySQLiteStore:
    """Only an in-memory database: no production path resolution or connections."""

    def __init__(self, tmp_path: Path, events: list[str]) -> None:
        self.db_path = tmp_path / "valuedashboard.sqlite"
        self.paths = SimpleNamespace(duckdb_path=tmp_path / "valuedashboard.duckdb")
        self.events = events
        raw_connection = sqlite3.connect(":memory:", isolation_level=None)
        raw_connection.row_factory = sqlite3.Row
        self.connection = _RecordingConnection(raw_connection, events)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            "CREATE TABLE manual_overrides (id INTEGER PRIMARY KEY, status TEXT, rolled_back_at TEXT)"
        )
        self.connection.executemany(
            "INSERT INTO manual_overrides VALUES (?, ?, ?)",
            [(1, "active", None), (2, "published", None), (3, "rolled_back", "2026-01-01")],
        )

    def query(self, sql: str) -> list[dict]:
        return self.connection.execute(sql).fetchall()

    @contextmanager
    def transaction(self):
        self.events.append("transaction-enter")
        try:
            yield self.connection
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise


def test_clean_overrides_import_has_no_database_calls() -> None:
    path = Path(__file__).parents[2] / "scripts" / "_clean_overrides.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    module_calls = [
        ast.unparse(node.value)
        for node in tree.body
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
    ]
    assert module_calls == []
    entry_guard = tree.body[-1]
    assert isinstance(entry_guard, ast.If)
    assert isinstance(entry_guard.test, ast.Compare)
    assert isinstance(entry_guard.test.left, ast.Name)
    assert entry_guard.test.left.id == "__name__"
    assert isinstance(entry_guard.test.comparators[0], ast.Constant)
    assert entry_guard.test.comparators[0].value == "__main__"
    _load_cleanup_module()


def test_clean_overrides_defaults_to_dry_run_without_lock_or_backup(tmp_path: Path) -> None:
    maintenance = _load_cleanup_module()
    events: list[str] = []
    store = _TemporarySQLiteStore(tmp_path, events)

    def forbidden_lock(_: Path):
        raise AssertionError("dry-run must not reserve a writer lock")

    result = maintenance.clean_pending_overrides(store, lock_factory=forbidden_lock)

    assert result["mode"] == "dry-run"
    assert result["before"] == result["after"] == 1
    assert result["deleted"] == 0
    assert result["backup"] is None
    assert events == ["query"]
    assert not (tmp_path / "maintenance_backups").exists()
    assert store.connection.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0] == 3


def test_clean_overrides_execute_requires_explicit_confirmation(tmp_path: Path) -> None:
    maintenance = _load_cleanup_module()
    events: list[str] = []
    store = _TemporarySQLiteStore(tmp_path, events)

    with pytest.raises(ValueError, match="explicit --execute"):
        maintenance.clean_pending_overrides(store, execute=True)
    assert events == []


def test_clean_overrides_locks_backs_up_then_deletes_only_selected_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = _load_cleanup_module()
    events: list[str] = []
    store = _TemporarySQLiteStore(tmp_path, events)

    @contextmanager
    def test_lock(path: Path):
        assert path == store.paths.duckdb_path
        events.append("lock-enter")
        yield
        events.append("lock-exit")

    original_backup = maintenance._write_backup

    def observed_backup(rows, **kwargs):
        events.append("backup")
        return original_backup(rows, **kwargs)

    monkeypatch.setattr(maintenance, "_write_backup", observed_backup)
    result = maintenance.clean_pending_overrides(
        store,
        execute=True,
        confirmation=maintenance.CONFIRM_DELETE_PENDING_OVERRIDES,
        lock_factory=test_lock,
    )

    assert events == [
        "lock-enter", "transaction-enter", "query", "backup", "delete", "query", "lock-exit",
    ]
    assert result["before"] == result["deleted"] == 1
    assert result["after"] == 0
    backup = json.loads(Path(result["backup"]).read_text(encoding="utf-8"))
    assert [row["id"] for row in backup["rows"]] == [1]
    retained = store.connection.execute(
        "SELECT id FROM manual_overrides ORDER BY id"
    ).fetchall()
    assert [row[0] for row in retained] == [2, 3]


def test_clean_overrides_backup_readback_failure_blocks_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = _load_cleanup_module()
    events: list[str] = []
    store = _TemporarySQLiteStore(tmp_path, events)
    original_loads = json.loads
    parsed_results = iter([{"rows": []}, original_loads('[{"id": 1}]')])
    monkeypatch.setattr(maintenance.json, "loads", lambda _: next(parsed_results))

    @contextmanager
    def test_lock(_: Path):
        yield

    with pytest.raises(RuntimeError, match="backup verification failed"):
        maintenance.clean_pending_overrides(
            store,
            execute=True,
            confirmation=maintenance.CONFIRM_DELETE_PENDING_OVERRIDES,
            lock_factory=test_lock,
        )
    assert "delete" not in events
    assert store.connection.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0] == 3


class _RecordingConnection:
    def __init__(self, raw, events: list[str]) -> None:
        self.raw = raw
        self.events = events
        self.row_factory = None

    def execute(self, sql: str, params=()):
        if sql.startswith("SELECT *"):
            self.events.append("query")
        if sql.startswith("DELETE"):
            self.events.append("delete")
        result = self.raw.execute(sql, params)
        if sql.startswith("SELECT *"):
            rows = result.fetchall()
            return _Rows([dict(row) for row in rows])
        return result

    def commit(self):
        self.raw.commit()

    def executemany(self, sql: str, parameters):
        return self.raw.executemany(sql, parameters)

    def rollback(self):
        self.raw.rollback()


class _Rows:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def fetchall(self):
        return self.rows


def test_clean_overrides_real_sqlite_freezes_backup_cohort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.storage.sqlite_store import SQLiteStore

    paths = SimpleNamespace(
        duckdb_path=tmp_path / "valuedashboard.duckdb",
        sqlite_path=tmp_path / "valuedashboard.sqlite",
    )
    paths.validate = lambda: paths
    store = SQLiteStore(paths=paths)
    with sqlite3.connect(store.db_path) as connection:
        connection.execute(
            "CREATE TABLE manual_overrides (id INTEGER PRIMARY KEY, status TEXT, rolled_back_at TEXT)"
        )
        connection.executemany(
            "INSERT INTO manual_overrides VALUES (?, ?, ?)",
            [(1, "active", None), (2, "published", None)],
        )
    maintenance = _load_cleanup_module()
    original_backup = maintenance._write_backup

    @contextmanager
    def test_lock(_: Path):
        yield

    def adversarial_backup(rows, **kwargs):
        backup = original_backup(rows, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match="locked"), sqlite3.connect(
            store.db_path, timeout=0.05
        ) as competing:
            competing.execute("BEGIN IMMEDIATE")
            competing.execute("INSERT INTO manual_overrides VALUES (3, 'active', NULL)")
        return backup

    monkeypatch.setattr(maintenance, "_write_backup", adversarial_backup)
    result = maintenance.clean_pending_overrides(
        store, execute=True, confirmation=maintenance.CONFIRM_DELETE_PENDING_OVERRIDES,
        lock_factory=test_lock,
    )
    assert [row["id"] for row in json.loads(Path(result["backup"]).read_text(encoding="utf-8"))["rows"]] == [1]
    store.execute("INSERT INTO manual_overrides (id, status) VALUES (3, 'active')")
    retained = store.query("SELECT id FROM manual_overrides ORDER BY id")
    assert [row["id"] for row in retained] == [2, 3]


def test_clean_overrides_default_lock_conflict_blocks_every_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.storage import update_lock

    maintenance = _load_cleanup_module()
    events: list[str] = []
    store = _TemporarySQLiteStore(tmp_path, events)

    @contextmanager
    def denied_lock(path: Path):
        assert path == store.paths.duckdb_path
        raise RuntimeError("lock held by another writer")
        yield

    monkeypatch.setattr(update_lock, "exclusive_update", denied_lock)
    with pytest.raises(RuntimeError, match="another writer"):
        maintenance.clean_pending_overrides(
            store,
            execute=True,
            confirmation=maintenance.CONFIRM_DELETE_PENDING_OVERRIDES,
        )

    assert events == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert store.connection.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0] == 3
