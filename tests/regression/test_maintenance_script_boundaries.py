"""Data-maintenance scripts must honor the same database boundary as the application."""

from __future__ import annotations

import ast
import importlib.util
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

WRITER_SCRIPTS = (
    "import_csmar.py",
    "supplement_akshare.py",
    "import_csv_to_db.py",
)


def test_data_writer_scripts_use_validated_store_instead_of_direct_connections() -> None:
    scripts_dir = Path(__file__).parents[2] / "scripts"
    for script_name in WRITER_SCRIPTS:
        source = (scripts_dir / script_name).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=script_name)
        direct_connections = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "duckdb"
            and node.func.attr == "connect"
        ]
        assert direct_connections == [], f"{script_name} bypasses DuckDBStore at {direct_connections}"
        assert "require_formal_maintenance_paths" in source
        assert "DuckDBStore(paths=paths)" in source


# reports/211 §3.3/§6: import safety and write ordering are behavioral contracts.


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


# --------------------------------------------------------------------------- #
# task-50: proofs must be anchored to the real shared runtime, not names
# --------------------------------------------------------------------------- #
def test_csmar_runtime_delete_uses_finite_caller_registries() -> None:
    from scripts.verify_no_dangerous_maintenance import (
        _CSMAR_CALLER_SCRIPTS,
        _csmar_known_tables,
        scan_runtime_sources,
    )

    root = Path(__file__).parents[2]
    registry: set[str] = set()
    for name in _CSMAR_CALLER_SCRIPTS:
        tables, problem = _csmar_known_tables(root / "scripts" / name)
        assert problem == "" and tables, f"{name}: {problem}"
        registry.update(tables)

    findings = scan_runtime_sources(root)
    assert {finding.table for finding in findings} == registry
    assert all(finding.has_where and finding.has_guard and not finding.violation for finding in findings)
    assert all("known_tables" in finding.evidence for finding in findings)

    runtime = (root / "app/core/storage/csmar_atomic.py").read_text(encoding="utf-8")
    assert "if table not in known_tables or not _SIMPLE_IDENT.fullmatch(table):" in runtime
    assert "DELETE FROM {table} WHERE source = ?" in runtime


def test_cold_and_rebuild_proofs_are_anchored_to_real_structure() -> None:
    root = Path(__file__).parents[2]
    cold = (root / "scripts/cold_archive_split.py").read_text(encoding="utf-8")
    assert 'PARKED_SUFFIX = "__cold_parked"' in cold
    assert "if authorized is None:" in cold
    assert cold.index("if authorized is None:") < cold.index("drop_parked_tables(target, authorized, manifest)")
    assert "name.replace('\"', '\"\"')" in cold

    rebuild = (root / "scripts/rebuild_duckdb.py").read_text(encoding="utf-8")
    assert "if dest.exists():" in rebuild
    assert rebuild.index("if dest.exists():") < rebuild.index("_connect(dest")
    assert "duckdb.connect(str(path)" in rebuild


def test_read_only_wrappers_are_anchored_to_real_engine_connections() -> None:
    from scripts.verify_no_dangerous_maintenance import scan_script

    root = Path(__file__).parents[2]
    repair = (root / "scripts/repair_data_defects.py").read_text(encoding="utf-8")
    nonstandard = (root / "scripts/repair_nonstandard_report_dates.py").read_text(encoding="utf-8")
    assert repair.count("duckdb.connect(db_path, read_only=True)") == 1
    assert nonstandard.count("duckdb.connect(db_path, read_only=True)") == 1
    assert "read_only=False" not in repair and "read_only=False" not in nonstandard
    assert "self._connection.execute(sql" in repair
    assert "self._connection.execute(sql" in nonstandard

    for relative in (
        "scripts/repair_data_defects.py",
        "scripts/repair_nonstandard_report_dates.py",
    ):
        findings = scan_script(root / relative, root=root)
        assert [finding for finding in findings if finding.violation] == []
        # The wrapper may forward an untyped caller's SQL to the read-only
        # engine; that is safe only with the engine proof recorded on the finding.
        assert all(
            finding.proof == "readonly_connection"
            for finding in findings if finding.table == "<dynamic>"
        )

    # SQLite read-only goes through the single shared factory (as_uri + literal
    # mode=ro + PRAGMA query_only=ON), not a per-script URI string or docstring.
    export = (root / "scripts/export_data_package.py").read_text(encoding="utf-8")
    assert "from app.core.storage.sqlite_store import open_readonly_sqlite" in export
    assert "self._sqlite = open_readonly_sqlite(self._sqlite_path)" in export
    reader_body = export[export.index("class _Reader:"):]
    assert 'sqlite3.connect(f"file:' not in reader_body
    assert "mode=rw" not in reader_body


def test_open_readonly_sqlite_factory_enforces_query_only_and_rejects_uri_injection(
    tmp_path: Path,
) -> None:
    """The scanner anchor must match real engine capability, not a literal name."""
    from app.core.storage.sqlite_store import open_readonly_sqlite

    def scalar(path: Path, statement: str):
        connection = sqlite3.connect(str(path))
        try:
            return connection.execute(statement).fetchone()
        finally:
            connection.close()

    database = tmp_path / "probe.sqlite"
    seed = sqlite3.connect(str(database))
    try:
        seed.execute("CREATE TABLE probe (x INTEGER)")
        seed.execute("INSERT INTO probe VALUES (1)")
        seed.commit()
    finally:
        seed.close()

    read_only = open_readonly_sqlite(database)
    try:
        assert read_only.execute("PRAGMA query_only").fetchone() == (1,)
        assert read_only.execute("SELECT COUNT(*) FROM probe").fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError):
            read_only.execute("DELETE FROM probe")
        with pytest.raises(sqlite3.OperationalError):
            read_only.execute("CREATE TABLE evil (x INTEGER)")
    finally:
        read_only.close()
    assert scalar(database, "SELECT COUNT(*) FROM probe") == (1,)

    # A real file name containing URI delimiters stays a file name (as_uri
    # percent-encodes it); it can still be opened read-only and refuses writes.
    weird = tmp_path / "probe # 中文.sqlite"
    seed = sqlite3.connect(str(weird))
    try:
        seed.execute("CREATE TABLE probe (x INTEGER)")
        seed.execute("INSERT INTO probe VALUES (7)")
        seed.commit()
    finally:
        seed.close()
    escaped = open_readonly_sqlite(weird)
    try:
        assert escaped.execute("PRAGMA query_only").fetchone() == (1,)
        assert escaped.execute("SELECT * FROM probe").fetchall() == [(7,)]
        with pytest.raises(sqlite3.OperationalError):
            escaped.execute("DELETE FROM probe")
    finally:
        escaped.close()

    # Raw f-string concatenation (the old pattern) is exploitable; the shared
    # factory must never turn this path into a writable connection.
    attack_path = Path(str(database) + "?mode=rw&")
    raw = sqlite3.connect(f"file:{attack_path}?mode=ro", uri=True)
    try:
        raw.execute("INSERT INTO probe VALUES (99)")
        raw.commit()
    finally:
        raw.close()
    assert scalar(database, "SELECT COUNT(*) FROM probe") == (2,)
    cleanup = sqlite3.connect(str(database))
    try:
        cleanup.execute("DELETE FROM probe WHERE x = 99")
        cleanup.commit()
    finally:
        cleanup.close()
    try:
        hijack = open_readonly_sqlite(attack_path)
    except sqlite3.OperationalError:
        hijack = None
    if hijack is not None:
        try:
            with pytest.raises(sqlite3.OperationalError):
                hijack.execute(
                    "INSERT INTO probe VALUES (100)"
                )
        finally:
            hijack.close()
    assert scalar(database, "SELECT COUNT(*) FROM probe") == (1,)


def test_sqlite_mode_ro_primary_cap_matches_engine_and_scanner(tmp_path: Path) -> None:
    from scripts.verify_no_dangerous_maintenance import scan_script

    primary = tmp_path / "primary.sqlite"
    other = tmp_path / "other.sqlite"
    for path in (primary, other):
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE manual_overrides (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO manual_overrides VALUES (1)")

    reader = sqlite3.connect(f"file:{primary}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("DELETE FROM manual_overrides")
        reader.execute(f"ATTACH DATABASE '{other}' AS other")
        # mode=ro is per-database: the attached schema is writable, so the
        # scanner must never extend the primary read-only proof to it.
        reader.execute("DELETE FROM other.manual_overrides")
        assert reader.execute("SELECT COUNT(*) FROM other.manual_overrides").fetchone()[0] == 0
    finally:
        reader.close()

    script = tmp_path / "schema_cap.py"
    script.write_text(
        "import sqlite3\n"
        "class Pack:\n"
        "    def __init__(self):\n"
        "        self._sqlite = sqlite3.connect('file:primary.sqlite?mode=ro', uri=True)\n"
        "\n"
        "    def read(self):\n"
        "        self._sqlite.execute('DELETE FROM manual_overrides WHERE 1 = 1')\n"
        "        self._sqlite.execute('DELETE FROM other.manual_overrides WHERE 1 = 1')\n",
        encoding="utf-8",
    )
    findings = scan_script(script, root=tmp_path)
    assert [
        (finding.table, finding.schema, finding.proof, finding.violation)
        for finding in findings
    ] == [
        ("manual_overrides", "", "readonly_connection", False),
        ("manual_overrides", "other", "", True),
    ]




def test_cli_writer_locks_are_anchored_to_real_canonical_api() -> None:
    from scripts.verify_no_dangerous_maintenance import scan_script

    root = Path(__file__).parents[2]
    scripts_dir = root / "scripts"
    for name in (
        "rebuild_share_capital.py",
        "repair_sse_circ_from_tencent.py",
        "revert_sse_circ.py",
    ):
        source = (scripts_dir / name).read_text(encoding="utf-8")
        assert "from app.core.storage.update_lock import" in source and "exclusive_update" in source
        assert (
            "require_formal_maintenance_paths" in source
            or "resolve_and_validate_paths" in source
        )
        assert "with exclusive_update(paths.duckdb_path):" in source
        assert "_no_lock" not in source
        findings = scan_script(scripts_dir / name, root=scripts_dir)
        assert findings and all(not finding.violation for finding in findings), [
            finding.describe() for finding in findings
        ]
        target = next(
            finding for finding in findings
            if finding.table == "stock_meta" and finding.op == "update"
            and finding.function == "main"
        )
        assert target.has_lock and target.requires_lock
        assert "exclusive_update(paths.duckdb_path)" in target.evidence
        assert "confirm_destructive" in target.evidence

    cleanup = (scripts_dir / "_clean_overrides.py").read_text(encoding="utf-8")
    assert "from app.core.storage.update_lock import exclusive_update" in cleanup
    assert "lock_factory = exclusive_update" in cleanup
    history = (
        scripts_dir / "repair_insurance_contract_liabilities_history.py"
    ).read_text(encoding="utf-8")
    assert "exclusive_update(lock_path) if lock_path is not None else _no_lock()" in history
