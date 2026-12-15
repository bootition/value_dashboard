"""Task-178 regression: default dry-run, confirmation and single-writer guards.

Covers the two maintenance scripts that main scanner found unguarded:
  - scripts/rebuild_share_capital.py
  - scripts/repair_sse_circ_from_tencent.py

All source/HTTP dependencies are mocked; database work only touches the
isolated pytest temp database asserted to be outside the repository. The
default paths are proven behaviourally: no write transaction/schema-init/lock
is allowed to run, while explicit --yes must confirm, take the writer lock,
run any schema init inside that lock, and execute the original parameterized
SQL shape.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage import duckdb_store as duckdb_store_module  # noqa: E402
from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import DatabasePathSet, VdEnv, canonicalize_path  # noqa: E402
from scripts import _maintenance_safety  # noqa: E402
from scripts import rebuild_share_capital as rebuild  # noqa: E402
from scripts import repair_sse_circ_from_tencent as repair  # noqa: E402
from scripts.verify_no_dangerous_maintenance import scan_script  # noqa: E402


class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code
        self.encoding = "utf-8"


class _NoWriteStore:
    """Read-only facade used to prove default mode never calls a write path."""

    def __init__(self, inner: DuckDBStore) -> None:
        self._inner = inner

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        return self._inner.read_query(sql, params)

    def __getattr__(self, name: str) -> Any:
        if name in {"transaction", "write_connection", "write_query", "execute_script"}:
            raise AssertionError(f"write path {name!r} must not run in default dry-run")
        return getattr(self._inner, name)

    def transaction(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("transaction() must not run in default dry-run")

    def write_connection(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("write_connection() must not run in default dry-run")

    def write_query(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("write_query() must not run in default dry-run")

    def execute_script(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("execute_script() must not run in default dry-run")


class _RecordingConnection:
    def __init__(self, raw: Any, events: list[tuple[Any, ...]], lock_path: Path) -> None:
        self._raw = raw
        self._events = events
        self._lock_path = lock_path

    def execute(self, sql: str, params: Any = None) -> Any:
        self._events.append(("execute", sql, params, self._lock_path.exists()))
        if params is None:
            return self._raw.execute(sql)
        return self._raw.execute(sql, params)

    def executemany(self, sql: str, params: Any) -> Any:
        self._events.append(("executemany", sql, params, self._lock_path.exists()))
        return self._raw.executemany(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _RecordingStore:
    """Wrap a real temp DuckDBStore: record SQL and whether the lock file is held."""

    def __init__(self, inner: DuckDBStore, events: list[tuple[Any, ...]], lock_path: Path) -> None:
        self._inner = inner
        self._events = events
        self._lock_path = lock_path

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        self._events.append(("read_query", sql))
        return self._inner.read_query(sql, params)

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_path.exists()))
        with self._inner.transaction(*args, **kwargs) as connection:
            yield _RecordingConnection(connection, self._events, self._lock_path)
        self._events.append(("transaction_exit", self._lock_path.exists()))


def _assert_isolated_temp(paths: DatabasePathSet) -> Path:
    root = canonicalize_path(paths.duckdb_path.parent)
    assert paths.env is VdEnv.TEST
    assert root == canonicalize_path(paths.run_root)
    assert root.is_dir()
    project = canonicalize_path(PROJECT_ROOT)
    assert root != project and project not in root.parents, f"refusing non-temp root: {root}"
    assert paths.duckdb_path.name == "valuedashboard.duckdb"
    return root


def _lock_path(paths: DatabasePathSet) -> Path:
    return paths.duckdb_path.parent / ".value-dashboard.update.lock"


def _read_backup_parquet(
    store: DuckDBStore, path: Path, columns: str, order: str,
) -> list[dict[str, Any]]:
    quoted = path.as_posix().replace("'", "''")
    return store.read_query(
        f"SELECT {columns} FROM read_parquet('{quoted}') ORDER BY {order}"
    )


@pytest.fixture
def isolated_backup_project(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    database_paths: DatabasePathSet,
) -> Path:
    """Redirect only backup_tables' output root; DB paths and locks stay temp.

    Every database/run root is asserted outside the repository BEFORE
    ``_maintenance_safety.PROJECT_ROOT`` is redirected.  That global only picks
    the backup destination; the real temp database and the real canonical
    writer lock are untouched.
    """
    official_root = canonicalize_path(PROJECT_ROOT)
    for candidate in (
        database_paths.duckdb_path,
        database_paths.sqlite_path,
        database_paths.run_root,
    ):
        resolved = canonicalize_path(candidate)
        assert resolved != official_root and official_root not in resolved.parents, (
            f"database path escaped the isolated temp root: {resolved}"
        )
    _assert_isolated_temp(database_paths)
    assert canonicalize_path(_maintenance_safety.PROJECT_ROOT) == official_root, (
        "backup PROJECT_ROOT was already redirected before this fixture ran"
    )
    project = tmp_path / "backup-project-root"
    project.mkdir(parents=True, exist_ok=True)
    resolved_project = canonicalize_path(project)
    assert resolved_project != official_root and official_root not in resolved_project.parents, (
        f"backup project root must not be the repository: {resolved_project}"
    )
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", project)
    return project


def _block_external_sources(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """Force any accidental real network/akshare access to fail loudly."""

    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("real external HTTP is forbidden in this regression")

    monkeypatch.setattr(module.requests, "get", _forbidden)
    monkeypatch.setitem(sys.modules, "akshare", None)


def _repair_quote_text(code: str, close: float, total_mkt: float, circ_mkt: float) -> str:
    values = [""] * 46
    values[1] = f"测试{code}"
    values[3] = f"{close}"
    values[44] = f"{total_mkt}"
    values[45] = f"{circ_mkt}"
    return f'v_sh{code}="{"~".join(values)}";'


def _repair_quotes(codes: tuple[str, ...]) -> str:
    lines = {
        "600001": _repair_quote_text("600001", 10.0, 100.0, 80.0),
        "600002": _repair_quote_text("600002", 5.0, 25.0, 20.0),
    }
    return "".join(lines[code] for code in codes)


def _install_repair_http(
    monkeypatch: pytest.MonkeyPatch,
    *extra: Any,
) -> list[str]:
    urls: list[str] = []

    def fake_get(url: str, **kwargs: Any) -> Any:
        urls.append(url)
        assert kwargs.get("headers") == repair.HEADERS
        assert kwargs.get("timeout") == 15
        symbols = url.removeprefix(repair.URL).split(",")
        codes = tuple(symbol.removeprefix("sh") for symbol in symbols)
        if extra:
            return extra[0](codes)
        return _FakeResponse(_repair_quotes(codes), 200)

    monkeypatch.setattr(repair.requests, "get", fake_get)
    monkeypatch.setitem(sys.modules, "akshare", None)
    return urls


def _seed_repair_rows(duck: DuckDBStore) -> None:
    with duck.write_connection() as connection:
        connection.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, is_listed, total_shares, circ_shares) "
            "VALUES (?, ?, ?, TRUE, ?, ?)",
            [
                ("600001", "上交所一", "SSE", 900000000, None),
                ("600002", "上交所二", "SSE", 0, 0),
                ("000001", "深交所一", "SZSE", 100, None),
            ],
        )


@pytest.fixture
def repair_env(monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet) -> DatabasePathSet:
    _assert_isolated_temp(database_paths)
    monkeypatch.setattr(repair, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(repair.time, "sleep", lambda _seconds: None)
    return database_paths


def _repair_no_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        repair, "DuckDBStore", lambda paths: _NoWriteStore(DuckDBStore(paths=paths)),
    )

    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("schema init / backup / writer lock must not run in default dry-run")

    monkeypatch.setattr(repair, "backup_tables", _forbidden)
    monkeypatch.setattr(repair, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(repair, "exclusive_update", _forbidden)


def _quote_json(output: str) -> dict[str, Any]:
    lines = [line for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.lstrip().startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON report in output: {output!r}")


def _seed_rebuild_rows(duck: DuckDBStore, rows: list[tuple[str, str, str]]) -> None:
    with duck.write_connection() as connection:
        connection.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, is_listed) "
            "VALUES (?, ?, ?, TRUE)",
            rows,
        )


def _rebuild_tencent_quotes() -> dict[str, dict[str, Any]]:
    return {
        "600001": {"total": 100000000, "circ": 80000000, "name": "测试股份", "quote_time": "20261215150000", "price": 10.0},
        "000001": {"total": 500000000, "circ": 400000000, "name": "深市测试", "quote_time": "20261215150000", "price": 20.0},
    }


def _setup_rebuild_env(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet,
) -> Path:
    root = _assert_isolated_temp(database_paths)
    monkeypatch.setenv("VD_ENV", "test")
    monkeypatch.setenv("VD_TEST_RUN_ROOT", str(root))
    monkeypatch.setenv("VD_DUCKDB_PATH", str(database_paths.duckdb_path))
    monkeypatch.setenv("VD_SQLITE_PATH", str(database_paths.sqlite_path))
    monkeypatch.setattr(rebuild.time, "sleep", lambda _seconds: None)
    return root


def _install_rebuild_sources(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    quotes = _rebuild_tencent_quotes()

    def fake_tencent(codes: list[str]):
        calls.append(tuple(codes))
        return ({code: quotes[code] for code in codes if code in quotes}, "tencent-raw")

    monkeypatch.setattr(rebuild, "fetch_tencent", fake_tencent)
    monkeypatch.setattr(
        rebuild, "fetch_szse_official",
        lambda: ({"000001": {"total": 500000000, "circ": 400000000, "as_of": None}}, "szse-raw"),
    )
    monkeypatch.setattr(rebuild, "fetch_bse_official", lambda: ({}, "bse-raw"))

    def _sina_forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Sina fallback must not be needed with complete mocked quotes")

    monkeypatch.setattr(rebuild, "fetch_sina_structure", _sina_forbidden)
    monkeypatch.setitem(sys.modules, "akshare", None)
    return calls


def _rebuild_no_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rebuild, "DuckDBStore", lambda paths: _NoWriteStore(DuckDBStore(paths=paths)),
    )

    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("schema init / backup / writer lock must not run in default dry-run")

    monkeypatch.setattr(rebuild, "backup_tables", _forbidden)
    monkeypatch.setattr(rebuild, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(rebuild, "exclusive_update", _forbidden)


# ─── static / scanner recognition ───────────────────────────────────────────
@pytest.mark.parametrize(
    ("module", "script_name"),
    [
        (rebuild, "rebuild_share_capital.py"),
        (repair, "repair_sse_circ_from_tencent.py"),
    ],
)
def test_cli_yes_flag_and_canonical_guards_are_structural(module: Any, script_name: str) -> None:
    path = SCRIPTS_DIR / script_name
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main_defs = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"]
    assert len(main_defs) == 1
    yes_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "--yes"
    ]
    assert len(yes_calls) == 1
    keywords = {kw.arg: kw.value for kw in yes_calls[0].keywords if kw.arg}
    assert isinstance(keywords.get("action"), ast.Constant) and keywords["action"].value == "store_true"
    assert isinstance(keywords.get("default"), ast.Constant) and keywords["default"].value is False
    imports = {
        item.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        and node.module == "scripts._maintenance_safety" for item in node.names
    }
    assert "confirm_destructive" in imports
    guard_tests = [
        node.test for node in main_defs[0].body if isinstance(node, ast.If)
    ]
    assert any(
        isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and isinstance(test.operand, ast.Attribute)
        and test.operand.attr == "yes"
        for test in guard_tests
    ), "main must carry an explicit `if not args.yes` dry-run guard"
    assert any(
        isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and isinstance(test.operand, ast.Call)
        and isinstance(test.operand.func, ast.Name)
        and test.operand.func.id == "confirm_destructive"
        for test in guard_tests
    ), "main must carry the canonical confirm_destructive gate"
    lock_withs = [
        node for node in ast.walk(main_defs[0])
        if isinstance(node, ast.With)
        and any(
            isinstance(item.context_expr, ast.Call)
            and isinstance(item.context_expr.func, ast.Name)
            and item.context_expr.func.id == "exclusive_update"
            and item.context_expr.args
            and isinstance(item.context_expr.args[0], ast.Attribute)
            and item.context_expr.args[0].attr == "duckdb_path"
            for item in node.items
        )
    ]
    assert len(lock_withs) == 1, "exactly one exclusive_update(paths.duckdb_path) must cover writes"
    assert "no_lock" not in path.read_text(encoding="utf-8")
    locked_call_names = {
        node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
        for stmt in lock_withs[0].body for node in ast.walk(stmt) if isinstance(node, ast.Call)
    }
    assert "init_duckdb_schema" in locked_call_names, "schema init must be inside the writer lock"
    findings = scan_script(path, root=SCRIPTS_DIR)
    assert all(not finding.violation for finding in findings), [f.describe() for f in findings]
    stock_meta_findings = [f for f in findings if f.table == "stock_meta" and f.op == "update"]
    assert stock_meta_findings and all(f.has_guard for f in stock_meta_findings), (
        "main scanner must structurally recognize both guards as authorizing the UPDATE"
    )


@pytest.mark.parametrize("script_name", ["rebuild_share_capital.py", "repair_sse_circ_from_tencent.py"])
def test_removing_confirmation_and_lock_makes_scanner_flag_script(tmp_path: Path, script_name: str) -> None:
    source = (SCRIPTS_DIR / script_name).read_text(encoding="utf-8")
    mutilated = source.replace("if not args.yes:", "if False:")
    mutilated = mutilated.replace("if not confirm_destructive(args.yes):", "if False:")
    mutilated = mutilated.replace(
        "with exclusive_update(paths.duckdb_path):", "with contextlib.nullcontext():",
    )
    assert mutilated != source
    target = tmp_path / script_name
    target.write_text(mutilated, encoding="utf-8")
    findings = scan_script(target, root=tmp_path)
    assert any(f.table == "stock_meta" and f.violation for f in findings), (
        "removing the canonical confirmation + lock guards must make the scanner red"
    )


# ─── repair_sse_circ_from_tencent ───────────────────────────────────────────
def test_repair_default_dry_run_is_readonly_and_uses_real_readonly_connection(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    repair_env: DatabasePathSet,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_repair_rows(duckdb_store)
    _repair_no_write(monkeypatch)
    urls = _install_repair_http(monkeypatch)
    connect_calls: list[dict[str, Any]] = []
    original_connect = duckdb_store_module._store_connect

    def probe_store_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        connect_calls.append(dict(kwargs))
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(duckdb_store_module, "_store_connect", probe_store_connect)
    rc = repair.main([])
    output = capsys.readouterr().out
    report = _quote_json(output)
    assert rc == 0
    assert report["mode"] == "dry-run" and report["yes"] is False
    assert report["candidates"] == 2
    assert report["planned"] == 2
    assert report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert report["remaining_null_circ_before"] == 2
    assert report["status"] == "dry_run_ready"
    assert "no schema init" in report["reason"]
    assert urls == [f"{repair.URL}sh600001,sh600002"]
    assert connect_calls, "default dry-run must read candidates through the real store"
    assert all(call.get("read_only") is True for call in connect_calls), connect_calls
    before = {row["stock_code"]: row for row in duckdb_store.read_query(
        "SELECT stock_code, total_shares, circ_shares FROM stock_meta ORDER BY stock_code"
    )}
    assert before["600001"]["circ_shares"] is None
    assert before["600002"]["circ_shares"] == 0
    assert before["000001"]["total_shares"] == 100
    assert not _lock_path(database_paths).exists()
    assert not (database_paths.duckdb_path.parent / ".duckdb.write.lock").exists()


def test_repair_yes_false_plan_reports_only_source_derived_values(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    repair_env: DatabasePathSet,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_repair_rows(duckdb_store)
    _repair_no_write(monkeypatch)
    _install_repair_http(monkeypatch)
    rc = repair.main([])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 0
    assert report["mode"] == "dry-run"
    assert report["planned"] == report["candidates"] == 2
    assert report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert report["status"] == "dry_run_ready"
    assert report["batch_failures"] == []
    assert report["reason"]


def test_repair_explicit_yes_confirms_locks_inits_schema_and_uses_original_sql_shape(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    repair_env: DatabasePathSet,
    isolated_backup_project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_repair_rows(duckdb_store)
    _install_repair_http(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(database_paths)
    real_confirm = repair.confirm_destructive
    real_lock = repair.exclusive_update
    real_init = repair.init_duckdb_schema
    real_backup = repair.backup_tables
    real_store = repair.DuckDBStore
    backup_project = isolated_backup_project

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", yes))
        return real_confirm(yes)

    @contextlib.contextmanager
    def lock_spy(path: Path):
        assert path == database_paths.duckdb_path
        events.append(("lock_enter", lock_file.exists()))
        with real_lock(path):
            events.append(("lock_held", lock_file.exists()))
            yield
        events.append(("lock_exit", lock_file.exists()))

    def init_spy(duck: DuckDBStore) -> None:
        events.append(("init_schema", lock_file.exists()))
        real_init(duck)

    def backup_spy(duck: Any, tables: list[str], tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        result = real_backup(duck, tables, tag)
        events.append(("backup_done", lock_file.exists(), result))
        return result

    def store_factory(*, paths: DatabasePathSet) -> _RecordingStore:
        assert paths.duckdb_path == database_paths.duckdb_path
        return _RecordingStore(real_store(paths=paths), events, lock_file)

    monkeypatch.setattr(repair, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(repair, "exclusive_update", lock_spy)
    monkeypatch.setattr(repair, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(repair, "backup_tables", backup_spy)
    monkeypatch.setattr(repair, "DuckDBStore", store_factory)
    rc = repair.main(["--yes"])
    output = capsys.readouterr().out
    report = _quote_json(output)
    assert rc == 0
    assert report["mode"] == "write" and report["yes"] is True
    assert report["planned"] == 2 and report["written"] == 2
    assert report["status"] == "completed"
    assert report["remaining_null_circ"] == 0
    assert report["backup"]["executed"] is True
    assert report["backup"]["tables"] == ["stock_meta"]
    assert report["backup"]["tag"] == "repair-sse-circ"
    assert "[BACKUP] 受影响表已自动备份到:" in output
    assert report["backup"]["directory"] in output
    backup_events = [event for event in events if event[0] == "backup"]
    assert len(backup_events) == 1, events
    assert backup_events[0][1:] == (True, ["stock_meta"], "repair-sse-circ")
    backup_done_events = [event for event in events if event[0] == "backup_done"]
    assert len(backup_done_events) == 1 and backup_done_events[0][1] is True
    backup_dir = canonicalize_path(Path(report["backup"]["directory"]))
    assert backup_dir == canonicalize_path(Path(backup_done_events[0][2]))
    assert backup_dir.parent == canonicalize_path(backup_project / ".planning")
    assert canonicalize_path(backup_project) in backup_dir.parents
    repo_root = canonicalize_path(PROJECT_ROOT)
    assert backup_dir != repo_root and repo_root not in backup_dir.parents
    backup_parquet = backup_dir / "stock_meta.parquet"
    assert backup_parquet.is_file()
    assert _read_backup_parquet(
        duckdb_store, backup_parquet, "stock_code, total_shares, circ_shares", "stock_code",
    ) == [
        {"stock_code": "000001", "total_shares": 100, "circ_shares": None},
        {"stock_code": "600001", "total_shares": 900000000, "circ_shares": None},
        {"stock_code": "600002", "total_shares": 0, "circ_shares": 0},
    ]
    assert not lock_file.exists()
    update_events = [
        event for event in events
        if event[0] == "executemany" and event[1] == repair.UPDATE_SQL
    ]
    assert len(update_events) == 1, events
    _, sql, params, lock_held_at_write = update_events[0]
    assert lock_held_at_write is True
    assert sql.count("?") == 3 and "600001" not in sql and "600002" not in sql
    assert params == [
        (800000000, 1000000000, "600001"),
        (400000000, 500000000, "600002"),
    ]
    event_names = [event[0] for event in events]
    assert event_names.index("confirm") < event_names.index("lock_enter")
    init_index = event_names.index("init_schema")
    backup_index = event_names.index("backup")
    backup_done_index = event_names.index("backup_done")
    assert event_names.index("lock_held") < init_index < event_names.index("transaction_enter", init_index)
    assert init_index < backup_index < backup_done_index
    assert backup_done_index < event_names.index("transaction_enter", backup_index)
    assert events[init_index][1] is True
    assert events[backup_index][1] is True
    assert event_names.index("lock_exit") > max(
        index for index, name in enumerate(event_names) if name in {"execute", "executemany"}
    )
    after = {row["stock_code"]: row for row in duckdb_store.read_query(
        "SELECT stock_code, total_shares, circ_shares FROM stock_meta ORDER BY stock_code"
    )}
    assert after["600001"]["total_shares"] == 900000000
    assert after["600001"]["circ_shares"] == 800000000
    assert after["600002"]["total_shares"] == 500000000
    assert after["600002"]["circ_shares"] == 400000000
    assert after["000001"]["circ_shares"] is None


def test_repair_confirmation_gate_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    repair_env: DatabasePathSet,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_repair_rows(duckdb_store)
    _install_repair_http(monkeypatch)
    _repair_no_write(monkeypatch)
    monkeypatch.setattr(repair, "confirm_destructive", lambda yes: False)
    rc = repair.main(["--yes"])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 2
    assert report["status"] == "aborted_unconfirmed"
    assert report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert "not confirmed" in report["reason"]
    assert not _lock_path(database_paths).exists()
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM stock_meta WHERE circ_shares IS NULL")[0]["n"] == 2


def test_repair_fetch_failure_reports_incomplete_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    repair_env: DatabasePathSet,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_repair_rows(duckdb_store)
    _repair_no_write(monkeypatch)
    monkeypatch.setattr(repair.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network down")))
    for argv in ([], ["--yes"]):
        rc = repair.main(argv)
        report = _quote_json(capsys.readouterr().out)
        assert rc == 1
        assert report["status"] == "incomplete_fetch"
        assert report["written"] == 0
        assert report["backup"] == {"executed": False}
        assert report["failed_batches"] == 1
        assert "nothing written" in report["reason"]
        assert not _lock_path(database_paths).exists()
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM stock_meta WHERE circ_shares IS NULL")[0]["n"] == 2


def test_repair_lock_absence_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    repair_env: DatabasePathSet,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_repair_rows(duckdb_store)
    _install_repair_http(monkeypatch)
    monkeypatch.setattr(
        repair, "DuckDBStore", lambda paths: _NoWriteStore(DuckDBStore(paths=paths)),
    )
    monkeypatch.setattr(
        repair, "init_duckdb_schema",
        lambda duck: (_ for _ in ()).throw(AssertionError("schema init must not run while locked")),
    )
    lock_file = _lock_path(database_paths)
    lock_file.write_text(f"pid={os.getpid()}\ntime=1\n", encoding="ascii")
    try:
        rc = repair.main(["--yes"])
    finally:
        lock_file.unlink(missing_ok=True)
    report = _quote_json(capsys.readouterr().out)
    assert rc == 3
    assert report["status"] == "aborted_locked"
    assert report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert "another writer holds" in report["reason"]
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM stock_meta WHERE circ_shares IS NULL")[0]["n"] == 2


def test_repair_source_parser_is_preserved() -> None:
    text = _repair_quotes(("600001",))
    assert repair.parse_tencent_response(text) == {"600001": (1000000000, 800000000)}
    assert repair.URL == "http://qt.gtimg.cn/q="


# ─── rebuild_share_capital ──────────────────────────────────────────────────
def test_rebuild_default_dry_run_plans_without_database_writes(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_rebuild_env(monkeypatch, database_paths)
    _assert_isolated_temp(database_paths)
    _seed_rebuild_rows(duckdb_store, [
        ("600001", "测试股份", "SSE"),
        ("000001", "深市测试", "SZSE"),
    ])
    monkeypatch.setattr(
        rebuild, "fetch_tencent",
        lambda codes: ({
            code: _rebuild_tencent_quotes()[code] for code in codes if code in _rebuild_tencent_quotes()
        }, "tencent-raw"),
    )
    monkeypatch.setattr(
        rebuild, "fetch_szse_official",
        lambda: ({"000001": {"total": 500000000, "circ": 400000000, "as_of": None}}, "szse-raw"),
    )
    monkeypatch.setattr(rebuild, "fetch_bse_official", lambda: ({}, "bse-raw"))
    monkeypatch.setattr(
        rebuild, "fetch_sina_structure",
        lambda code: (_ for _ in ()).throw(AssertionError("unexpected sina fallback")),
    )
    monkeypatch.setitem(sys.modules, "akshare", None)
    monkeypatch.setattr(
        rebuild.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("real external HTTP is forbidden")),
    )
    _rebuild_no_write(monkeypatch)
    evidence = tmp_path / "evidence.json"
    rc = rebuild.main(["--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 0
    assert report["mode"] == "dry_run" and report["yes"] is False
    assert report["universe"] == 2
    assert report["planned"] == 2
    assert report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert report["status"] == "dry_run"
    assert report["fetch_failures"] == 0
    assert report["skipped"] == {}
    assert report["per_exchange"] == {
        "SZSE": {"planned": 1, "written": 0},
        "SSE": {"planned": 1, "written": 0},
    }
    assert {sample["stock_code"] for sample in report["samples"]} == {"000001", "600001"}
    assert "no schema init" in report["reason"]
    assert not _lock_path(database_paths).exists()
    assert not (database_paths.duckdb_path.parent / ".duckdb.write.lock").exists()
    assert duckdb_store.read_query(
        "SELECT stock_code, total_shares, circ_shares FROM stock_meta ORDER BY stock_code"
    ) == [
        {"stock_code": "000001", "total_shares": None, "circ_shares": None},
        {"stock_code": "600001", "total_shares": None, "circ_shares": None},
    ]
    assert capsys.readouterr().out == ""


def test_rebuild_confirmation_gate_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _setup_rebuild_env(monkeypatch, database_paths)
    _seed_rebuild_rows(duckdb_store, [("600001", "测试股份", "SSE")])
    _install_rebuild_sources(monkeypatch)
    _rebuild_no_write(monkeypatch)
    monkeypatch.setattr(rebuild, "confirm_destructive", lambda yes: False)
    evidence = tmp_path / "evidence-gate.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 2
    assert report["status"] == "aborted_unconfirmed"
    assert report["mode"] == "write" and report["yes"] is True
    assert report["planned"] == 1 and report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert "not confirmed" in report["reason"]
    assert not _lock_path(database_paths).exists()
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM stock_meta WHERE total_shares IS NULL")[0]["n"] == 1


def test_rebuild_explicit_yes_confirms_locks_inits_schema_and_publishes_lineage(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
    isolated_backup_project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_rebuild_env(monkeypatch, database_paths)
    _seed_rebuild_rows(duckdb_store, [
        ("600001", "测试股份", "SSE"),
        ("000001", "深市测试", "SZSE"),
    ])
    tencent_calls = _install_rebuild_sources(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(database_paths)
    real_confirm = rebuild.confirm_destructive
    real_lock = rebuild.exclusive_update
    real_init = rebuild.init_duckdb_schema
    real_backup = rebuild.backup_tables
    real_store = rebuild.DuckDBStore
    backup_project = isolated_backup_project

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", yes))
        return real_confirm(yes)

    @contextlib.contextmanager
    def lock_spy(path: Path):
        assert path == database_paths.duckdb_path
        events.append(("lock_enter", lock_file.exists()))
        with real_lock(path):
            events.append(("lock_held", lock_file.exists()))
            yield
        events.append(("lock_exit", lock_file.exists()))

    def init_spy(duck: DuckDBStore) -> None:
        events.append(("init_schema", lock_file.exists()))
        real_init(duck)

    def backup_spy(duck: Any, tables: list[str], tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        result = real_backup(duck, tables, tag)
        events.append(("backup_done", lock_file.exists(), result))
        return result

    def store_factory(*, paths: DatabasePathSet) -> _RecordingStore:
        assert paths.duckdb_path == database_paths.duckdb_path
        return _RecordingStore(real_store(paths=paths), events, lock_file)

    monkeypatch.setattr(rebuild, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(rebuild, "exclusive_update", lock_spy)
    monkeypatch.setattr(rebuild, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(rebuild, "backup_tables", backup_spy)
    monkeypatch.setattr(rebuild, "DuckDBStore", store_factory)
    evidence = tmp_path / "evidence-write.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    output = capsys.readouterr().out
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 0
    assert tencent_calls == [("000001", "600001")]
    assert report["mode"] == "write" and report["yes"] is True
    assert report["planned"] == 2 and report["written"] == 2
    assert report["status"] == "completed"
    assert report["fetch_failures"] == 0
    assert report["backup"]["executed"] is True
    assert report["backup"]["tables"] == ["stock_meta"]
    assert report["backup"]["tag"] == "rebuild-share-capital"
    assert "[BACKUP] 受影响表已自动备份到:" in output
    assert report["backup"]["directory"] in output
    backup_events = [event for event in events if event[0] == "backup"]
    assert len(backup_events) == 1, events
    assert backup_events[0][1:] == (True, ["stock_meta"], "rebuild-share-capital")
    backup_done_events = [event for event in events if event[0] == "backup_done"]
    assert len(backup_done_events) == 1 and backup_done_events[0][1] is True
    backup_dir = canonicalize_path(Path(report["backup"]["directory"]))
    assert backup_dir == canonicalize_path(Path(backup_done_events[0][2]))
    assert backup_dir.parent == canonicalize_path(backup_project / ".planning")
    assert canonicalize_path(backup_project) in backup_dir.parents
    repo_root = canonicalize_path(PROJECT_ROOT)
    assert backup_dir != repo_root and repo_root not in backup_dir.parents
    backup_parquet = backup_dir / "stock_meta.parquet"
    assert backup_parquet.is_file()
    assert _read_backup_parquet(
        duckdb_store, backup_parquet, "stock_code, total_shares, circ_shares", "stock_code",
    ) == [
        {"stock_code": "000001", "total_shares": None, "circ_shares": None},
        {"stock_code": "600001", "total_shares": None, "circ_shares": None},
    ]
    assert report["per_exchange"] == {
        "SZSE": {"planned": 1, "written": 1},
        "SSE": {"planned": 1, "written": 1},
    }
    assert report["post_verification"]["audit_rows_for_batch"] == 4
    assert report["post_verification"]["circ_exceeds_total_listed"] == 0
    assert not lock_file.exists()
    assert not (database_paths.duckdb_path.parent / ".duckdb.write.lock").exists()
    event_names = [event[0] for event in events]
    assert event_names.index("confirm") < event_names.index("lock_enter")
    init_index = event_names.index("init_schema")
    backup_index = event_names.index("backup")
    backup_done_index = event_names.index("backup_done")
    assert event_names.index("lock_held") < init_index < backup_index
    assert backup_index < backup_done_index < event_names.index("transaction_enter", backup_index)
    assert events[init_index][1] is True
    assert events[backup_index][1] is True
    target_events = [
        event for event in events
        if event[0] in {"execute", "executemany"}
        and isinstance(event[1], str)
        and (
            "UPDATE stock_meta SET total_shares = ?, circ_shares = ?, updated_at = now()" in event[1]
            or "INSERT INTO fetch_batch\n" in event[1]
            or "INSERT INTO raw_response_archive\n" in event[1]
            or "INSERT INTO source_audit\n" in event[1]
        )
    ]
    assert target_events, "target parameterized publication SQL must be captured"
    assert all(event[3] is True for event in target_events), target_events
    updates = [event for event in target_events if "UPDATE stock_meta SET total_shares" in event[1]]
    assert [event[2] for event in updates] == [
        [500000000, 400000000, "000001"],
        [100000000, 80000000, "600001"],
    ]
    fetch_batch = next(event for event in target_events if "INSERT INTO fetch_batch\n" in event[1])
    batch_params = fetch_batch[2]
    batch_id = report["batch_id"]
    raw_hash = report["raw_response_hash"]
    fetch_time = batch_params[4]
    assert batch_params == [
        batch_id, "share_capital", "tencent+exchange_lists", "rebuild_share_capital-1.0",
        fetch_time, raw_hash, 2, "approximate",
    ]
    expected_raw = b"tencent-raw\n===SZSE===\nszse-raw\n===BSE===\nbse-raw"
    assert raw_hash == hashlib.sha256(expected_raw).hexdigest()
    raw_event = next(event for event in target_events if "INSERT INTO raw_response_archive\n" in event[1])
    assert raw_event[2] == [
        raw_hash, "tencent+exchange_lists", fetch_time, expected_raw, "rebuild_share_capital-1.0",
    ]
    audit_events = [event for event in target_events if "INSERT INTO source_audit\n" in event[1]]
    assert len(audit_events) == 1
    audit_sql, audit_rows, audit_lock = audit_events[0][1], audit_events[0][2], audit_events[0][3]
    assert audit_lock is True
    assert audit_sql.count("?") == 11
    assert len(audit_rows) == 4 and all(len(row) == 11 for row in audit_rows)
    assert audit_rows == [
        ("000001", "total_shares", "2026-12-15", 500000000, "official_list+tencent", batch_id, fetch_time, raw_hash, "approximate", None, "rebuild_share_capital-1.0"),
        ("000001", "circ_shares", "2026-12-15", 400000000, "official_list+tencent", batch_id, fetch_time, raw_hash, "approximate", None, "rebuild_share_capital-1.0"),
        ("600001", "total_shares", "2026-12-15", 100000000, "tencent", batch_id, fetch_time, raw_hash, "approximate", None, "rebuild_share_capital-1.0"),
        ("600001", "circ_shares", "2026-12-15", 80000000, "tencent", batch_id, fetch_time, raw_hash, "approximate", None, "rebuild_share_capital-1.0"),
    ]
    after = {row["stock_code"]: row for row in duckdb_store.read_query(
        "SELECT stock_code, total_shares, circ_shares FROM stock_meta ORDER BY stock_code"
    )}
    assert after == {
        "000001": {"stock_code": "000001", "total_shares": 500000000, "circ_shares": 400000000},
        "600001": {"stock_code": "600001", "total_shares": 100000000, "circ_shares": 80000000},
    }
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM fetch_batch")[0]["n"] == 1
    archive = duckdb_store.read_query("SELECT raw_response_hash, payload FROM raw_response_archive")
    assert len(archive) == 1 and archive[0]["raw_response_hash"] == raw_hash
    assert bytes(archive[0]["payload"]) == expected_raw
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM source_audit")[0]["n"] == 4


def test_rebuild_no_validated_rows_reports_truthful_error_path(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_rebuild_env(monkeypatch, database_paths)
    _seed_rebuild_rows(duckdb_store, [("600001", "测试股份", "SSE")])
    monkeypatch.setattr(rebuild, "fetch_tencent", lambda codes: ({}, "tencent-raw"))
    monkeypatch.setattr(rebuild, "fetch_szse_official", lambda: ({}, "szse-raw"))
    monkeypatch.setattr(rebuild, "fetch_bse_official", lambda: ({}, "bse-raw"))
    monkeypatch.setattr(rebuild, "fetch_sina_structure", lambda code: None)
    _rebuild_no_write(monkeypatch)
    evidence = tmp_path / "evidence-none.json"
    rc = rebuild.main(["--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 1
    assert report["mode"] == "dry_run" and report["yes"] is False
    assert report["planned"] == 0 and report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert report["status"] == "no_validated_rows"
    assert "no validated rows; nothing written" in report["error"]
    assert str(database_paths.duckdb_path) in report["error"]
    assert str(evidence) in report["error"]
    assert not _lock_path(database_paths).exists()


def test_rebuild_official_source_failure_aborts_without_publication(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _setup_rebuild_env(monkeypatch, database_paths)
    _seed_rebuild_rows(duckdb_store, [("600001", "测试股份", "SSE")])
    monkeypatch.setattr(
        rebuild, "fetch_szse_official",
        lambda: (_ for _ in ()).throw(RuntimeError("szse list unavailable")),
    )
    monkeypatch.setattr(rebuild, "fetch_bse_official", lambda: ({}, "bse-raw"))
    _rebuild_no_write(monkeypatch)
    evidence = tmp_path / "evidence-source-fail.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 1
    assert report["mode"] == "write" and report["yes"] is True
    assert report["planned"] == 0 and report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert report["status"] == "aborted_source_fetch"
    assert "exchange official list fetch failed" in report["error"]
    assert "szse list unavailable" in report["error"]
    assert not _lock_path(database_paths).exists()
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM stock_meta WHERE total_shares IS NULL")[0]["n"] == 1


def test_rebuild_lock_absence_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _setup_rebuild_env(monkeypatch, database_paths)
    _seed_rebuild_rows(duckdb_store, [("600001", "测试股份", "SSE")])
    _install_rebuild_sources(monkeypatch)
    monkeypatch.setattr(
        rebuild, "DuckDBStore", lambda paths: _NoWriteStore(DuckDBStore(paths=paths)),
    )
    monkeypatch.setattr(
        rebuild, "init_duckdb_schema",
        lambda duck: (_ for _ in ()).throw(AssertionError("schema init must not run while locked")),
    )
    lock_file = _lock_path(database_paths)
    lock_file.write_text(f"pid={os.getpid()}\ntime=1\n", encoding="ascii")
    evidence = tmp_path / "evidence-locked.json"
    try:
        rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    finally:
        lock_file.unlink(missing_ok=True)
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 4
    assert report["status"] == "aborted_locked"
    assert report["written"] == 0
    assert report["backup"] == {"executed": False}
    assert "another writer holds" in report["reason"]
    assert duckdb_store.read_query("SELECT COUNT(*) AS n FROM stock_meta WHERE total_shares IS NULL")[0]["n"] == 1


def test_rebuild_tencent_source_parser_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    parts = [""] * 77
    parts[1] = "测试股份"
    parts[3] = "10.5"
    parts[30] = "20261215150000"
    parts[72] = "80000000"
    parts[73] = "100000000"
    text = f'v_sh600001="{"~".join(parts)}";'
    requested: list[str] = []

    def fake_get(url: str, *, headers: dict[str, str], timeout: int) -> _FakeResponse:
        requested.append(url)
        assert headers == rebuild.TENCENT_HEADERS and timeout == 30
        return _FakeResponse(text)

    monkeypatch.setattr(rebuild.requests, "get", fake_get)
    quotes, raw = rebuild.fetch_tencent(["600001"])
    assert requested == [f"{rebuild.TENCENT_URL}sh600001"]
    assert raw == text
    assert quotes == {
        "600001": {
            "total": 100000000, "circ": 80000000, "name": "测试股份",
            "quote_time": "20261215150000", "price": 10.5,
        }
    }
