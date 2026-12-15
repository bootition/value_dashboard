"""Task-180 regression: revert_sse_circ default plan, confirmation and writer-lock boundary.

The old 53-line script only had confirm_destructive + init_schema + backup + a
transaction. It had no exclusive_update (schema init and backup ran outside the
cross-process writer lock) and no CLI dry-run plan.

All database work touches only the isolated pytest temp DuckDB asserted outside
the repository. backup_tables is always a recording spy, never the real helper
that writes under PROJECT_ROOT/.planning. No real CLI, HTTP or E2E is run.
"""
from __future__ import annotations

import ast
import builtins
import contextlib
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
SCRIPT_PATH = SCRIPTS_DIR / "revert_sse_circ.py"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage import duckdb_store as duckdb_store_module  # noqa: E402
from app.core.storage.duckdb_store import DuckDBStore, DuckDBWriteLockError  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    DatabasePathSet,
    PathIsolationError,
    VdEnv,
    canonicalize_path,
    require_formal_maintenance_paths,
)
from app.core.storage.schema import init_duckdb_schema  # noqa: E402
from app.core.storage.update_lock import UpdateLockError, exclusive_update  # noqa: E402
from scripts import _maintenance_safety  # noqa: E402
from scripts import revert_sse_circ as revert  # noqa: E402
from scripts.verify_no_dangerous_maintenance import scan_script  # noqa: E402

EXPECTED_PREDICATE_NORM = (
    "exchange = 'SSE' AND is_listed IS TRUE AND circ_shares IS NOT NULL "
    "AND circ_shares > 0"
)
EXPECTED_UPDATE_NORM = (
    "UPDATE stock_meta SET circ_shares = NULL WHERE exchange = 'SSE' "
    "AND is_listed IS TRUE AND circ_shares IS NOT NULL AND circ_shares > 0"
)
EXPECTED_CANDIDATE_NORM = (
    "SELECT stock_code FROM stock_meta WHERE exchange = 'SSE' "
    "AND is_listed IS TRUE AND circ_shares IS NOT NULL AND circ_shares > 0 "
    "ORDER BY stock_code"
)

SEED_ROWS: tuple[tuple[str, str, str, bool, int | None, int | None], ...] = (
    ("600001", "上交所候选A", "SSE", True, 900_000_000, 800_000_000),
    ("600002", "上交所零值", "SSE", True, 0, 0),
    ("600003", "上交所候选B", "SSE", True, 0, 100_000_000),
    ("600004", "上交所无流通", "SSE", True, 123, None),
    ("600005", "上交所未上市", "SSE", False, 55, 66),
    ("000001", "深交所样本", "SZSE", True, 600_000_000, 500_000_000),
    ("830001", "北交所样本", "BSE", True, 300_000_000, 300_000_000),
    ("430001", "北交所零流通", "BSE", True, 10_000_000, 0),
)

ZERO_ROWS: tuple[tuple[str, str, str, bool, int | None, int | None], ...] = (
    ("600002", "上交所零值", "SSE", True, 0, 0),
    ("600005", "上交所未上市", "SSE", False, 55, 66),
    ("000001", "深交所样本", "SZSE", True, 600_000_000, 500_000_000),
)

EXPECTED_TEST_ROWS = ["600001", "600003"]
EXPECTED_ZERO_ROWS: list[str] = []


def _norm_sql(sql: str) -> str:
    return " ".join(sql.split())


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


def _write_lock_path(paths: DatabasePathSet) -> Path:
    return paths.duckdb_path.parent / ".duckdb.write.lock"


def _project_backup_dirs() -> list[Path]:
    planning = PROJECT_ROOT / ".planning"
    if not planning.is_dir():
        return []
    return sorted(planning.glob("maintenance-backup-revert-sse-circ-*"))


def _seed_rows(duck: DuckDBStore, rows: Any) -> None:
    with duck.write_connection() as connection:
        connection.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, is_listed, "
            "total_shares, circ_shares) VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )


def _rows_from_seed(rows: Any) -> list[dict[str, Any]]:
    return sorted(
        (
            {
                "stock_code": code,
                "exchange": exchange,
                "is_listed": is_listed,
                "total_shares": total_shares,
                "circ_shares": circ_shares,
            }
            for code, _name, exchange, is_listed, total_shares, circ_shares in rows
        ),
        key=lambda row: row["stock_code"],
    )


def _actual_rows(duck: DuckDBStore) -> list[dict[str, Any]]:
    return duck.read_query(
        "SELECT stock_code, exchange, is_listed, total_shares, circ_shares "
        "FROM stock_meta ORDER BY stock_code"
    )


def _expected_candidates(rows: list[dict[str, Any]]) -> list[str]:
    return sorted(
        row["stock_code"]
        for row in rows
        if row["exchange"] == "SSE"
        and row["is_listed"] is True
        and row["circ_shares"] is not None
        and row["circ_shares"] > 0
    )


def _expected_summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["is_listed"] is not True:
            continue
        bucket = buckets.setdefault(
            row["exchange"],
            {"exchange": row["exchange"], "listed": 0, "t": 0, "c": 0},
        )
        bucket["listed"] += 1
        bucket["t"] += int((row["total_shares"] or 0) > 0)
        bucket["c"] += int((row["circ_shares"] or 0) > 0)
    return [buckets[exchange] for exchange in sorted(buckets)]


def _expected_rows_after(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        updated = dict(row)
        if (
            row["exchange"] == "SSE"
            and row["is_listed"] is True
            and row["circ_shares"] is not None
            and row["circ_shares"] > 0
        ):
            updated["circ_shares"] = None
        result.append(updated)
    return result


def _parse_stdout(output: str) -> tuple[dict[str, Any], list[str]]:
    lines = [line for line in output.splitlines() if line.strip()]
    json_lines = [line for line in lines if line.lstrip().startswith("{")]
    assert len(json_lines) == 1, f"expected one JSON report line, got: {output!r}"
    return json.loads(json_lines[0]), lines


class _NoWriteStore:
    """Read-only facade proving default/pre-abort mode never opens a write path."""

    def __init__(self, inner: DuckDBStore) -> None:
        self._inner = inner

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        return self._inner.read_query(sql, params)

    def transaction(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("transaction() must not run before lock/confirm")

    def write_connection(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("write_connection() must not run before lock/confirm")

    def write_query(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("write_query() must not run before lock/confirm")

    def execute_script(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("execute_script() must not run before lock/confirm")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


_MISSING = object()


class _RecordingConnection:
    def __init__(self, raw: Any, events: list[tuple[Any, ...]], lock_path: Path) -> None:
        self._raw = raw
        self._events = events
        self._lock_path = lock_path

    def execute(self, sql: str, params: Any = _MISSING) -> Any:
        self._events.append(("execute", sql, params, self._lock_path.exists()))
        if params is _MISSING:
            return self._raw.execute(sql)
        return self._raw.execute(sql, params)

    def executemany(self, sql: str, params: Any = _MISSING) -> Any:
        self._events.append(("executemany", sql, params, self._lock_path.exists()))
        if params is _MISSING:
            return self._raw.executemany(sql)
        return self._raw.executemany(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _RecordingStore:
    """Wrap a real temp DuckDBStore and record SQL plus writer-lock state."""

    def __init__(self, inner: DuckDBStore, events: list[tuple[Any, ...]], lock_path: Path) -> None:
        self._inner = inner
        self._events = events
        self._lock_path = lock_path

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        self._events.append(("read_query", sql, self._lock_path.exists()))
        return self._inner.read_query(sql, params)

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_path.exists()))
        with self._inner.transaction(*args, **kwargs) as connection:
            yield _RecordingConnection(connection, self._events, self._lock_path)
        self._events.append(("transaction_exit", self._lock_path.exists()))


def _install_no_write_spies(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    monkeypatch.setattr(
        module, "DuckDBStore", lambda *, paths: _NoWriteStore(DuckDBStore(paths=paths)),
    )

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("write/lock/confirm must not run before the guard")

    monkeypatch.setattr(module, "init_duckdb_schema", forbidden)
    monkeypatch.setattr(module, "backup_tables", forbidden)
    monkeypatch.setattr(module, "exclusive_update", forbidden)
    monkeypatch.setattr(module, "confirm_destructive", forbidden)


def _install_write_spies(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    expected_paths: DatabasePathSet,
    events: list[tuple[Any, ...]],
    lock_file: Path,
    *,
    confirm_impl: Any = None,
    backup_hook: Any = None,
) -> None:
    real_lock = module.exclusive_update
    real_init = module.init_duckdb_schema
    real_store = module.DuckDBStore

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", yes, lock_file.exists()))
        if confirm_impl is None:
            return True
        return confirm_impl(yes)

    @contextlib.contextmanager
    def lock_spy(path: Path):
        assert path == expected_paths.duckdb_path
        events.append(("lock_enter", lock_file.exists()))
        with real_lock(path):
            events.append(("lock_held", lock_file.exists()))
            yield
        events.append(("lock_exit", lock_file.exists()))

    def init_spy(duck: Any) -> None:
        events.append(("init_schema", lock_file.exists()))
        real_init(duck)

    def backup_spy(duck: Any, tables: list[str], *, tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        if backup_hook is not None:
            backup_hook()
        return expected_paths.run_root / "fake-backup-revert-sse-circ"

    def store_factory(*, paths: DatabasePathSet) -> _RecordingStore:
        assert paths.duckdb_path == expected_paths.duckdb_path
        return _RecordingStore(real_store(paths=paths), events, lock_file)

    monkeypatch.setattr(module, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(module, "exclusive_update", lock_spy)
    monkeypatch.setattr(module, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(module, "backup_tables", backup_spy)
    monkeypatch.setattr(module, "DuckDBStore", store_factory)


WRITE_CALL_NAMES = frozenset({
    "exclusive_update",
    "init_duckdb_schema",
    "backup_tables",
    "transaction",
    "execute",
    "executemany",
    "write_connection",
    "write_query",
    "execute_script",
    "confirm_destructive",
})
FORBIDDEN_BYPASS_TOKENS = ("no_lock", "_no_lock", "nullcontext", "contextlib.suppress")
_HELPER_NAMES = frozenset({
    "confirm_destructive",
    "backup_tables",
    "exclusive_update",
    "init_duckdb_schema",
    "require_formal_maintenance_paths",
})


def _call_name(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _is_args_yes(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "yes"
        and isinstance(node.value, ast.Name)
        and node.value.id == "args"
    )


def _handler_names(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Tuple):
        names: set[str] = set()
        for element in node.elts:
            names |= _handler_names(element)
        return names
    return set()


def _module_constants(tree: ast.Module) -> dict[str, Any]:
    constants: dict[str, Any] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            with contextlib.suppress(TypeError, ValueError):
                constants[node.targets[0].id] = ast.literal_eval(node.value)
    return constants


def _structural_problems(source: str) -> list[str]:
    problems: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"syntax error: {error}"]
    lower = source.lower()
    for token in FORBIDDEN_BYPASS_TOKENS:
        if token in lower:
            problems.append(f"forbidden bypass token present: {token!r}")
    main_defs = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    ]
    if len(main_defs) != 1:
        return problems + ["expected exactly one main()"]
    main = main_defs[0]
    args_names = [argument.arg for argument in main.args.args]
    if "argv" not in args_names:
        problems.append("main must expose argv for isolated tests")
    else:
        position = args_names.index("argv")
        defaults = main.args.defaults
        offset = len(args_names) - len(defaults)
        if position < offset or not (
            isinstance(defaults[position - offset], ast.Constant)
            and defaults[position - offset].value is None
        ):
            problems.append("main(argv=...) default must be None")
    add_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == "add_argument"
    ]
    option_calls = [
        call for call in add_calls
        if call.args
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
        and call.args[0].value.startswith("-")
    ]
    if len(option_calls) != 1:
        problems.append(f"expected exactly one CLI option flag (--yes), got {len(option_calls)}")
    else:
        call = option_calls[0]
        keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
        if call.args[0].value != "--yes":
            problems.append("the only CLI flag must be --yes")
        if len(call.args) != 1 or isinstance(call.args[0], ast.Starred):
            problems.append("--yes must not use starred/extra positional arguments")
        if not (
            isinstance(keywords.get("action"), ast.Constant)
            and keywords["action"].value == "store_true"
        ):
            problems.append("--yes action must be literal store_true")
        if not (
            isinstance(keywords.get("default"), ast.Constant)
            and keywords["default"].value is False
        ):
            problems.append("--yes default must be literal False")
        if "dest" in keywords:
            problems.append("--yes must not rename dest")
    args_assigns = [
        statement for statement in main.body
        if isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and statement.targets[0].id == "args"
    ]
    if len(args_assigns) != 1:
        problems.append("expected exactly one args = parser.parse_args(argv) in main")
    else:
        value = args_assigns[0].value
        if not (
            isinstance(value, ast.Call)
            and _call_name(value) == "parse_args"
            and len(value.args) == 1
            and isinstance(value.args[0], ast.Name)
            and value.args[0].id == "argv"
            and not value.keywords
        ):
            problems.append("args must be bound directly from parser.parse_args(argv)")
    parse_calls = [
        node for node in ast.walk(main)
        if isinstance(node, ast.Call) and _call_name(node) in {"parse_args", "parse_known_args"}
    ]
    if len(parse_calls) != 1:
        problems.append("expected exactly one parse_args call in main")
    imported: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.asname is None:
                    imported.setdefault(node.module, set()).add(alias.name)
    required_imports = {
        "scripts._maintenance_safety": {"confirm_destructive", "backup_tables"},
        "app.core.storage.update_lock": {"exclusive_update", "UpdateLockError"},
        "app.core.storage.schema": {"init_duckdb_schema"},
        "app.core.storage.path_policy": {
            "require_formal_maintenance_paths", "PathIsolationError",
        },
        "app.core.storage.duckdb_store": {"DuckDBStore", "DuckDBWriteLockError"},
    }
    for module_name, names in required_imports.items():
        for name in sorted(names):
            if name not in imported.get(module_name, set()):
                problems.append(f"missing canonical import {module_name}.{name}")
    shadowed = {
        node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    } | {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for name in sorted(_HELPER_NAMES & shadowed):
        problems.append(f"canonical helper name shadowed by local definition: {name}")
    constants = _module_constants(tree)
    update_sql = constants.get("UPDATE_SQL")
    if not isinstance(update_sql, str) or _norm_sql(update_sql) != EXPECTED_UPDATE_NORM:
        problems.append("UPDATE_SQL must preserve the original literal SSE predicate")
    candidate_sql = constants.get("CANDIDATE_SQL")
    if not isinstance(candidate_sql, str) or _norm_sql(candidate_sql) != EXPECTED_CANDIDATE_NORM:
        problems.append("CANDIDATE_SQL must derive plan rows from the same SSE predicate")
    summary_sql = constants.get("SUMMARY_SQL")
    if not isinstance(summary_sql, str) or not all(
        token in summary_sql
        for token in ("exchange", "listed", "t", "c", "total_shares", "circ_shares", "is_listed IS TRUE")
    ):
        problems.append("SUMMARY_SQL must preserve the original exchange/listed/t/c summary")
    paths_assigns: list[ast.Assign] = []
    for node in ast.walk(main):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "paths":
                    paths_assigns.append(node)
    if len(paths_assigns) != 1:
        problems.append(f"expected exactly one paths assignment, got {len(paths_assigns)}")
    else:
        assignment = paths_assigns[0]
        value = assignment.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "require_formal_maintenance_paths"
            and not value.args
            and not value.keywords
        ):
            problems.append("paths must come from require_formal_maintenance_paths()")
        validated = False
        for statement in main.body:
            if (
                isinstance(statement, ast.Try)
                and assignment in statement.body
                and not statement.orelse
                and not statement.finalbody
                and len(statement.handlers) == 1
            ):
                handler = statement.handlers[0]
                if (
                    _handler_names(handler.type) == {"PathIsolationError"}
                    and any(isinstance(item, ast.Return) for item in handler.body)
                ):
                    validated = True
        if not validated:
            problems.append("paths assignment must sit under the canonical PathIsolationError handler")
    dry_guard = next(
        (
            statement for statement in main.body
            if isinstance(statement, ast.If)
            and isinstance(statement.test, ast.UnaryOp)
            and isinstance(statement.test.op, ast.Not)
            and _is_args_yes(statement.test.operand)
        ),
        None,
    )
    if dry_guard is None:
        problems.append("main is missing the dominating if not args.yes dry-run guard")
    elif dry_guard.orelse or not any(isinstance(item, ast.Return) for item in dry_guard.body):
        problems.append("dry-run guard must return before any write")
    confirm_gate = next(
        (
            statement for statement in main.body
            if isinstance(statement, ast.If)
            and isinstance(statement.test, ast.UnaryOp)
            and isinstance(statement.test.op, ast.Not)
            and isinstance(statement.test.operand, ast.Call)
            and isinstance(statement.test.operand.func, ast.Name)
            and statement.test.operand.func.id == "confirm_destructive"
        ),
        None,
    )
    if confirm_gate is None:
        problems.append("main is missing the canonical if not confirm_destructive(args.yes) gate")
    else:
        call = confirm_gate.test.operand
        if len(call.args) != 1 or call.keywords or not _is_args_yes(call.args[0]):
            problems.append("confirm_destructive must receive args.yes")
        if confirm_gate.orelse or not any(isinstance(item, ast.Return) for item in confirm_gate.body):
            problems.append("confirm gate must return before any write")
    lock_withs_by_id: dict[int, ast.With] = {}
    for node in ast.walk(main):
        if isinstance(node, ast.With):
            for item in node.items:
                expression = item.context_expr
                if (
                    isinstance(expression, ast.Call)
                    and isinstance(expression.func, ast.Name)
                    and expression.func.id == "exclusive_update"
                ):
                    lock_withs_by_id[id(node)] = node
    lock_withs = list(lock_withs_by_id.values())
    if len(lock_withs) != 1:
        problems.append(f"expected exactly one with exclusive_update, got {len(lock_withs)}")
    lock = lock_withs[0] if len(lock_withs) == 1 else None
    if lock is not None:
        lock_items = [
            item for item in lock.items
            if isinstance(item.context_expr, ast.Call)
            and _call_name(item.context_expr) == "exclusive_update"
        ]
        if len(lock.items) != 1 or len(lock_items) != 1:
            problems.append("exclusive_update must be the only context manager in its with")
        else:
            item = lock.items[0]
            call = item.context_expr
            if item.optional_vars is not None:
                problems.append("exclusive_update must not bind an alias")
            if (
                call.keywords
                or len(call.args) != 1
                or not (
                    isinstance(call.args[0], ast.Attribute)
                    and call.args[0].attr == "duckdb_path"
                    and isinstance(call.args[0].value, ast.Name)
                    and call.args[0].value.id == "paths"
                )
            ):
                problems.append("exclusive_update must receive exactly paths.duckdb_path")
        lock_stmt = next(
            (statement for statement in main.body if any(node is lock for node in ast.walk(statement))),
            None,
        )
        if lock_stmt is not None:
            if dry_guard is not None and main.body.index(dry_guard) >= main.body.index(lock_stmt):
                problems.append("dry-run guard must precede exclusive_update")
            if confirm_gate is not None and main.body.index(confirm_gate) >= main.body.index(lock_stmt):
                problems.append("confirm gate must precede exclusive_update")
            if dry_guard is not None and any(node is lock for node in ast.walk(dry_guard)):
                problems.append("exclusive_update must not be inside the dry-run guard")
            if confirm_gate is not None and any(node is lock for node in ast.walk(confirm_gate)):
                problems.append("exclusive_update must not be inside the confirm gate")
        init_calls = [
            node for node in ast.walk(lock)
            if isinstance(node, ast.Call) and _call_name(node) == "init_duckdb_schema"
        ]
        backup_calls = [
            node for node in ast.walk(lock)
            if isinstance(node, ast.Call) and _call_name(node) == "backup_tables"
        ]
        tx_withs = [
            node for node in ast.walk(lock)
            if isinstance(node, ast.With)
            and any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Attribute)
                and item.context_expr.func.attr == "transaction"
                for item in node.items
            )
        ]
        if len(init_calls) != 1:
            problems.append("init_duckdb_schema must run exactly once inside exclusive_update")
        elif not (
            len(init_calls[0].args) == 1
            and isinstance(init_calls[0].args[0], ast.Name)
            and init_calls[0].args[0].id == "duck"
            and not init_calls[0].keywords
        ):
            problems.append("init_duckdb_schema must receive duck")
        if len(backup_calls) != 1:
            problems.append("backup_tables must run exactly once inside exclusive_update")
        if len(tx_withs) != 1:
            problems.append("duck.transaction() must be entered once inside exclusive_update")

        def _lock_statement_index(predicate: Any) -> int | None:
            for index, statement in enumerate(lock.body):
                if any(predicate(node) for node in ast.walk(statement)):
                    return index
            return None

        init_index = _lock_statement_index(
            lambda node: isinstance(node, ast.Call) and _call_name(node) == "init_duckdb_schema"
        )
        backup_index = _lock_statement_index(
            lambda node: isinstance(node, ast.Call) and _call_name(node) == "backup_tables"
        )
        tx_index = _lock_statement_index(
            lambda node: isinstance(node, ast.With) and any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Attribute)
                and item.context_expr.func.attr == "transaction"
                for item in node.items
            )
        )
        if None in (init_index, backup_index, tx_index) or not (
            isinstance(init_index, int)
            and isinstance(backup_index, int)
            and isinstance(tx_index, int)
            and init_index < backup_index < tx_index
        ):
            problems.append("lock order must be init_duckdb_schema -> backup_tables -> transaction")
        if backup_calls:
            backup_call = backup_calls[0]
            tables = backup_call.args[1] if len(backup_call.args) >= 2 else None
            if not (
                len(backup_call.args) == 2
                and isinstance(backup_call.args[0], ast.Name)
                and backup_call.args[0].id == "duck"
                and isinstance(tables, ast.List)
                and len(tables.elts) == 1
                and isinstance(tables.elts[0], ast.Constant)
                and tables.elts[0].value == "stock_meta"
            ):
                problems.append("backup_tables must snapshot literal stock_meta before UPDATE")
            tag = next((keyword.value for keyword in backup_call.keywords if keyword.arg == "tag"), None)
            if not (isinstance(tag, ast.Constant) and tag.value == "revert-sse-circ"):
                problems.append("backup_tables tag must stay revert-sse-circ")
        if tx_withs:
            transaction_with = tx_withs[0]
            tx_call = next(
                item.context_expr for item in transaction_with.items
                if isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Attribute)
                and item.context_expr.func.attr == "transaction"
            )
            if not (
                isinstance(tx_call.func.value, ast.Name)
                and tx_call.func.value.id == "duck"
                and not tx_call.args
                and not tx_call.keywords
            ):
                problems.append("transaction must be duck.transaction()")
            executes = [
                node for node in ast.walk(transaction_with)
                if isinstance(node, ast.Call) and _call_name(node) in {"execute", "executemany"}
            ]
            if len(executes) != 1:
                problems.append("transaction must contain exactly one literal UPDATE execute")
            else:
                execute = executes[0]
                if not (
                    _call_name(execute) == "execute"
                    and len(execute.args) == 1
                    and not execute.keywords
                    and isinstance(execute.args[0], ast.Name)
                    and execute.args[0].id == "UPDATE_SQL"
                ):
                    problems.append("transaction must execute literal UPDATE_SQL without params")
    locked_nodes = {id(node) for node in ast.walk(lock)} if lock is not None else set()
    for call in ast.walk(main):
        if not isinstance(call, ast.Call) or _call_name(call) in {"", "confirm_destructive"}:
            continue
        if _call_name(call) in WRITE_CALL_NAMES and id(call) not in locked_nodes:
            problems.append(f"write call {_call_name(call)} runs outside exclusive_update")
    lock_try_handled = False
    for statement in main.body:
        if not isinstance(statement, ast.Try):
            continue
        handler_sets: list[set[str]] = []
        for handler in statement.handlers:
            names = _handler_names(handler.type)
            handler_sets.append(names)
            if not names or not (
                names <= {"PathIsolationError", "UpdateLockError", "DuckDBWriteLockError"}
            ):
                problems.append(f"handler catches unexpected exception type: {sorted(names) or ['bare']}")
            if not any(isinstance(item, (ast.Return, ast.Raise)) for item in handler.body):
                problems.append("exception handler must return or raise, not swallow")
            if names == {"PathIsolationError"} and not any(
                isinstance(item, ast.Return)
                and isinstance(item.value, ast.Constant)
                and item.value.value == 2
                for item in handler.body
            ):
                problems.append("PathIsolationError handler must return 2")
            if {"UpdateLockError", "DuckDBWriteLockError"} <= names and not any(
                isinstance(item, ast.Return)
                and isinstance(item.value, ast.Constant)
                and item.value.value == 3
                for item in handler.body
            ):
                problems.append("lock handler must return 3")
        if (
            lock is not None
            and any(node is lock for node in ast.walk(statement))
            and any({"UpdateLockError", "DuckDBWriteLockError"} <= names for names in handler_sets)
        ):
            lock_try_handled = True
    if lock is not None and not lock_try_handled:
        problems.append("exclusive_update block must handle UpdateLockError and DuckDBWriteLockError")
    entrypoints = [
        statement for statement in tree.body
        if isinstance(statement, ast.If)
        and isinstance(statement.test, ast.Compare)
        and isinstance(statement.test.left, ast.Name)
        and statement.test.left.id == "__name__"
        and len(statement.test.comparators) == 1
        and isinstance(statement.test.comparators[0], ast.Constant)
        and statement.test.comparators[0].value == "__main__"
    ]
    if len(entrypoints) != 1:
        problems.append("expected exactly one __main__ entrypoint")
    elif not any(isinstance(node, ast.Name) and node.id == "main" for node in ast.walk(entrypoints[0])):
        problems.append("__main__ entrypoint must call main()")
    return problems


def _mutations() -> dict[str, str]:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    lock_block = (
        '        with exclusive_update(paths.duckdb_path):\n'
        '            init_duckdb_schema(duck)\n'
        '            backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")\n'
        '            with duck.transaction() as conn:\n'
        '                conn.execute(UPDATE_SQL)'
    )
    assert lock_block in source
    mutations: dict[str, str] = {}

    def add(
        name: str,
        old: str,
        new: str,
        *,
        prefix: tuple[str, str] | None = None,
    ) -> None:
        assert old in source, f"mutation anchor missing: {name}"
        mutated = source.replace(old, new, 1)
        assert mutated != source, name
        if prefix is not None:
            assert prefix[0] in mutated, name
            mutated = mutated.replace(prefix[0], prefix[1], 1)
        mutations[name] = mutated

    add(
        "delete_lock",
        "with exclusive_update(paths.duckdb_path):",
        "with contextlib.nullcontext():",
        prefix=("import argparse\n", "import argparse\nimport contextlib\n"),
    )
    add(
        "move_schema_out",
        lock_block,
        '        init_duckdb_schema(duck)\n'
        '        with exclusive_update(paths.duckdb_path):\n'
        '            backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")\n'
        '            with duck.transaction() as conn:\n'
        '                conn.execute(UPDATE_SQL)',
    )
    add(
        "move_backup_out",
        lock_block,
        '        backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")\n'
        '        with exclusive_update(paths.duckdb_path):\n'
        '            init_duckdb_schema(duck)\n'
        '            with duck.transaction() as conn:\n'
        '                conn.execute(UPDATE_SQL)',
    )
    add(
        "move_transaction_out",
        lock_block,
        '        with exclusive_update(paths.duckdb_path):\n'
        '            init_duckdb_schema(duck)\n'
        '            backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")\n'
        '        with duck.transaction() as conn:\n'
        '            conn.execute(UPDATE_SQL)',
    )
    add(
        "no_lock_bypass",
        "with exclusive_update(paths.duckdb_path):",
        'with (\n'
        '            contextlib.nullcontext()\n'
        '            if os.environ.get("VD_REVERT_NO_LOCK") == "1"\n'
        '            else exclusive_update(paths.duckdb_path)\n'
        '        ):',
        prefix=("import argparse\n", "import argparse\nimport contextlib\nimport os\n"),
    )
    add(
        "store_false_default_true",
        'action="store_true", default=False',
        'action="store_false", default=True',
    )
    add(
        "default_true_only",
        'action="store_true", default=False',
        'action="store_true", default=True',
    )
    add("dead_dry_guard", "if not args.yes:", "if False:")
    add("dead_confirm_gate", "if not confirm_destructive(args.yes):", "if False:")
    yes_block = (
        '    parser.add_argument(\n'
        '        "--yes", action="store_true", default=False,\n'
        '        help="确认写库（缺省 = dry-run，只读预览不写库）",\n'
        '    )\n'
    )
    add("remove_yes_argument", yes_block, "")
    candidate_marker = "CANDIDATE_SQL = "
    marker_index = source.index(candidate_marker)
    candidate_part = source[marker_index:]
    candidate_predicate = "WHERE exchange = 'SSE'"
    assert candidate_predicate in candidate_part
    mutations["default_candidate_source_mismatch"] = (
        source[:marker_index]
        + candidate_part.replace(candidate_predicate, "WHERE exchange = 'SZSE'", 1)
    )
    add(
        "default_source_field_mismatch",
        '        "source": str(paths.duckdb_path),',
        '        "source": "unverified",',
    )
    add(
        "default_had_write_true",
        '        "had_write": False,',
        '        "had_write": True,',
    )
    add(
        "fabricate_candidate_count",
        '        "candidates": len(candidates),',
        '        "candidates": 99,',
    )
    add(
        "unbound_parser_args",
        "    args = parser.parse_args(argv)",
        "    args = None",
    )
    add(
        "wrong_lock_path",
        "with exclusive_update(paths.duckdb_path):",
        'with exclusive_update(Path("other.duckdb")):',
    )
    add(
        "alias_fake_lock",
        "from app.core.storage.update_lock import UpdateLockError, exclusive_update",
        "from app.core.storage.update_lock import UpdateLockError\n"
        "from contextlib import nullcontext as exclusive_update",
    )
    add(
        "plain_if_no_lock",
        "with exclusive_update(paths.duckdb_path):",
        "if True:",
    )
    return mutations


LOCK_MUTATIONS = (
    "delete_lock",
    "move_schema_out",
    "move_backup_out",
    "move_transaction_out",
    "no_lock_bypass",
)
DEFAULT_GUARD_MUTATIONS = (
    "dead_dry_guard",
    "store_false_default_true",
    "default_true_only",
    "remove_yes_argument",
)
WRITE_CONFIRM_MUTATIONS = ("dead_confirm_gate",)
SCANNER_MUTATIONS = (
    "unbound_parser_args",
    "wrong_lock_path",
    "alias_fake_lock",
    "plain_if_no_lock",
)
SOURCE_ONLY_MUTATIONS = (
    "default_source_field_mismatch",
    "default_had_write_true",
    "fabricate_candidate_count",
)
SOURCE_PROOF_MUTATIONS = ("default_candidate_source_mismatch", *SOURCE_ONLY_MUTATIONS)
STRUCTURAL_MUTATIONS = (
    *LOCK_MUTATIONS,
    *DEFAULT_GUARD_MUTATIONS,
    *WRITE_CONFIRM_MUTATIONS,
    *SCANNER_MUTATIONS,
    "default_candidate_source_mismatch",
)
MUTATION_NAMES = (*STRUCTURAL_MUTATIONS, *SOURCE_ONLY_MUTATIONS)
SCANNER_REJECTION_MUTATIONS = (
    "delete_lock",
    "plain_if_no_lock",
    "move_schema_out",
    "move_backup_out",
    "move_transaction_out",
    "store_false_default_true",
    "default_true_only",
    "dead_dry_guard",
    "dead_confirm_gate",
    "remove_yes_argument",
    "unbound_parser_args",
    "wrong_lock_path",
    "alias_fake_lock",
    "no_lock_bypass",
)


def _event_flag(event: tuple[Any, ...]) -> Any:
    if event[0] in {"execute", "executemany"}:
        return event[3] if len(event) > 3 else None
    return event[1] if len(event) > 1 else None


def _lock_sequence_problems(events: list[tuple[Any, ...]]) -> list[str]:
    problems: list[str] = []
    by_kind: dict[str, list[int]] = {}
    for index, event in enumerate(events):
        by_kind.setdefault(event[0], []).append(index)
    required_once = (
        "confirm",
        "lock_enter",
        "lock_held",
        "init_schema",
        "backup",
        "lock_exit",
    )
    for kind in required_once:
        count = len(by_kind.get(kind, []))
        if count != 1:
            problems.append(f"expected exactly one {kind} event, got {count}")
    target_executes = [
        index for index, event in enumerate(events)
        if event[0] == "execute"
        and len(event) > 1
        and isinstance(event[1], str)
        and _norm_sql(event[1]) == EXPECTED_UPDATE_NORM
    ]
    if len(target_executes) != 1:
        problems.append(f"expected exactly one target UPDATE execute, got {len(target_executes)}")
    if not by_kind.get("transaction_enter") or not by_kind.get("transaction_exit"):
        problems.append("target write must run inside a transaction")
    for event in events:
        if (
            event[0] in {"init_schema", "backup", "transaction_enter", "transaction_exit"}
            and event[1] is not True
        ):
            problems.append(f"{event[0]} ran without the writer lock held: {event!r}")
        if event[0] in {"execute", "executemany"} and event[3] is not True:
            problems.append(f"{event[0]} ran without the writer lock held: {event!r}")
    expected_flags = {
        "lock_enter": False,
        "lock_held": True,
        "lock_exit": False,
    }
    for kind, expected in expected_flags.items():
        indexes = by_kind.get(kind, [])
        if len(indexes) == 1 and _event_flag(events[indexes[0]]) is not expected:
            problems.append(f"{kind} lock flag must be {expected}: {events[indexes[0]]!r}")
    confirm_indexes = by_kind.get("confirm", [])
    if len(confirm_indexes) == 1 and events[confirm_indexes[0]][2] is not False:
        problems.append("confirm must run before the lock exists")
    if all(kind in by_kind and len(by_kind[kind]) == 1 for kind in required_once) and target_executes:
        target_index = target_executes[0]
        order = [
            by_kind["confirm"][0],
            by_kind["lock_enter"][0],
            by_kind["lock_held"][0],
            by_kind["init_schema"][0],
            by_kind["backup"][0],
            target_index,
            by_kind["lock_exit"][0],
        ]
        if order != sorted(order):
            problems.append(f"write sequence order violated: {order}")
        tx_enters = [index for index in by_kind.get("transaction_enter", []) if index < target_index]
        tx_exits = [index for index in by_kind.get("transaction_exit", []) if index > target_index]
        if not tx_enters or not tx_exits:
            problems.append(f"target UPDATE must sit inside a transaction: {target_index}")
        elif max(tx_enters) < by_kind["backup"][0] or min(tx_exits) > by_kind["lock_exit"][0]:
            problems.append("target transaction must start after backup and finish before lock exit")
    return problems


def _default_report_problems(
    report: dict[str, Any],
    *,
    paths: DatabasePathSet,
    candidates_expected: list[str],
    summary_expected: list[dict[str, Any]],
    output: str,
) -> list[str]:
    problems: list[str] = []
    if report.get("mode") != "dry-run":
        problems.append(f"mode must be dry-run, got {report.get('mode')!r}")
    if report.get("yes") is not False:
        problems.append(f"yes must be False, got {report.get('yes')!r}")
    if report.get("had_write") is not False:
        problems.append(f"had_write must be False, got {report.get('had_write')!r}")
    if report.get("target") != "stock_meta.circ_shares":
        problems.append(f"target mismatch: {report.get('target')!r}")
    if report.get("source") != str(paths.duckdb_path):
        problems.append(f"source must be the validated DB path: {report.get('source')!r}")
    if _norm_sql(str(report.get("predicate", ""))) != EXPECTED_PREDICATE_NORM:
        problems.append(f"predicate mismatch: {report.get('predicate')!r}")
    if report.get("candidates") != len(candidates_expected) or isinstance(report.get("candidates"), bool):
        problems.append(f"candidates mismatch: {report.get('candidates')!r}")
    if report.get("candidate_codes") != candidates_expected:
        problems.append(f"candidate_codes mismatch: {report.get('candidate_codes')!r}")
    if report.get("planned") != len(candidates_expected) or isinstance(report.get("planned"), bool):
        problems.append(f"planned mismatch: {report.get('planned')!r}")
    if report.get("written") != 0 or isinstance(report.get("written"), bool):
        problems.append(f"written must be 0, got {report.get('written')!r}")
    if report.get("exchange_summary_before") != summary_expected:
        problems.append(f"summary mismatch: {report.get('exchange_summary_before')!r}")
    expected_status = "dry_run_ready" if candidates_expected else "dry_run_no_candidates"
    if report.get("status") != expected_status:
        problems.append(f"status must be {expected_status!r}: {report.get('status')!r}")
    reason = str(report.get("reason", ""))
    if candidates_expected:
        for phrase in ("preview only", "no schema init", "backup", "writer lock", "database write"):
            if phrase not in reason:
                problems.append(f"dry-run reason missing {phrase!r}: {reason!r}")
    elif "nothing to write" not in reason:
        problems.append(f"empty dry-run reason must say nothing to write: {reason!r}")
    for row in summary_expected:
        expected_line = (
            f"[SUMMARY before] exchange={row['exchange']} listed={row['listed']} "
            f"t={row['t']} c={row['c']}"
        )
        if expected_line not in output:
            problems.append(f"missing readable per-exchange summary line: {expected_line!r}")
    return problems


def _load_mutant(source: str, tmp_path: Path, name: str) -> Any:
    path = tmp_path / "scripts" / f"{name}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    module = types.ModuleType(f"_revert_mutant_{name}")
    module.__file__ = str(path)
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


@pytest.fixture
def revert_env(monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet) -> DatabasePathSet:
    _assert_isolated_temp(database_paths)
    monkeypatch.setattr(revert, "require_formal_maintenance_paths", lambda: database_paths)
    return database_paths




@pytest.mark.parametrize("name", SCANNER_REJECTION_MUTATIONS)
def test_main_scanner_rejects_single_lock_flag_and_bypass_mutations(
    name: str,
    tmp_path: Path,
) -> None:
    source = _mutations()[name]
    target = tmp_path / "revert_sse_circ.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=tmp_path)
    violations = [finding for finding in findings if finding.violation]
    stock_meta = [finding for finding in findings if finding.table == "stock_meta"]
    assert violations, f"scanner must flag {name}: {[f.describe() for f in findings]}"
    assert stock_meta, f"scanner must keep a stock_meta finding for {name}"
    assert all(finding.violation for finding in stock_meta), [
        finding.describe() for finding in stock_meta
    ]

def test_structural_contract_preserves_literal_update_and_canonical_helpers() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert _structural_problems(source) == []
    assert _norm_sql(revert.UPDATE_SQL) == EXPECTED_UPDATE_NORM
    assert "?" not in revert.UPDATE_SQL
    assert "total_shares" not in revert.UPDATE_SQL
    assert _norm_sql(revert.CANDIDATE_SQL) == EXPECTED_CANDIDATE_NORM
    assert _norm_sql(revert.UPDATE_PREDICATE) == EXPECTED_PREDICATE_NORM
    assert "no_lock" not in source.lower()
    assert "nullcontext" not in source.lower()
    assert revert.confirm_destructive is _maintenance_safety.confirm_destructive
    assert revert.backup_tables is _maintenance_safety.backup_tables
    assert revert.exclusive_update is exclusive_update
    assert revert.init_duckdb_schema is init_duckdb_schema
    assert revert.require_formal_maintenance_paths is require_formal_maintenance_paths
    assert revert.PathIsolationError is PathIsolationError
    assert revert.UpdateLockError is UpdateLockError
    assert revert.DuckDBWriteLockError is DuckDBWriteLockError
    assert revert.DuckDBStore is DuckDBStore


def test_main_scanner_recognizes_guarded_stock_meta_update() -> None:
    findings = scan_script(SCRIPT_PATH, root=SCRIPTS_DIR)
    targets = [
        finding for finding in findings
        if finding.path.name == "revert_sse_circ.py"
        and finding.table == "stock_meta"
        and finding.op == "update"
    ]
    assert targets, [finding.describe() for finding in findings]
    assert all(not finding.violation for finding in findings), [
        finding.describe() for finding in findings
    ]
    assert all(finding.has_guard for finding in targets), [
        finding.describe() for finding in targets
    ]
    assert any("lock:dominates" in finding.evidence for finding in targets), [
        finding.describe() for finding in targets
    ]


def test_default_dry_run_reads_real_db_plan_and_never_writes(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(SEED_ROWS)
    expected_candidates = _expected_candidates(expected_rows)
    expected_summary = _expected_summary(expected_rows)
    assert expected_candidates == EXPECTED_TEST_ROWS
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    _install_no_write_spies(monkeypatch, revert)
    monkeypatch.setattr(
        builtins,
        "input",
        lambda *args: (_ for _ in ()).throw(AssertionError("dry-run must not prompt")),
    )
    connect_calls: list[dict[str, Any]] = []
    original_connect = duckdb_store_module._store_connect

    def probe_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        connect_calls.append(dict(kwargs))
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(duckdb_store_module, "_store_connect", probe_connect)
    rc = revert.main([])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert _default_report_problems(
        report,
        paths=paths,
        candidates_expected=expected_candidates,
        summary_expected=expected_summary,
        output=output,
    ) == []
    assert connect_calls, "dry-run must read through the real read-only connection path"
    assert all(call.get("read_only") is True for call in connect_calls), connect_calls
    assert _actual_rows(duckdb_store) == expected_rows
    assert not _lock_path(paths).exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_default_zero_candidates_reports_real_empty_plan_without_write(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(ZERO_ROWS)
    expected_candidates = _expected_candidates(expected_rows)
    expected_summary = _expected_summary(expected_rows)
    assert expected_candidates == EXPECTED_ZERO_ROWS
    _seed_rows(duckdb_store, ZERO_ROWS)
    backups_before = _project_backup_dirs()
    _install_no_write_spies(monkeypatch, revert)
    rc = revert.main([])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert _default_report_problems(
        report,
        paths=paths,
        candidates_expected=expected_candidates,
        summary_expected=expected_summary,
        output=output,
    ) == []
    assert report["candidate_codes"] == []
    assert _actual_rows(duckdb_store) == expected_rows
    assert not _lock_path(paths).exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_explicit_yes_with_no_candidates_writes_nothing_and_never_locks(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(ZERO_ROWS)
    _seed_rows(duckdb_store, ZERO_ROWS)
    backups_before = _project_backup_dirs()
    _install_no_write_spies(monkeypatch, revert)
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["had_write"] is False
    assert report["candidates"] == 0
    assert report["candidate_codes"] == []
    assert report["planned"] == 0
    assert report["written"] == 0
    assert report["status"] == "no_candidates"
    assert "nothing written" in report["reason"]
    assert _actual_rows(duckdb_store) == expected_rows
    assert not _lock_path(paths).exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_explicit_yes_confirms_locks_schema_backup_and_literal_update(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(SEED_ROWS)
    expected_summary = _expected_summary(expected_rows)
    expected_after_rows = _expected_rows_after(expected_rows)
    expected_after_summary = _expected_summary(expected_after_rows)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)
    _install_write_spies(
        monkeypatch,
        revert,
        paths,
        events,
        lock_file,
        confirm_impl=_maintenance_safety.confirm_destructive,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert _lock_sequence_problems(events) == [], events
    kinds = [event[0] for event in events]
    for kind in ("confirm", "lock_enter", "lock_held", "init_schema", "backup", "lock_exit"):
        assert kinds.count(kind) == 1, (kind, events)
    assert kinds.count("transaction_enter") >= 1, events
    assert kinds.count("transaction_exit") >= 1, events
    update_events = [
        event for event in events
        if event[0] == "execute"
        and len(event) > 1
        and isinstance(event[1], str)
        and _norm_sql(event[1]) == EXPECTED_UPDATE_NORM
    ]
    assert len(update_events) == 1, events
    target_index = next(
        index for index, event in enumerate(events) if event is update_events[0]
    )
    positions = [
        kinds.index("confirm"),
        kinds.index("lock_enter"),
        kinds.index("lock_held"),
        kinds.index("init_schema"),
        kinds.index("backup"),
        target_index,
        kinds.index("lock_exit"),
    ]
    assert positions == sorted(positions), events
    tx_enters = [
        index for index, event in enumerate(events)
        if event[0] == "transaction_enter" and index < target_index
    ]
    tx_exits = [
        index for index, event in enumerate(events)
        if event[0] == "transaction_exit" and index > target_index
    ]
    assert tx_enters and tx_exits, events
    assert max(tx_enters) < target_index < min(tx_exits)
    init_events = [event for event in events if event[0] == "init_schema"]
    backup_events = [event for event in events if event[0] == "backup"]
    assert init_events[0][1] is True
    assert backup_events[0][1] is True
    assert backup_events[0][2] == ["stock_meta"]
    assert backup_events[0][3] == "revert-sse-circ"
    _, sql, params, lock_held = update_events[0]
    assert sql == revert.UPDATE_SQL
    assert _norm_sql(sql) == EXPECTED_UPDATE_NORM
    assert params is _MISSING
    assert lock_held is True
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before
    assert _actual_rows(duckdb_store) == expected_after_rows
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["had_write"] is True
    assert report["target"] == "stock_meta.circ_shares"
    assert report["source"] == str(paths.duckdb_path)
    assert _norm_sql(report["predicate"]) == EXPECTED_PREDICATE_NORM
    assert report["candidates"] == len(EXPECTED_TEST_ROWS)
    assert report["candidate_codes"] == EXPECTED_TEST_ROWS
    assert report["planned"] == len(EXPECTED_TEST_ROWS)
    assert report["written"] == len(EXPECTED_TEST_ROWS)
    assert report["backup_tables"] == ["stock_meta"]
    assert report["backup_tag"] == "revert-sse-circ"
    assert report["exchange_summary_before"] == expected_summary
    assert report["exchange_summary_after"] == expected_after_summary
    assert report["status"] == "completed"
    assert "literal UPDATE committed in one transaction under exclusive_update" in report["reason"]
    assert "schema init and stock_meta backup" in report["reason"]
    for row in expected_after_summary:
        line = (
            f"[SUMMARY after] exchange={row['exchange']} listed={row['listed']} "
            f"t={row['t']} c={row['c']}"
        )
        assert line in output


def test_confirmation_false_aborts_without_lock_init_backup_or_write(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(SEED_ROWS)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    _install_no_write_spies(monkeypatch, revert)

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", yes))
        return False

    monkeypatch.setattr(revert, "confirm_destructive", confirm_spy)
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 2
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["had_write"] is False
    assert report["candidates"] == len(EXPECTED_TEST_ROWS)
    assert report["planned"] == len(EXPECTED_TEST_ROWS)
    assert report["written"] == 0
    assert report["status"] == "aborted_unconfirmed"
    assert "not confirmed" in report["reason"]
    assert events == [("confirm", True)]
    assert _actual_rows(duckdb_store) == expected_rows
    assert not _lock_path(paths).exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_interactive_eof_and_non_yes_rejection_fail_closed_via_canonical_helper(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(SEED_ROWS)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    real_confirm = _maintenance_safety.confirm_destructive
    assert revert.confirm_destructive is real_confirm

    def raise_eof(*args: Any, **kwargs: Any) -> str:
        raise EOFError

    monkeypatch.setattr(builtins, "input", raise_eof)
    assert real_confirm(False) is False
    monkeypatch.setattr(builtins, "input", lambda *args: "no")
    assert real_confirm(False) is False
    prompts: list[tuple[Any, ...]] = []
    monkeypatch.setattr(builtins, "input", lambda *args: prompts.append(args) or "yes")
    assert real_confirm(False) is True
    assert len(prompts) == 1
    monkeypatch.setattr(builtins, "input", raise_eof)
    assert real_confirm(True) is True
    capsys.readouterr()
    events: list[tuple[Any, ...]] = []

    def interactive_confirm(yes: bool) -> bool:
        events.append(("confirm", yes))
        return real_confirm(False)

    _install_no_write_spies(monkeypatch, revert)
    monkeypatch.setattr(revert, "confirm_destructive", interactive_confirm)
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 2
    assert report["status"] == "aborted_unconfirmed"
    assert report["written"] == 0
    assert report["had_write"] is False
    assert "not confirmed" in report["reason"]
    assert events == [("confirm", True)]
    assert _actual_rows(duckdb_store) == expected_rows
    assert not _lock_path(paths).exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_invalid_path_fails_closed_before_store_lock_or_write(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    expected_rows = _rows_from_seed(SEED_ROWS)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    monkeypatch.setenv("VD_ENV", "test")
    monkeypatch.setenv("VD_TEST_RUN_ROOT", str(database_paths.run_root))
    monkeypatch.setenv("VD_DUCKDB_PATH", str(database_paths.duckdb_path))
    monkeypatch.setenv("VD_SQLITE_PATH", str(database_paths.sqlite_path))
    _install_no_write_spies(monkeypatch, revert)
    for argv in ([], ["--yes"]):
        rc = revert.main(argv)
        out, err = capsys.readouterr()
        assert rc == 2
        assert out == ""
        assert "path validation failed" in err
    assert _actual_rows(duckdb_store) == expected_rows
    assert not _lock_path(database_paths).exists()
    assert not _write_lock_path(database_paths).exists()
    assert _project_backup_dirs() == backups_before


def test_lock_conflict_fails_closed_without_init_backup_or_update(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(SEED_ROWS)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", yes))
        return True

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("lock conflict must not reach init, backup or write")

    monkeypatch.setattr(revert, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(
        revert, "DuckDBStore", lambda *, paths: _NoWriteStore(DuckDBStore(paths=paths)),
    )
    monkeypatch.setattr(revert, "init_duckdb_schema", forbidden)
    monkeypatch.setattr(revert, "backup_tables", forbidden)
    lock_file = _lock_path(paths)
    lock_file.write_text(f"pid={os.getpid()}\ntime=1\n", encoding="ascii")
    try:
        rc = revert.main(["--yes"])
        assert lock_file.exists(), "failed acquisition must leave a live lock intact"
    finally:
        lock_file.unlink(missing_ok=True)
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 3
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["had_write"] is False
    assert report["written"] == 0
    assert report["status"] == "aborted_locked"
    assert "another writer holds" in report["reason"]
    assert "nothing written" in report["reason"]
    assert events == [("confirm", True)]
    assert _actual_rows(duckdb_store) == expected_rows
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_unexpected_backup_failure_propagates_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(SEED_ROWS)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)

    def fail_backup() -> None:
        raise RuntimeError("backup disk full")

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file, backup_hook=fail_backup,
    )
    with pytest.raises(RuntimeError, match="backup disk full"):
        revert.main(["--yes"])
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert any(event[0] == "init_schema" and event[1] is True for event in events)
    assert any(event[0] == "backup" and event[1] is True for event in events)
    assert not any(
        event[0] in {"execute", "executemany"}
        and len(event) > 1
        and isinstance(event[1], str)
        and _norm_sql(event[1]) == EXPECTED_UPDATE_NORM
        for event in events
    )
    assert _actual_rows(duckdb_store) == expected_rows
    assert _project_backup_dirs() == backups_before


def test_mutation_catalog_matches_declared_groups() -> None:
    assert set(MUTATION_NAMES) == set(_mutations())
    assert set(STRUCTURAL_MUTATIONS) | set(SOURCE_ONLY_MUTATIONS) == set(MUTATION_NAMES)
    assert not (set(STRUCTURAL_MUTATIONS) & set(SOURCE_ONLY_MUTATIONS))
    assert set(SCANNER_REJECTION_MUTATIONS) <= set(MUTATION_NAMES)


@pytest.mark.parametrize("name", STRUCTURAL_MUTATIONS)
def test_each_structural_mutation_is_rejected_by_contract(name: str) -> None:
    source = _mutations()[name]
    problems = _structural_problems(source)
    assert problems, f"{name} was not rejected by the structural contract"


@pytest.mark.parametrize("name", LOCK_MUTATIONS)
def test_lock_boundary_mutations_are_rejected_by_runtime_sequence(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    paths = revert_env
    source = _mutations()[name]
    assert _structural_problems(source), f"{name} must be structurally rejected"
    module = _load_mutant(source, tmp_path, name)
    monkeypatch.setattr(module, "require_formal_maintenance_paths", lambda: paths)
    _seed_rows(duckdb_store, SEED_ROWS)
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)
    _install_write_spies(monkeypatch, module, paths, events, lock_file)
    if name == "no_lock_bypass":
        monkeypatch.setenv("VD_REVERT_NO_LOCK", "1")
    rc = module.main(["--yes"])
    assert rc == 0
    assert _lock_sequence_problems(events), f"{name} must violate lock-held sequence: {events}"
    assert not lock_file.exists()


@pytest.mark.parametrize("name", DEFAULT_GUARD_MUTATIONS)
def test_default_guard_mutations_are_rejected_by_no_write_behavior(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    paths = revert_env
    source = _mutations()[name]
    assert _structural_problems(source), f"{name} must be structurally rejected"
    module = _load_mutant(source, tmp_path, name)
    monkeypatch.setattr(module, "require_formal_maintenance_paths", lambda: paths)
    _seed_rows(duckdb_store, SEED_ROWS)
    _install_no_write_spies(monkeypatch, module)
    lock_file = _lock_path(paths)
    if name == "remove_yes_argument":
        with pytest.raises(SystemExit) as error:
            module.main(["--yes"])
        assert error.value.code == 2
        with pytest.raises(AttributeError):
            module.main([])
    else:
        with pytest.raises(AssertionError, match="must not run"):
            module.main([])
    assert not lock_file.exists()
    assert _actual_rows(duckdb_store) == _rows_from_seed(SEED_ROWS)


@pytest.mark.parametrize("name", WRITE_CONFIRM_MUTATIONS)
def test_dead_confirm_mutation_is_rejected_by_write_sequence(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    paths = revert_env
    source = _mutations()[name]
    assert _structural_problems(source), f"{name} must be structurally rejected"
    module = _load_mutant(source, tmp_path, name)
    monkeypatch.setattr(module, "require_formal_maintenance_paths", lambda: paths)
    _seed_rows(duckdb_store, SEED_ROWS)
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)
    _install_write_spies(monkeypatch, module, paths, events, lock_file)
    rc = module.main(["--yes"])
    assert rc == 0
    assert _lock_sequence_problems(events), f"{name} must miss the confirm gate: {events}"
    assert not any(event[0] == "confirm" for event in events)
    assert not lock_file.exists()


@pytest.mark.parametrize("name", SOURCE_PROOF_MUTATIONS)
def test_default_source_proof_mutations_are_rejected_by_report_contract(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    source = _mutations()[name]
    if name in STRUCTURAL_MUTATIONS:
        assert _structural_problems(source), f"{name} must be structurally rejected"
    module = _load_mutant(source, tmp_path, name)
    monkeypatch.setattr(module, "require_formal_maintenance_paths", lambda: paths)
    _seed_rows(duckdb_store, SEED_ROWS)
    _install_no_write_spies(monkeypatch, module)
    rc = module.main([])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    expected_rows = _rows_from_seed(SEED_ROWS)
    problems = _default_report_problems(
        report,
        paths=paths,
        candidates_expected=_expected_candidates(expected_rows),
        summary_expected=_expected_summary(expected_rows),
        output=output,
    )
    assert problems, f"{name} must fail the default source-proof contract: {report}"
    assert not _lock_path(paths).exists()
    assert _actual_rows(duckdb_store) == expected_rows
