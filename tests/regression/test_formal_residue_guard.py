"""正式库测试残留清理的授权与事务守卫回归（W1；reports/54 脚本加固证据）。

核对脚本 `scripts/clean-formal-test-residue.py` 的安全契约：默认 dry-run 零
DDL/DML、删除需要独立短语授权、正式库路径授权与删除授权分离、固定表集合与时窗、
逐行 created_at 归一（真实 schema 是 `CURRENT_TIMESTAMP`，naive 按 UTC、同一
instant 的 naive/+00:00/Z/+08:00 结论一致；含 NULL/坏值/越窗整体拒绝）、BEGIN
IMMEDIATE 冻结写窗口、按 rowid 逐条删除、整行备份并回读、两表共享事务、第二表
触发器/sequence/commit 失败全部回滚、外键与 watchlist/规则锁/rule_json 逻辑引用
不做级联（空锁/部分锁不豁免 rule_json 的已发布指标引用，坏 rule_json fail closed）。

所有数据库都建在 `tmp_path` 隔离目录，绝不触碰正式库。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "clean-formal-test-residue.py"

_ISOLATED_SCHEMA = """
CREATE TABLE dsl_expressions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    expression_text TEXT NOT NULL,
    status TEXT NOT NULL,
    content_hash TEXT,
    created_at TIMESTAMP,
    UNIQUE(name, version)
);
CREATE TABLE dsl_dependencies (
    expression_id INTEGER NOT NULL,
    depends_on_id INTEGER NOT NULL,
    PRIMARY KEY (expression_id, depends_on_id),
    FOREIGN KEY (expression_id) REFERENCES dsl_expressions(id),
    FOREIGN KEY (depends_on_id) REFERENCES dsl_expressions(id)
);
CREATE TABLE screening_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    rule_json TEXT NOT NULL,
    locked_indicators TEXT NOT NULL,
    created_at TIMESTAMP,
    UNIQUE(name, version)
);
CREATE TABLE screening_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    rule_id INTEGER,
    data_date TIMESTAMP NOT NULL,
    result_json TEXT NOT NULL,
    columns_json TEXT NOT NULL,
    created_at TIMESTAMP,
    FOREIGN KEY (rule_id) REFERENCES screening_rules(id)
);
CREATE TABLE watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code TEXT NOT NULL,
    group_name TEXT,
    source_rule_id INTEGER,
    source_result_id INTEGER,
    added_at TIMESTAMP,
    FOREIGN KEY (source_rule_id) REFERENCES screening_rules(id),
    FOREIGN KEY (source_result_id) REFERENCES screening_results(id)
);
"""


def _load_script():
    spec = importlib.util.spec_from_file_location("_formal_residue_guard_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def isolated_store(tmp_path: Path):
    """真实 SQLiteStore + tmp_path 隔离库：不解析正式库路径，也不碰正式库。"""
    from app.core.storage.sqlite_store import SQLiteStore

    paths = SimpleNamespace(
        duckdb_path=tmp_path / "valuedashboard.duckdb",
        sqlite_path=tmp_path / "valuedashboard.sqlite",
    )
    paths.validate = lambda: paths
    store = SQLiteStore(paths=paths)
    _exec(store.db_path, _ISOLATED_SCHEMA)
    return store


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    return connection


def _exec(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    connection = _connect(db_path)
    try:
        if sql.lstrip().upper().startswith("CREATE"):
            connection.executescript(sql)
        else:
            connection.execute(sql, params)
        connection.commit()
    finally:
        connection.close()


def _insert(db_path: Path, sql: str, params: tuple[Any, ...]) -> int:
    connection = _connect(db_path)
    try:
        cursor = connection.execute(sql, params)
        connection.commit()
        return int(cursor.lastrowid)
    finally:
        connection.close()


def _scalar(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> Any:
    connection = _connect(db_path)
    try:
        row = connection.execute(sql, params).fetchone()
        return None if row is None else row[0]
    finally:
        connection.close()


def _rows(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    connection = _connect(db_path)
    try:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]
    finally:
        connection.close()


def _count_expression(db_path: Path, name: str, version: int = 1) -> int:
    return int(_scalar(
        db_path,
        "SELECT COUNT(*) FROM dsl_expressions WHERE name = ? AND version = ?",
        (name, version),
    ))


def _seed_expression(
    store: Any,
    name: str = "residue_expr",
    version: int = 1,
    created_at: Any = "2026-07-17 08:00:00",
    *,
    status: str = "draft",
) -> int:
    return _insert(
        store.db_path,
        "INSERT INTO dsl_expressions (name, version, expression_text, status, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (name, version, "close > 0", status, created_at),
    )


def _seed_result(
    store: Any,
    title: str = "residue_result",
    created_at: Any = "2026-07-18 09:00:00",
    *,
    rule_id: int | None = None,
) -> int:
    return _insert(
        store.db_path,
        "INSERT INTO screening_results "
        "(title, rule_id, data_date, result_json, columns_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (title, rule_id, "2026-07-18", "[]", "[]", created_at),
    )


def _seed_rule(
    store: Any,
    name: str = "saved_rule",
    locked: Any = "{}",
    *,
    rule_json: Any = "{}",
) -> int:
    return _insert(
        store.db_path,
        "INSERT INTO screening_rules (name, version, rule_json, locked_indicators, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (name, 1, rule_json, locked, "2026-07-17 08:00:00"),
    )


class _RecordingConnection:
    """记录每条 SQL（用于证明 dry-run 只有 SELECT、失败前没有 DML）。"""

    def __init__(self, raw: sqlite3.Connection, events: list[str], *, fail_on_prefix: str | None = None):
        self._raw = raw
        self.events = events
        self._fail_on_prefix = fail_on_prefix

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        statement = " ".join(str(sql).split())
        self.events.append(statement)
        if self._fail_on_prefix and statement.startswith(self._fail_on_prefix):
            raise sqlite3.OperationalError(f"injected failure: {statement}")
        return self._raw.execute(sql, params)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()


class _RecordingStore:
    """包一层真实 SQLiteStore：只记录，不改变事务/锁语义。"""

    def __init__(self, inner: Any, events: list[str], *, fail_on_prefix: str | None = None):
        self._inner = inner
        self.events = events
        self._fail_on_prefix = fail_on_prefix

    @property
    def db_path(self) -> Path:
        return self._inner.db_path

    @property
    def paths(self) -> Any:
        return self._inner.paths

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.events.append("query::" + " ".join(str(sql).split()))
        return self._inner.query(sql, list(params or []))

    @contextmanager
    def transaction(self):
        self.events.append("transaction-enter")
        with self._inner.transaction() as connection:
            yield _RecordingConnection(connection, self.events, fail_on_prefix=self._fail_on_prefix)
        self.events.append("transaction-exit")


class _CommitFailingConnection(_RecordingConnection):
    def commit(self) -> None:
        raise sqlite3.OperationalError("injected commit failure")


class _CommitFailingStore(_RecordingStore):
    """模拟 SQLiteStore.transaction 在 COMMIT 处失败（写已发生、提交未完成）。"""

    @contextmanager
    def transaction(self):
        self.events.append("transaction-enter")
        connection = _connect(self.db_path)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        proxy = _CommitFailingConnection(connection, self.events)
        try:
            yield proxy
            proxy.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


class _DeniedLockStore:
    """未确认授权前不得碰数据库：任何属性访问都视为失败。"""

    @property
    def db_path(self) -> Path:
        raise AssertionError("store touched before authorization")

    @property
    def paths(self) -> Any:
        raise AssertionError("store touched before authorization")

    def query(self, sql: str, params: Any = None):
        raise AssertionError("store touched before authorization")


def _delete_statements(events: list[str]) -> list[str]:
    return [statement for statement in events if statement.upper().startswith("DELETE")]


def _run_confirmed(maintenance: Any, store: Any, **kwargs: Any):
    return maintenance.clean_formal_test_residue(
        store,
        execute=True,
        confirmation=maintenance.CONFIRM_DELETE_FORMAL_TEST_RESIDUE,
        **kwargs,
    )


def test_script_import_has_no_database_calls() -> None:
    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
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
    _load_script()


def test_cleanup_script_has_no_unguarded_dynamic_delete() -> None:
    from scripts.verify_no_dangerous_maintenance import scan_script

    findings = scan_script(SCRIPT_PATH, root=SCRIPT_PATH.parent)
    assert [finding for finding in findings if finding.violation] == []
    assert [finding for finding in findings if finding.table == "<dynamic>"] == []


def test_default_dry_run_executes_only_read_queries(isolated_store: Any, tmp_path: Path) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    result = maintenance.clean_formal_test_residue(store)

    assert result["mode"] == "dry-run"
    assert result["before"] == result["after"] == 2
    assert result["deleted"] == 0
    assert result["backup"] is None
    assert result["ready_to_execute"] is True
    assert result["tables"]["dsl_expressions"]["count"] == 1
    assert result["tables"]["screening_results"]["count"] == 1
    assert "transaction-enter" not in events
    assert events and all(event.startswith("query::SELECT") for event in events)
    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _count_expression(isolated_store.db_path, "residue_expr") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM sqlite_sequence") == 2


def test_dry_run_reports_blockers_without_writing(isolated_store: Any, tmp_path: Path) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store, created_at="2026-07-23 08:00:00")
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    result = maintenance.clean_formal_test_residue(store)

    assert result["mode"] == "dry-run"
    assert result["ready_to_execute"] is False
    assert result["blockers"]
    assert any("refusing the whole cleanup" in blocker for blocker in result["blockers"])
    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()


def test_execute_requires_confirmation_before_touching_the_store() -> None:
    maintenance = _load_script()
    with pytest.raises(ValueError, match="explicit --execute"):
        maintenance.clean_formal_test_residue(_DeniedLockStore(), execute=True)
    with pytest.raises(ValueError, match="explicit --execute"):
        maintenance.clean_formal_test_residue(
            _DeniedLockStore(), execute=True, confirmation="WRONG_PHRASE"
        )


def test_real_cli_without_confirmation_phrase_exits_2() -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("VD_")}
    cases = [
        ("--execute",),
        ("--execute", "--confirm", "WRONG_PHRASE"),
        ("--confirm", "DELETE_FORMAL_TEST_RESIDUE"),
    ]
    for arguments in cases:
        completed = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *arguments],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        assert completed.returncode == 2, completed.stderr
        assert completed.stdout == ""


def test_real_cli_dry_run_still_requires_formal_path_authorization() -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("VD_")}
    completed = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert completed.returncode == 2
    assert "VD_ENV" in completed.stderr or "Missing environment variables" in completed.stderr


@pytest.mark.parametrize(
    "created_at",
    [
        None,
        "not-a-date",
        "",
        "2026-07-22 00:00:00",
        "2026-07-23T10:00:00+08:00",
        "2026-07-21T20:00:00+00:00",
    ],
)
def test_any_invalid_window_row_rejects_the_whole_cleanup(
    isolated_store: Any, tmp_path: Path, created_at: Any
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store, created_at=created_at)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(maintenance.ResidueGuardError, match="refusing the whole cleanup"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _count_expression(isolated_store.db_path, "residue_expr") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1


def test_legal_residue_is_backed_up_deleted_and_sequence_reset(
    isolated_store: Any, tmp_path: Path
) -> None:
    """合法残留：混合 created_at 写法全部删掉；备份含整行；sequence 归零。"""
    maintenance = _load_script()
    # naive 是 UTC（真实 schema 的 CURRENT_TIMESTAMP 写入事实）：15:30Z = 北京 23:30，合法。
    _seed_expression(isolated_store, "naive_late", created_at="2026-07-21 15:30:00")
    _seed_expression(isolated_store, "aware_z", created_at="2026-07-20T10:00:00Z")
    _seed_expression(isolated_store, "offset_row", created_at="2026-07-19T10:00:00+08:00")
    _seed_result(isolated_store, "r1", created_at="2026-07-17 08:00:00")
    _seed_result(isolated_store, "r2", created_at="2026-07-21T23:59:59+08:00")
    rule_id = _seed_rule(isolated_store)
    _insert(
        isolated_store.db_path,
        "INSERT INTO watchlist (stock_code, group_name, added_at) VALUES (?, ?, ?)",
        ("600519", "manual", "2026-07-17 08:00:00"),
    )
    expected = {
        table: _rows(isolated_store.db_path, f"SELECT rowid AS __rowid, * FROM {table} ORDER BY rowid")
        for table in ("dsl_expressions", "screening_results")
    }
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    result = _run_confirmed(maintenance, store)

    assert result["mode"] == "execute"
    assert result["before"] == result["deleted"] == 5
    assert result["after"] == 0
    assert result["tables"]["dsl_expressions"]["deleted"] == 3
    assert result["tables"]["screening_results"]["deleted"] == 2
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM dsl_expressions") == 0
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 0
    # 非目标表原样保留。
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_rules") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM watchlist") == 1
    # 备份必须含原记录（rowid + 全部列）并逐个表格比对。
    backup = json.loads(Path(result["backup"]).read_text(encoding="utf-8"))
    for table in ("dsl_expressions", "screening_results"):
        assert backup["tables"][table]["rows"] == expected[table]
        assert backup["tables"][table]["rowids"] == [row["__rowid"] for row in expected[table]]
    assert not (tmp_path / ".value-dashboard.update.lock").exists()
    # sequence 已清掉：下一条自增从 1 开始。
    new_id = _seed_expression(isolated_store, "after_cleanup")
    assert new_id == 1
    assert int(_scalar(isolated_store.db_path, "SELECT seq FROM sqlite_sequence WHERE name = ?", ("dsl_expressions",))) == 1
    assert rule_id == 1


def test_second_execute_on_empty_tables_is_a_noop(isolated_store: Any, tmp_path: Path) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    _run_confirmed(maintenance, isolated_store)
    backups = sorted((tmp_path / "maintenance_backups").glob("*.json"))
    assert len(backups) == 1
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    result = _run_confirmed(maintenance, store)

    assert result["before"] == result["after"] == result["deleted"] == 0
    assert result["backup"] is None
    assert _delete_statements(events) == []
    assert sorted((tmp_path / "maintenance_backups").glob("*.json")) == backups


def test_dsl_dependency_reference_blocks_cleanup(isolated_store: Any, tmp_path: Path) -> None:
    maintenance = _load_script()
    first_id = _seed_expression(isolated_store, "base")
    second_id = _seed_expression(isolated_store, "derived")
    _insert(
        isolated_store.db_path,
        "INSERT INTO dsl_dependencies (expression_id, depends_on_id) VALUES (?, ?)",
        (second_id, first_id),
    )
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(maintenance.ResidueGuardError, match="dsl_dependencies"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM dsl_expressions") == 2
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM dsl_dependencies") == 1
    assert int(first_id) == 1 and int(second_id) == 2


def test_watchlist_reference_blocks_cleanup_without_cascade(
    isolated_store: Any, tmp_path: Path
) -> None:
    maintenance = _load_script()
    result_id = _seed_result(isolated_store)
    _insert(
        isolated_store.db_path,
        "INSERT INTO watchlist (stock_code, group_name, source_result_id, added_at) "
        "VALUES (?, ?, ?, ?)",
        ("600519", "rule", result_id, "2026-07-18 10:00:00"),
    )
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(maintenance.ResidueGuardError, match="watchlist"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM watchlist") == 1


def test_rule_locked_indicator_reference_blocks_cleanup(
    isolated_store: Any, tmp_path: Path
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store, "locked_metric", status="published")
    _seed_rule(
        isolated_store,
        "saved_rule",
        json.dumps({"locked_metric": {"version": 1, "content_hash": "abc"}}),
    )
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(maintenance.ResidueGuardError, match="locks residue indicator"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert _count_expression(isolated_store.db_path, "locked_metric") == 1


def test_backup_write_failure_blocks_before_dml(
    isolated_store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    backup_file = tmp_path / "not-a-directory"
    backup_file.write_text("x", encoding="utf-8")
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(OSError):
        _run_confirmed(maintenance, store, backup_dir=backup_file)

    assert _delete_statements(events) == []
    assert _count_expression(isolated_store.db_path, "residue_expr") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1


def test_backup_fsync_failure_blocks_before_dml(
    isolated_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    def failing_fsync(_: int) -> None:
        raise OSError("injected fsync failure")

    monkeypatch.setattr(maintenance.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="injected fsync failure"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert _count_expression(isolated_store.db_path, "residue_expr") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1


def test_backup_readback_mismatch_blocks_before_dml(
    isolated_store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)
    original_dump = maintenance.json.dump

    def corrupted_dump(payload: Any, handle: Any, **kwargs: Any) -> None:
        original_dump({"tables": {}}, handle, **kwargs)

    monkeypatch.setattr(maintenance.json, "dump", corrupted_dump)
    with pytest.raises(maintenance.ResidueGuardError, match="backup verification failed"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert _count_expression(isolated_store.db_path, "residue_expr") == 1
    # 备份文件（内容被篡改）保留为审计证据，但一行都没删。
    assert len(list((tmp_path / "maintenance_backups").glob("*.json"))) == 1


def test_second_table_trigger_failure_rolls_back_both_tables(isolated_store: Any) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store, "first_table")
    _seed_result(isolated_store, "second_table")
    _exec(
        isolated_store.db_path,
        "CREATE TRIGGER residue_second_table_guard BEFORE DELETE ON screening_results "
        "BEGIN SELECT RAISE(ABORT, 'second table blocked'); END",
    )
    sequence_before = _rows(isolated_store.db_path, "SELECT name, seq FROM sqlite_sequence ORDER BY name")

    with pytest.raises(sqlite3.IntegrityError, match="second table blocked"):
        _run_confirmed(maintenance, isolated_store)

    assert _count_expression(isolated_store.db_path, "first_table") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1
    assert _rows(isolated_store.db_path, "SELECT name, seq FROM sqlite_sequence ORDER BY name") == sequence_before


def test_sequence_failure_rolls_back_both_tables(isolated_store: Any) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events, fail_on_prefix="DELETE FROM sqlite_sequence")

    with pytest.raises(sqlite3.OperationalError, match="injected failure"):
        _run_confirmed(maintenance, store)

    assert _count_expression(isolated_store.db_path, "residue_expr") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1
    assert _scalar(isolated_store.db_path, "SELECT seq FROM sqlite_sequence WHERE name = ?", ("dsl_expressions",)) == 1


def test_commit_failure_rolls_back_both_tables(isolated_store: Any) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    events: list[str] = []
    store = _CommitFailingStore(isolated_store, events)

    with pytest.raises(sqlite3.OperationalError, match="injected commit failure"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) != []
    assert _count_expression(isolated_store.db_path, "residue_expr") == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1
    assert _scalar(isolated_store.db_path, "SELECT seq FROM sqlite_sequence WHERE name = ?", ("screening_results",)) == 1


def test_begin_immediate_blocks_second_writer_and_new_row_survives(
    isolated_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    competitor_errors: list[str] = []
    original_backup = maintenance._write_backup

    def observed_backup(rows_by_table: Any, **kwargs: Any) -> Path:
        target = original_backup(rows_by_table, **kwargs)
        competitor = sqlite3.connect(str(isolated_store.db_path), timeout=0.05)
        try:
            with pytest.raises(sqlite3.OperationalError) as raised:
                competitor.execute("BEGIN IMMEDIATE")
                competitor.execute(
                    "INSERT INTO screening_results "
                    "(title, data_date, result_json, columns_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("late", "2026-12-13", "[]", "[]", "2026-12-13 10:00:00"),
                )
            competitor_errors.append(str(raised.value))
        finally:
            competitor.close()
        return target

    monkeypatch.setattr(maintenance, "_write_backup", observed_backup)
    result = _run_confirmed(maintenance, isolated_store)

    assert result["deleted"] == 2
    assert competitor_errors and "locked" in competitor_errors[0].lower()
    # 事务外新插入的行不是本次 cohort，绝不能被误删；再跑 execute 必须整单拒绝。
    _insert(
        isolated_store.db_path,
        "INSERT INTO screening_results "
        "(title, data_date, result_json, columns_json, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("new_row", "2026-12-13", "[]", "[]", "2026-12-13 10:00:00"),
    )
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1
    with pytest.raises(maintenance.ResidueGuardError, match="refusing the whole cleanup"):
        _run_confirmed(maintenance, isolated_store)
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_results") == 1
    assert _rows(
        isolated_store.db_path, "SELECT title FROM screening_results"
    ) == [{"title": "new_row"}]


def test_backup_counts_use_selected_rows_not_driver_rowcount(
    isolated_store: Any, tmp_path: Path
) -> None:
    """AFTER DELETE 触发器会改写驱动层的 changes 数量，但统计必须来自 SELECT cohort。"""
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    _exec(isolated_store.db_path, "CREATE TABLE residue_audit (id INTEGER PRIMARY KEY, note TEXT)")
    _exec(
        isolated_store.db_path,
        "CREATE TRIGGER residue_audit AFTER DELETE ON screening_results "
        "BEGIN INSERT INTO residue_audit (note) VALUES ('deleted'); END",
    )

    result = _run_confirmed(maintenance, isolated_store)

    assert result["before"] == result["deleted"] == 2
    assert result["tables"]["dsl_expressions"]["deleted"] == 1
    assert result["tables"]["screening_results"]["deleted"] == 1
    backup = json.loads(Path(result["backup"]).read_text(encoding="utf-8"))
    backed_up = sum(len(backup["tables"][table]["rows"]) for table in backup["tables"])
    assert backed_up == 2
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM residue_audit") == 1


def test_lock_conflict_blocks_every_write(
    isolated_store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.storage import update_lock

    maintenance = _load_script()
    _seed_expression(isolated_store)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    @contextmanager
    def denied_lock(_: Path):
        raise RuntimeError("lock held by another writer")
        yield

    monkeypatch.setattr(update_lock, "exclusive_update", denied_lock)
    with pytest.raises(RuntimeError, match="another writer"):
        _run_confirmed(maintenance, store)

    assert events == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _count_expression(isolated_store.db_path, "residue_expr") == 1


def test_illegal_table_set_is_rejected_before_any_sql(
    isolated_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = _load_script()
    monkeypatch.setattr(maintenance, "TABLES", ("dsl_expressions", "sqlite_master"))
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(maintenance.ResidueGuardError, match="unknown table set"):
        maintenance.clean_formal_test_residue(store)
    with pytest.raises(maintenance.ResidueGuardError, match="unknown table set"):
        _run_confirmed(maintenance, store)
    assert events == []


def test_execute_order_is_lock_transaction_begin_backup_delete(
    isolated_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 exclusive_update 必须在同一 BEGIN IMMEDIATE 事务外，且备份先于任何 DML。"""
    maintenance = _load_script()
    _seed_expression(isolated_store)
    _seed_result(isolated_store)
    events: list[str] = []

    @contextmanager
    def observed_lock(_: Path):
        events.append("lock-enter")
        yield
        events.append("lock-exit")

    original_backup = maintenance._write_backup

    def observed_backup(rows_by_table: Any, **kwargs: Any) -> Path:
        events.append("backup")
        return original_backup(rows_by_table, **kwargs)

    monkeypatch.setattr(maintenance, "_write_backup", observed_backup)
    store = _RecordingStore(isolated_store, events)
    _run_confirmed(maintenance, store, lock_factory=observed_lock)

    assert events[0] == "lock-enter"
    assert events[1] == "transaction-enter"
    assert events[2] == "BEGIN IMMEDIATE"
    backup_index = events.index("backup")
    deletes = [index for index, event in enumerate(events) if event.startswith("DELETE FROM dsl_")]
    assert deletes and all(index > backup_index for index in deletes)
    assert events[-2:] == ["transaction-exit", "lock-exit"]


# ─── F1：created_at 的真实时区语义（CURRENT_TIMESTAMP = UTC naive） ─────────────


def test_naive_created_at_follows_documented_utc_parser() -> None:
    """naive 是 UTC：同一 instant 的 naive / Z / +00:00 / +08:00 归一结果相同。"""
    maintenance = _load_script()
    same_instant = {
        maintenance._normalise_created_at("2026-07-21 16:00:00"),
        maintenance._normalise_created_at("2026-07-21T16:00:00Z"),
        maintenance._normalise_created_at("2026-07-21T16:00:00+00:00"),
        maintenance._normalise_created_at("2026-07-22T00:00:00+08:00"),
    }
    assert len(same_instant) == 1
    assert maintenance._normalise_created_at("2026-07-21 15:59:59") < maintenance.TEST_WINDOW_END
    assert same_instant.pop() >= maintenance.TEST_WINDOW_END
    # 2026-07-21 20:00:00 naive UTC = 2026-07-22 04:00+08，必须越窗。
    assert maintenance._normalise_created_at("2026-07-21 20:00:00") == (
        maintenance._normalise_created_at("2026-07-22T04:00:00+08:00")
    )
    assert maintenance._normalise_created_at("2026-07-21 20:00:00") >= maintenance.TEST_WINDOW_END
    # 旧实现把 naive 当北京时间：23:30 会被误判成合法；真实 schema（UTC）下它越窗。
    assert maintenance._normalise_created_at("2026-07-21 23:30:00") >= maintenance.TEST_WINDOW_END


@pytest.mark.parametrize(
    "created_at",
    [
        "2026-07-21 15:59:59",          # naive UTC == 北京 2026-07-21 23:59:59
        "2026-07-21T15:59:59Z",         # 同一 instant 的 Z 写法
        "2026-07-21T15:59:59+00:00",    # 同一 instant 的 +00:00 写法
        "2026-07-21T23:59:59+08:00",    # 同一 instant 的北京时间写法
    ],
)
def test_same_instant_before_cutoff_is_deleted(
    isolated_store: Any, created_at: str
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store, "same_instant", created_at=created_at)

    result = _run_confirmed(maintenance, isolated_store)

    assert result["deleted"] == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM dsl_expressions") == 0


@pytest.mark.parametrize(
    "created_at",
    [
        "2026-07-21 16:00:00",          # naive UTC == 北京 2026-07-22 00:00（边界）
        "2026-07-21T16:00:00Z",         # 同一 instant 的 Z 写法
        "2026-07-21T16:00:00+00:00",    # 同一 instant 的 +00:00 写法
        "2026-07-22T00:00:00+08:00",    # 同一 instant 的北京时间写法
        "2026-07-21 20:00:00",          # naive UTC == 北京 2026-07-22 04:00
        "2026-07-22T04:00:00+08:00",    # 上一条的北京时间写法（同一 instant）
    ],
)
def test_same_instant_at_or_after_cutoff_is_refused(
    isolated_store: Any, created_at: str
) -> None:
    maintenance = _load_script()
    _seed_expression(isolated_store, "same_instant", created_at=created_at)

    with pytest.raises(maintenance.ResidueGuardError, match="refusing the whole cleanup"):
        _run_confirmed(maintenance, isolated_store)

    assert _count_expression(isolated_store.db_path, "same_instant") == 1

# ─── F2：rule_json 对已发布 DSL 指标的引用（空锁/部分锁不豁免） ──────────────


def _condition_tree(*fields: str) -> dict[str, Any]:
    return {
        "logic": "AND",
        "rules": [{"field": field, "op": ">", "value": 0} for field in fields],
    }


def _seed_published_expression(store: Any, name: str) -> int:
    return _seed_expression(store, name, status="published")


def _rule_snapshot(store: Any, rule_id: int) -> list[dict[str, Any]]:
    return _rows(
        store.db_path,
        "SELECT rule_json, locked_indicators FROM screening_rules WHERE id = ?",
        (rule_id,),
    )


@pytest.mark.parametrize(
    "rule_json",
    [
        {"conditions": _condition_tree("published_metric")},
        {
            "conditions": {
                "logic": "AND",
                "rules": [
                    {
                        "logic": "OR",
                        "rules": [
                            {"field": "pe_ttm", "op": ">", "value": 0},
                            {"field": "published_metric", "op": ">", "value": 0},
                        ],
                    },
                ],
            },
        },
        {
            "conditions": {
                "logic": "AND",
                "rules": [
                    {"field": "free_cash_flow", "op": ">", "right_field": "published_metric"},
                ],
            },
        },
        {"sort": [{"field": "published_metric", "direction": "desc"}]},
        {
            "sort": [
                {"field": "published_metric", "rank_mode": "market_rank", "direction": "desc"}
            ],
        },
        {
            "conditions": {
                "logic": "AND",
                "rules": [
                    {"field": "published_metric", "rank_mode": "market_rank", "op": ">", "value": 0}
                ],
            },
        },
        {"columns": ["stock_code", {"field": "published_metric", "rank_mode": "market_rank"}]},
        {"columns": ["published_metric"]},
        # 扁平 scalar（已展开成 `<base>_market_rank` 的旧写法）与对象列同一身份边界：
        # 空锁不豁免，引用集必须是「识别出的排名后缀 + 实际已发布的基名」。
        {"conditions": _condition_tree("published_metric_market_rank")},
        {"sort": [{"field": "published_metric_market_rank", "direction": "desc"}]},
        {"columns": ["stock_code", "published_metric_market_rank"]},
    ],
)
def test_rule_json_reference_sources_block_cleanup(
    isolated_store: Any, tmp_path: Path, rule_json: dict[str, Any]
) -> None:
    """conditions（含 nested/right_field）、sort、对象/纯字段/扁平排名 scalar 列都必须拦住。"""
    maintenance = _load_script()
    _seed_published_expression(isolated_store, "published_metric")
    serialized = json.dumps(rule_json)
    rule_id = _seed_rule(isolated_store, "saved_rule", "{}", rule_json=serialized)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    preview = maintenance.clean_formal_test_residue(store)
    assert preview["ready_to_execute"] is False
    assert any("rule_json references published residue" in item for item in preview["blockers"])

    with pytest.raises(
        maintenance.ResidueGuardError, match="rule_json references published residue"
    ):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _count_expression(isolated_store.db_path, "published_metric") == 1
    assert _rule_snapshot(isolated_store, rule_id) == [
        {"rule_json": serialized, "locked_indicators": "{}"}
    ]


def test_partial_lock_does_not_exempt_rule_json_reference(
    isolated_store: Any, tmp_path: Path
) -> None:
    maintenance = _load_script()
    _seed_published_expression(isolated_store, "locked_metric")
    _seed_published_expression(isolated_store, "unlocked_metric")
    rule_json = json.dumps({"conditions": _condition_tree("locked_metric", "unlocked_metric")})
    locked = json.dumps({"locked_metric": {"version": 1, "content_hash": "abc"}})
    rule_id = _seed_rule(isolated_store, "saved_rule", locked, rule_json=rule_json)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(maintenance.ResidueGuardError, match="unlocked_metric"):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _count_expression(isolated_store.db_path, "locked_metric") == 1
    assert _count_expression(isolated_store.db_path, "unlocked_metric") == 1
    assert _rule_snapshot(isolated_store, rule_id) == [
        {"rule_json": rule_json, "locked_indicators": locked}
    ]


def test_builtin_only_rule_does_not_block_unreferenced_published_deletion(
    isolated_store: Any,
) -> None:
    """只引用内置字段的规则不能把"明确不相关"的已发布表达式误判成引用。"""
    maintenance = _load_script()
    _seed_published_expression(isolated_store, "unrelated_published")
    rule_json = json.dumps(
        {
            "conditions": {"logic": "AND", "rules": [
                {"field": "pe_ttm", "op": "<", "value": 30},
                # 内置可排名指标的扁平 scalar：基名不是已发布 DSL，不得误判成引用。
                {"field": "pe_ttm_market_rank", "op": ">", "value": 0},
            ]},
            "sort": [{"field": "roe_market_rank", "direction": "desc"}],
            "columns": [
                "stock_code",
                {"field": "pb_mrq", "rank_mode": "market_rank"},
                "pe_ttm_market_rank",
            ],
        }
    )
    _seed_rule(isolated_store, "builtin_rule", "{}", rule_json=rule_json)

    result = _run_confirmed(maintenance, isolated_store)

    assert result["deleted"] == 1
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM dsl_expressions") == 0
    assert _scalar(isolated_store.db_path, "SELECT COUNT(*) FROM screening_rules") == 1


@pytest.mark.parametrize(
    "rule_json",
    [
        "",
        "not-json",
        "[]",
        "42",
        '{"conditions": []}',
        '{"columns": {"field": "pe_ttm"}}',
        '{"sort": "desc"}',
        '{"conditions": null}',
        '{"sort": null}',
    ],
)
def test_unresolvable_rule_json_fails_closed(
    isolated_store: Any, tmp_path: Path, rule_json: str
) -> None:
    maintenance = _load_script()
    _seed_published_expression(isolated_store, "published_metric")
    rule_id = _seed_rule(isolated_store, "saved_rule", "{}", rule_json=rule_json)
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    with pytest.raises(maintenance.ResidueGuardError, match="screening_rules id="):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _count_expression(isolated_store.db_path, "published_metric") == 1
    assert _rule_snapshot(isolated_store, rule_id) == [
        {"rule_json": rule_json, "locked_indicators": "{}"}
    ]


# ─── F3：后来发布的同名 native 不能改写旧派生锁的引用身份 ──────────────────


_FOO_RULE_JSON = {"columns": ["stock_code", "foo_market_rank"]}
_FOO_LOCKED = {"foo": {"version": 1, "content_hash": "hash-foo-v1"}}


def test_reference_guard_uses_stored_lock_identity_when_native_namesake_outside_candidates(
    isolated_store: Any,
) -> None:
    """候选只有旧 foo v2、native 不在候选集：无 hints 会误选 native 并放过 foo。"""
    maintenance = _load_script()
    # 规则锁的 foo v1 已不在库（历史版本），当前只剩旧 foo v2 作候选；
    # native foo_market_rank 已发布但不在本次“候选”集合里。
    _seed_expression(isolated_store, "foo", 2, status="published")
    _seed_expression(isolated_store, "foo_market_rank", 1, status="published")
    rule_id = _seed_rule(
        isolated_store, "saved_rule", json.dumps(_FOO_LOCKED),
        rule_json=json.dumps(_FOO_RULE_JSON),
    )
    run = maintenance._store_query(isolated_store)

    # 旧行为（无 hints）：literal-first 解析成后来发布的 native，与候选 {foo}
    # 不相交 —— 会放过正在被清理的 foo v2。
    assert maintenance._referenced_published_names(
        run, rule_id, _FOO_RULE_JSON,
    ) == {"foo_market_rank"}
    # 新行为：stored foo 锁作为身份 evidence -> 指向 foo，命中候选。
    assert maintenance._referenced_published_names(
        run, rule_id, _FOO_RULE_JSON, lock_names={"foo"},
    ) == {"foo"}

    with pytest.raises(
        maintenance.ResidueGuardError,
        match=r"references published residue indicator\(s\) \['foo'\]",
    ):
        maintenance._require_rule_lock_refs(run, [{"name": "foo", "version": 2}])

    # 守卫本身只读：两行表达式和规则快照都原样。
    assert _count_expression(isolated_store.db_path, "foo", 2) == 1
    assert _count_expression(isolated_store.db_path, "foo_market_rank") == 1
    assert _rule_snapshot(isolated_store, rule_id) == [{
        "rule_json": json.dumps(_FOO_RULE_JSON),
        "locked_indicators": json.dumps(_FOO_LOCKED),
    }]


def test_cleanup_names_derived_foo_not_later_native_namesake(
    isolated_store: Any, tmp_path: Path,
) -> None:
    """公开清理路径也按 stored 锁指向 foo（而不是同名 native），拒绝且 DB 原样。"""
    maintenance = _load_script()
    _seed_expression(isolated_store, "foo", 2, status="published")
    _seed_expression(isolated_store, "foo_market_rank", 1, status="published")
    rule_id = _seed_rule(
        isolated_store, "saved_rule", json.dumps(_FOO_LOCKED),
        rule_json=json.dumps(_FOO_RULE_JSON),
    )
    events: list[str] = []
    store = _RecordingStore(isolated_store, events)

    preview = maintenance.clean_formal_test_residue(store)
    assert preview["ready_to_execute"] is False
    blockers = [
        item for item in preview["blockers"]
        if "rule_json references published residue" in item
    ]
    assert len(blockers) == 1
    assert "['foo']" in blockers[0]
    assert "foo_market_rank" not in blockers[0]

    with pytest.raises(
        maintenance.ResidueGuardError, match="rule_json references published residue",
    ):
        _run_confirmed(maintenance, store)

    assert _delete_statements(events) == []
    assert not (tmp_path / "maintenance_backups").exists()
    assert _count_expression(isolated_store.db_path, "foo", 2) == 1
    assert _count_expression(isolated_store.db_path, "foo_market_rank") == 1
    assert _rule_snapshot(isolated_store, rule_id) == [{
        "rule_json": json.dumps(_FOO_RULE_JSON),
        "locked_indicators": json.dumps(_FOO_LOCKED),
    }]
