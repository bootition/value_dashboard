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
EXPECTED_COUNT_NORM = (
    "SELECT COUNT(*) AS n FROM stock_meta WHERE exchange = 'SSE' "
    "AND is_listed IS TRUE AND circ_shares IS NOT NULL AND circ_shares > 0"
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

# Scenario with stock_meta.is_listed NULL rows: canonical schema init normalizes
# NULL -> TRUE, while the target stock_meta.circ_shares predicate stays 0.
S7_ROWS: tuple[tuple[str, str, str, bool | None, int | None, int | None], ...] = (
    ("600001", "上交所候选A", "SSE", True, 900_000_000, 800_000_000),
    ("600002", "上交所零值", "SSE", True, 0, 0),
    ("600003", "上交所候选B", "SSE", True, 0, 100_000_000),
    ("600005", "上交所未上市", "SSE", False, 55, 66),
    ("600007", "上交所未定上市零流通", "SSE", None, 700, 0),
    ("600008", "上交所未定上市无流通", "SSE", None, None, None),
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


def _rows_after_schema_init_listing(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expected rows after canonical init normalizes is_listed NULL -> TRUE."""
    return [
        {
            **row,
            "is_listed": True if row["is_listed"] is None else row["is_listed"],
        }
        for row in rows
    ]


def _listed_by_exchange(summary: list[dict[str, Any]]) -> dict[str, int]:
    return {str(row["exchange"]): int(row["listed"]) for row in summary}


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
    def __init__(
        self,
        raw: Any,
        events: list[tuple[Any, ...]],
        lock_path: Path,
        *,
        execute_hook: Any = None,
        sql_rewrite: Any = None,
    ) -> None:
        self._raw = raw
        self._events = events
        self._lock_path = lock_path
        self._execute_hook = execute_hook
        self._sql_rewrite = sql_rewrite

    def execute(self, sql: str, params: Any = _MISSING) -> Any:
        raw_sql = self._sql_rewrite(sql) if self._sql_rewrite is not None else sql
        self._events.append(("execute", sql, params, self._lock_path.exists()))
        result = (
            self._raw.execute(raw_sql)
            if params is _MISSING
            else self._raw.execute(raw_sql, params)
        )
        if self._execute_hook is not None:
            self._execute_hook(sql, params, self._lock_path.exists(), self._raw)
        return result

    def executemany(self, sql: str, params: Any = _MISSING) -> Any:
        self._events.append(("executemany", sql, params, self._lock_path.exists()))
        if params is _MISSING:
            return self._raw.executemany(sql)
        return self._raw.executemany(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _RecordingStore:
    """Wrap a real temp DuckDBStore and record SQL plus writer-lock state."""

    def __init__(
        self,
        inner: DuckDBStore,
        events: list[tuple[Any, ...]],
        lock_path: Path,
        *,
        execute_hook: Any = None,
        sql_rewrite: Any = None,
    ) -> None:
        self._inner = inner
        self._events = events
        self._lock_path = lock_path
        self._execute_hook = execute_hook
        self._sql_rewrite = sql_rewrite

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        self._events.append(("read_query", sql, self._lock_path.exists()))
        return self._inner.read_query(sql, params)

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_path.exists()))
        with self._inner.transaction(*args, **kwargs) as connection:
            yield _RecordingConnection(
                connection, self._events, self._lock_path,
                execute_hook=self._execute_hook, sql_rewrite=self._sql_rewrite,
            )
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
    execute_hook: Any = None,
    sql_rewrite: Any = None,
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
        return _RecordingStore(
            real_store(paths=paths), events, lock_file,
            execute_hook=execute_hook, sql_rewrite=sql_rewrite,
        )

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


def _const_expr(node: ast.AST, constants: dict[str, Any]) -> Any:
    """Resolve the bounded literal expressions used for shared SQL constants."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id, _MISSING)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_expr(node.left, constants)
        right = _const_expr(node.right, constants)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        return _MISSING
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                rendered = _const_expr(value.value, constants)
                if isinstance(rendered, str):
                    parts.append(rendered)
                else:
                    return _MISSING
            else:
                return _MISSING
        return "".join(parts)
    return _MISSING


def _module_constants(tree: ast.Module) -> dict[str, Any]:
    assignments: list[tuple[str, ast.expr]] = []
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            assignments.append((node.targets[0].id, node.value))
    constants: dict[str, Any] = {}
    for _ in range(6):
        changed = False
        for name, value in assignments:
            resolved = _const_expr(value, constants)
            if resolved is not _MISSING and constants.get(name, _MISSING) != resolved:
                constants[name] = resolved
                changed = True
        if not changed:
            break
    return constants


def _is_lock_gate_zero(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Name)
        and node.left.id == "lock_gate_candidates"
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Eq)
        and len(node.comparators) == 1
        and isinstance(node.comparators[0], ast.Constant)
        and node.comparators[0].value == 0
    )


def _is_after_count_nonzero_check(node: ast.AST) -> bool:
    if not (
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Name)
        and node.left.id == "after_count"
        and len(node.ops) == 1
        and len(node.comparators) == 1
        and isinstance(node.comparators[0], ast.Constant)
        and node.comparators[0].value == 0
    ):
        return False
    return isinstance(node.ops[0], (ast.Gt, ast.NotEq))


def _has_postcondition_raise(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Raise) and isinstance(child.exc, ast.Call):
            func = child.exc.func
            if isinstance(func, ast.Name) and func.id == "TargetPostconditionError":
                return True
    return False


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
    if "rowcount" in lower:
        problems.append("driver rowcount must not be used as the write count")
    if "no_target_mutation" in source:
        problems.append("no_target_mutation success branch must be deleted, not reworded")
    if not any(
        isinstance(node, ast.ClassDef) and node.name == "TargetPostconditionError"
        for node in tree.body
    ):
        problems.append("TargetPostconditionError must be defined at module level")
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
    update_predicate = constants.get("UPDATE_PREDICATE")
    if not isinstance(update_predicate, str) or _norm_sql(update_predicate) != EXPECTED_PREDICATE_NORM:
        problems.append("UPDATE_PREDICATE must stay the original SSE predicate")
    update_sql = constants.get("UPDATE_SQL")
    if not isinstance(update_sql, str) or _norm_sql(update_sql) != EXPECTED_UPDATE_NORM:
        problems.append("UPDATE_SQL must preserve the original literal SSE predicate")
    candidate_sql = constants.get("CANDIDATE_SQL")
    if not isinstance(candidate_sql, str) or _norm_sql(candidate_sql) != EXPECTED_CANDIDATE_NORM:
        problems.append("CANDIDATE_SQL must derive plan rows from the same SSE predicate")
    count_sql = constants.get("COUNT_SQL")
    if not isinstance(count_sql, str) or _norm_sql(count_sql) != EXPECTED_COUNT_NORM:
        problems.append("COUNT_SQL must count rows with the same SSE UPDATE predicate")
    summary_sql = constants.get("SUMMARY_SQL")
    if not isinstance(summary_sql, str) or not all(
        token in summary_sql
        for token in ("exchange", "listed", "t", "c", "total_shares", "circ_shares", "is_listed IS TRUE")
    ):
        problems.append("SUMMARY_SQL must preserve the original exchange/listed/t/c summary")
    schema_init_effects = constants.get("SCHEMA_INIT_EFFECTS")
    disclosure_tokens = (
        "DDL", "DML", "schema_migrations", "stock_meta.is_listed",
        "raw_response_archive_valid_hash", "raw_response_archive_partitions",
    )
    if not isinstance(schema_init_effects, str) or not all(
        token in schema_init_effects for token in disclosure_tokens
    ):
        problems.append(
            "SCHEMA_INIT_EFFECTS must disclose DDL/migration plus DML targets, "
            "including archive valid_hash/partitions registry tables"
        )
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

        if (
            not (init_calls and backup_calls and tx_withs)
            or init_calls[0].lineno >= backup_calls[0].lineno
            or backup_calls[0].lineno >= tx_withs[0].lineno
        ):
            problems.append("lock order must be init_duckdb_schema -> backup_tables -> transaction")
        gate_reads = [
            node for node in ast.walk(lock)
            if isinstance(node, ast.Call)
            and _call_name(node) == "read_query"
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "COUNT_SQL"
        ]
        if len(gate_reads) != 1:
            problems.append("lock body must gate backup/UPDATE with one read_query(COUNT_SQL)")
        elif backup_calls and gate_reads[0].lineno >= backup_calls[0].lineno:
            problems.append("lock-time COUNT_SQL gate must run before backup_tables")
        gate_if = next(
            (
                statement for statement in ast.walk(lock)
                if isinstance(statement, ast.If) and _is_lock_gate_zero(statement.test)
            ),
            None,
        )
        if gate_if is None:
            problems.append("lock body must branch on lock_gate_candidates == 0")
        else:
            body_ids = {id(node) for statement in gate_if.body for node in ast.walk(statement)}
            else_ids = {id(node) for statement in gate_if.orelse for node in ast.walk(statement)}
            if backup_calls and (
                id(backup_calls[0]) not in else_ids or id(backup_calls[0]) in body_ids
            ):
                problems.append("backup_tables must run only in the lock_gate_candidates != 0 branch")
            if tx_withs and (
                id(tx_withs[0]) not in else_ids or id(tx_withs[0]) in body_ids
            ):
                problems.append("transaction must run only in the lock_gate_candidates != 0 branch")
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
            update_executes = []
            count_executes = []
            for execute in executes:
                if not (
                    _call_name(execute) == "execute"
                    and len(execute.args) == 1
                    and not execute.keywords
                    and isinstance(execute.args[0], ast.Name)
                ):
                    problems.append("transaction contains an unexpected SQL execute/executemany")
                    continue
                if execute.args[0].id == "UPDATE_SQL":
                    update_executes.append(execute)
                elif execute.args[0].id == "COUNT_SQL":
                    count_executes.append(execute)
                else:
                    problems.append("transaction contains an unexpected SQL execute/executemany")
            if len(update_executes) != 1:
                problems.append("transaction must execute literal UPDATE_SQL exactly once without params")
            if len(count_executes) != 2:
                problems.append("transaction must execute literal COUNT_SQL twice (before and after UPDATE)")
            elif len(update_executes) == 1:
                update = update_executes[0]
                before_counts = [node for node in count_executes if node.lineno < update.lineno]
                after_counts = [node for node in count_executes if node.lineno > update.lineno]
                if len(before_counts) != 1 or len(after_counts) != 1:
                    problems.append("same-predicate COUNT_SQL must run once before and once after UPDATE_SQL")
                update_statement = next(
                    (
                        statement for statement in transaction_with.body
                        if any(node is update for node in ast.walk(statement))
                    ),
                    None,
                )
                if not (
                    isinstance(update_statement, ast.If)
                    and isinstance(update_statement.test, ast.Name)
                    and update_statement.test.id == "before_count"
                ):
                    problems.append("UPDATE_SQL must be guarded by if before_count")
            postcondition_guards = [
                statement for statement in transaction_with.body
                if isinstance(statement, ast.If)
                and _is_after_count_nonzero_check(statement.test)
                and _has_postcondition_raise(statement)
            ]
            if len(postcondition_guards) != 1:
                problems.append(
                    "write transaction must guard after_count>0 with one top-level "
                    "raise TargetPostconditionError"
                )
            else:
                guard = postcondition_guards[0]
                if update_executes and guard.lineno <= update_executes[0].lineno:
                    problems.append("after_count>0 postcondition guard must run after UPDATE_SQL")
                before_guard_counts = [
                    node for node in count_executes if node.lineno < guard.lineno
                ]
                if len(before_guard_counts) != 2:
                    problems.append(
                        "after_count>0 postcondition guard must run after both COUNT_SQL reads"
                    )
    single_name_assigns: dict[str, list[ast.Assign]] = {}
    for node in ast.walk(main):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            single_name_assigns.setdefault(node.targets[0].id, []).append(node)
    for name in ("before_count", "after_count"):
        assigns = single_name_assigns.get(name, [])
        if len(assigns) != 1:
            problems.append(f"{name} must be bound exactly once inside the write transaction")
        elif not any(
            isinstance(child, ast.Call)
            and _call_name(child) == "execute"
            and len(child.args) == 1
            and isinstance(child.args[0], ast.Name)
            and child.args[0].id == "COUNT_SQL"
            for child in ast.walk(assigns[0].value)
        ):
            problems.append(f"{name} must come from conn.execute(COUNT_SQL)")
    actual_assigns = single_name_assigns.get("actual_written", [])
    if len(actual_assigns) != 1 or not (
        isinstance(actual_assigns[0].value, ast.BinOp)
        and isinstance(actual_assigns[0].value.op, ast.Sub)
        and isinstance(actual_assigns[0].value.left, ast.Name)
        and actual_assigns[0].value.left.id == "before_count"
        and isinstance(actual_assigns[0].value.right, ast.Name)
        and actual_assigns[0].value.right.id == "after_count"
    ):
        problems.append("actual_written must be computed as before_count - after_count")
    from_actual_written = {"written": 0, "actual_written": 0}
    for node in ast.walk(main):
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
            continue
        target = node.targets[0]
        if not (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and target.value.id == "report"
            and isinstance(target.slice, ast.Constant)
            and target.slice.value in from_actual_written
        ):
            continue
        value = node.value
        if isinstance(value, ast.Name) and value.id == "actual_written":
            from_actual_written[target.slice.value] += 1
        elif not (
            isinstance(value, ast.Constant)
            and value.value == 0
            and not isinstance(value.value, bool)
        ):
            problems.append(
                f"report[{target.slice.value!r}] must come from actual_written (or literal 0 for no-op), "
                "never plan length or driver rowcount"
            )
    for key, count in from_actual_written.items():
        if count != 1:
            problems.append(f"report[{key!r}] must be assigned from actual_written exactly once")
    committed_true_binds = [
        node for node in ast.walk(main)
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "transaction_committed"
            and isinstance(node.value, ast.Constant)
            and node.value.value is True
        )
    ]
    committed_false_binds = [
        node for node in ast.walk(main)
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "transaction_committed"
            and isinstance(node.value, ast.Constant)
            and node.value.value is False
        )
    ]
    if not committed_false_binds:
        problems.append("transaction_committed must initialize False before the write")
    if lock is not None:
        if not any(any(node is bind for node in ast.walk(lock)) for bind in committed_true_binds):
            problems.append(
                "transaction_committed=True must be recorded inside exclusive_update after commit"
            )
        tx_withs_in_lock = [
            node for node in ast.walk(lock)
            if isinstance(node, ast.With)
            and any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Attribute)
                and item.context_expr.func.attr == "transaction"
                for item in node.items
            )
        ]
        if any(
            any(node is bind for node in ast.walk(tx_node))
            for tx_node in tx_withs_in_lock
            for bind in committed_true_binds
        ):
            problems.append("transaction_committed must not be set inside the transaction block")
    completed_status_assigns = [
        node for node in ast.walk(main)
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Subscript)
            and isinstance(node.targets[0].value, ast.Name)
            and node.targets[0].value.id == "report"
            and isinstance(node.targets[0].slice, ast.Constant)
            and node.targets[0].slice.value == "status"
            and isinstance(node.value, ast.Constant)
            and node.value.value == "completed"
        )
    ]
    if len(completed_status_assigns) != 1:
        problems.append("expected exactly one report status completed assignment")
    else:
        completed_guard = next(
            (
                statement for statement in main.body
                if isinstance(statement, ast.If)
                and any(node is completed_status_assigns[0] for node in ast.walk(statement))
            ),
            None,
        )
        if completed_guard is None:
            problems.append("completed status must be guarded by a top-level if in main")
        else:
            guard_names = {
                node.id for node in ast.walk(completed_guard.test) if isinstance(node, ast.Name)
            }
            has_zero_after = any(
                isinstance(node, ast.Compare)
                and isinstance(node.left, ast.Name)
                and node.left.id == "after_count"
                and len(node.ops) == 1
                and isinstance(node.ops[0], ast.Eq)
                and len(node.comparators) == 1
                and isinstance(node.comparators[0], ast.Constant)
                and node.comparators[0].value == 0
                for node in ast.walk(completed_guard.test)
            )
            if not (
                {"update_executed", "after_count", "transaction_committed"} <= guard_names
                and has_zero_after
            ):
                problems.append(
                    "completed status must require update_executed, after_count == 0 "
                    "and transaction_committed"
                )
    locked_nodes = {id(node) for node in ast.walk(lock)} if lock is not None else set()
    for call in ast.walk(main):
        if not isinstance(call, ast.Call) or _call_name(call) in {"", "confirm_destructive"}:
            continue
        if _call_name(call) in WRITE_CALL_NAMES and id(call) not in locked_nodes:
            problems.append(f"write call {_call_name(call)} runs outside exclusive_update")
    lock_try_handled = False
    lock_postcondition_handled = False
    postcondition_handlers: list[ast.ExceptHandler] = []
    for statement in main.body:
        if not isinstance(statement, ast.Try):
            continue
        handler_sets: list[set[str]] = []
        for handler in statement.handlers:
            names = _handler_names(handler.type)
            handler_sets.append(names)
            if not names or not (
                names <= {
                    "PathIsolationError", "UpdateLockError", "DuckDBWriteLockError",
                    "TargetPostconditionError",
                }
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
            if names == {"TargetPostconditionError"}:
                postcondition_handlers.append(handler)
        if (
            lock is not None
            and any(node is lock for node in ast.walk(statement))
            and any({"UpdateLockError", "DuckDBWriteLockError"} <= names for names in handler_sets)
        ):
            lock_try_handled = True
        if (
            lock is not None
            and any(node is lock for node in ast.walk(statement))
            and any(names == {"TargetPostconditionError"} for names in handler_sets)
        ):
            lock_postcondition_handled = True
    if lock is not None and not lock_try_handled:
        problems.append("exclusive_update block must handle UpdateLockError and DuckDBWriteLockError")
    if lock is not None and not lock_postcondition_handled:
        problems.append("exclusive_update block must handle TargetPostconditionError")
    if len(postcondition_handlers) != 1:
        problems.append(
            f"expected exactly one TargetPostconditionError handler, got {len(postcondition_handlers)}"
        )
    else:
        handler = postcondition_handlers[0]
        body = handler.body
        has_raise = any(isinstance(item, ast.Raise) for item in body)
        has_nonzero_return = any(
            isinstance(item, ast.Return)
            and isinstance(item.value, ast.Constant)
            and isinstance(item.value.value, int)
            and not isinstance(item.value.value, bool)
            and item.value.value != 0
            for item in body
        )
        if not (has_raise or has_nonzero_return):
            problems.append("postcondition failure handler must exit nonzero or raise")
        assigned: dict[str, list[ast.expr]] = {}
        for node in ast.walk(handler):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Subscript)
                and isinstance(node.targets[0].value, ast.Name)
                and node.targets[0].value.id == "report"
                and isinstance(node.targets[0].slice, ast.Constant)
            ):
                key = str(node.targets[0].slice.value)
                assigned.setdefault(key, []).append(node.value)

        def _is_error_attr(expr: ast.expr, attr: str) -> bool:
            return (
                isinstance(expr, ast.Attribute)
                and expr.attr == attr
                and isinstance(expr.value, ast.Name)
                and expr.value.id == "error"
            )

        def _only_constant(key: str, expected: Any) -> bool:
            values = assigned.get(key, [])
            if len(values) != 1 or not isinstance(values[0], ast.Constant):
                return False
            value = values[0].value
            if isinstance(expected, bool):
                return value is expected
            return value == expected and not isinstance(value, bool)

        if not _only_constant("status", "postcondition_failed"):
            problems.append("postcondition failure handler must report status postcondition_failed")
        if not _only_constant("exposure_phase", "rolled_back"):
            problems.append("postcondition failure handler must report exposure_phase rolled_back")
        if not _only_constant("committed", False):
            problems.append("postcondition failure handler must report committed=false")
        if not _only_constant("rolled_back", True):
            problems.append("postcondition failure handler must report rolled_back=true")
        for key in ("written", "actual_written"):
            values = assigned.get(key, [])
            if not (
                len(values) == 1
                and isinstance(values[0], ast.Constant)
                and values[0].value == 0
                and not isinstance(values[0].value, bool)
            ):
                problems.append(
                    f"postcondition failure handler must report committed {key}=0"
                )
        for key in ("target_update_ran", "target_update_attempted"):
            values = assigned.get(key, [])
            if not (len(values) == 1 and _is_error_attr(values[0], "attempted")):
                problems.append(
                    f"postcondition failure handler must set {key} from error.attempted, "
                    "never literal false"
                )
        for key in ("before_count", "after_count"):
            values = assigned.get(key, [])
            if not (len(values) == 1 and _is_error_attr(values[0], key)):
                problems.append(
                    f"postcondition failure handler must report {key} from error.{key}"
                )
        net_delta = assigned.get("net_delta", [])
        if not (
            len(net_delta) == 1
            and isinstance(net_delta[0], ast.BinOp)
            and isinstance(net_delta[0].op, ast.Sub)
            and _is_error_attr(net_delta[0].left, "before_count")
            and _is_error_attr(net_delta[0].right, "after_count")
        ):
            problems.append(
                "postcondition failure handler must report "
                "net_delta=error.before_count-error.after_count"
            )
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
    init_anchor = (
        '        with exclusive_update(paths.duckdb_path):\n'
        '            report["exchange_summary_before_init"] = _summary_rows(duck)\n'
        '            report["listed_flags_null_before_init"] = _null_listed_count(duck)\n'
        '            report["exposure_phase"] = "locked"\n'
        '            report["schema_init_started"] = True\n'
        '            init_duckdb_schema(duck)\n'
    )
    add(
        "move_schema_out",
        init_anchor,
        '        init_duckdb_schema(duck)\n'
        '        with exclusive_update(paths.duckdb_path):\n'
        '            report["exchange_summary_before_init"] = _summary_rows(duck)\n'
        '            report["listed_flags_null_before_init"] = _null_listed_count(duck)\n'
        '            report["exposure_phase"] = "locked"\n'
        '            report["schema_init_started"] = True\n',
    )
    backup_anchor = (
        '            else:\n'
        '                report["backup_started"] = True\n'
        '                backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")\n'
        '                report["backup_completed"] = True\n'
    )
    try_anchor = "    try:\n        with exclusive_update(paths.duckdb_path):"
    assert backup_anchor in source and try_anchor in source
    backup_out_inner = (
        '            else:\n'
        '                report["backup_started"] = True\n'
        '                report["backup_completed"] = True\n'
    )
    backup_out_prefix = (
        '    try:\n'
        '        backup_tables(duck, ["stock_meta"], tag="revert-sse-circ")\n'
        '        with exclusive_update(paths.duckdb_path):'
    )
    mutations["move_backup_out"] = source.replace(
        backup_anchor, backup_out_inner, 1
    ).replace(try_anchor, backup_out_prefix, 1)
    assert mutations["move_backup_out"] != source
    tx_start_marker = "                with duck.transaction() as conn:\n"
    tx_end_marker = "                    summary_after = _summary_rows_on_connection(conn)\n"
    tx_start = source.index(tx_start_marker)
    tx_end = source.index(tx_end_marker, tx_start) + len(tx_end_marker)
    tx_block = source[tx_start:tx_end]
    dedented_tx = "\n".join(
        line[8:] if line.startswith("        ") else line
        for line in tx_block.splitlines()
    )
    except_anchor = "    except (UpdateLockError, DuckDBWriteLockError) as error:\n"
    without_tx = source[:tx_start] + source[tx_end:]
    except_index = without_tx.index(except_anchor)
    mutations["move_transaction_out"] = (
        without_tx[:except_index]
        + dedented_tx
        + "\n"
        + without_tx[except_index:]
    )
    assert mutations["move_transaction_out"] != source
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
    candidate_shared = (
        '    "SELECT stock_code FROM stock_meta WHERE " + UPDATE_PREDICATE\n'
    )
    assert candidate_shared in candidate_part
    mutations["default_candidate_source_mismatch"] = (
        source[:marker_index]
        + candidate_part.replace(
            candidate_shared,
            "    \"SELECT stock_code FROM stock_meta WHERE exchange = 'SZSE' AND \"\n"
            "    \"is_listed IS TRUE AND circ_shares IS NOT NULL AND circ_shares > 0\"\n",
            1,
        )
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
    count_executes = [
        index for index, event in enumerate(events)
        if event[0] == "execute"
        and len(event) > 1
        and isinstance(event[1], str)
        and _norm_sql(event[1]) == EXPECTED_COUNT_NORM
    ]
    if len(count_executes) != 2:
        problems.append(f"expected two same-predicate COUNT executes before/after UPDATE, got {len(count_executes)}")
    elif target_executes:
        target_index = target_executes[0]
        if not (
            sum(index < target_index for index in count_executes) == 1
            and sum(index > target_index for index in count_executes) == 1
        ):
            problems.append("same-predicate COUNT_SQL must run once before and once after UPDATE")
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
        elif count_executes and not all(
            max(tx_enters) < index < min(tx_exits) for index in count_executes
        ):
            problems.append("same-predicate COUNT_SQL must run inside the target UPDATE transaction")
    return problems


def _events_with_sql(events: list[tuple[Any, ...]], expected_norm: str) -> list[tuple[Any, ...]]:
    return [
        event for event in events
        if event[0] == "execute"
        and len(event) > 1
        and isinstance(event[1], str)
        and _norm_sql(event[1]) == expected_norm
    ]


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
    assert report["target_column"] == "circ_shares"
    assert "circ_shares" in report["target_scope"]
    assert report["target_update_ran"] is True
    assert report["target_update_attempted"] is True
    assert report["before_count"] == len(EXPECTED_TEST_ROWS)
    assert report["after_count"] == 0
    assert report["net_delta"] == len(EXPECTED_TEST_ROWS)
    assert report["committed"] is True
    assert report["transaction_committed"] is True
    assert report["rolled_back"] is False
    assert report["schema_init_effects"] == revert.SCHEMA_INIT_EFFECTS
    assert "raw_response_archive_valid_hash" in report["reason"]
    assert "raw_response_archive_partitions" in report["reason"]
    assert report["listed_flags_null_before_init"] == 0
    assert report["listed_flags_null_after_init"] == 0
    assert report["schema_init_listing_flags_normalized"] == 0
    assert report["exchange_summary_before_init"] == expected_summary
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


def test_confirm_time_added_candidate_reports_locked_counts_and_real_written(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    preview_rows = _rows_from_seed(SEED_ROWS)
    preview_summary = _expected_summary(preview_rows)
    new_row = ("600006", "上交所新增候选", "SSE", True, 555_000_000, 555_000_000)
    lock_rows = sorted(
        [*preview_rows, _rows_from_seed((new_row,))[0]],
        key=lambda row: row["stock_code"],
    )
    lock_summary = _expected_summary(lock_rows)
    after_rows = _expected_rows_after(lock_rows)
    after_summary = _expected_summary(after_rows)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)
    added: list[bool] = []

    def add_candidate_before_lock(yes: bool) -> bool:
        assert yes is True
        assert not lock_file.exists()
        with exclusive_update(paths.duckdb_path):
            other = DuckDBStore(paths=paths)
            _seed_rows(other, (new_row,))
        added.append(True)
        return True

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file,
        confirm_impl=add_candidate_before_lock,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert added == [True]
    assert _lock_sequence_problems(events) == [], events
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["preview_planned"] == 2
    assert report["candidates"] == 2
    assert report["candidate_codes"] == EXPECTED_TEST_ROWS
    assert report["planned"] == 2
    assert report["lock_gate_candidates"] == 3
    assert report["locked_candidates"] == 3
    assert report["before_count"] == 3
    assert report["after_count"] == 0
    assert report["written"] == 3
    assert report["actual_written"] == 3
    assert report["written"] != report["preview_planned"]
    assert report["had_write"] is True
    assert report["status"] == "completed"
    assert report["exposure_phase"] == "committed"
    assert report["schema_init_started"] is True
    assert report["schema_init_ran"] is True
    assert report["backup_started"] is True
    assert report["backup_completed"] is True
    assert report["count_basis"] == (
        "same_predicate COUNT(*) before minus after inside one write transaction"
    )
    assert report["exchange_summary_before"] == preview_summary
    assert report["exchange_summary_at_lock"] == lock_summary
    assert report["exchange_summary_after"] == after_summary
    actual_rows = _actual_rows(duckdb_store)
    assert actual_rows == after_rows
    locked_before = {row["stock_code"]: row for row in lock_rows}
    cleared = [
        row["stock_code"] for row in actual_rows
        if locked_before[row["stock_code"]]["circ_shares"] is not None
        and row["circ_shares"] is None
    ]
    assert sorted(cleared) == ["600001", "600003", "600006"]
    assert [
        row["circ_shares"] for row in actual_rows if row["stock_code"] in set(cleared)
    ] == [None, None, None]
    assert len(cleared) == report["written"] == report["before_count"] - report["after_count"]
    by_code = {row["stock_code"]: row for row in actual_rows}
    assert by_code["000001"]["circ_shares"] == 500_000_000
    assert by_code["830001"]["circ_shares"] == 300_000_000
    assert by_code["600005"]["circ_shares"] == 66
    assert [by_code[code]["total_shares"] for code in ("600001", "600003", "600006")] == [
        900_000_000,
        0,
        555_000_000,
    ]
    update_events = _events_with_sql(events, EXPECTED_UPDATE_NORM)
    count_events = _events_with_sql(events, EXPECTED_COUNT_NORM)
    assert len(update_events) == 1 and update_events[0][3] is True
    assert len(count_events) == 2 and all(event[3] is True for event in count_events)
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_confirm_time_removed_targets_reports_explicit_lock_gate_noop(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    preview_rows = _rows_from_seed(SEED_ROWS)
    preview_summary = _expected_summary(preview_rows)
    rows_after_external_writer = _expected_rows_after(preview_rows)
    external_summary = _expected_summary(rows_after_external_writer)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)

    def remove_targets_before_lock(yes: bool) -> bool:
        assert yes is True
        assert not lock_file.exists()
        with exclusive_update(paths.duckdb_path):
            other = DuckDBStore(paths=paths)
            with other.write_connection() as conn:
                conn.execute(revert.UPDATE_SQL)
        return True

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file,
        confirm_impl=remove_targets_before_lock,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["preview_planned"] == 2
    assert report["candidates"] == 2
    assert report["candidate_codes"] == EXPECTED_TEST_ROWS
    assert report["planned"] == 2
    assert report["had_write"] is False
    assert report["written"] == 0
    assert report["actual_written"] == 0
    assert report["lock_gate_candidates"] == 0
    assert report["locked_candidates"] == 0
    assert report["before_count"] is None
    assert report["after_count"] is None
    assert report["status"] == "no_candidates_at_lock"
    assert report["exposure_phase"] == "lock_gate"
    assert report["schema_init_started"] is True
    assert report["schema_init_ran"] is True
    assert report["backup_started"] is False
    assert report["backup_completed"] is False
    assert report["exchange_summary_before"] == preview_summary
    assert report["exchange_summary_at_lock"] == external_summary
    assert report["exchange_summary_after"] == external_summary
    reason = str(report["reason"])
    assert "schema_init_ran=true" in reason
    assert "no backup" in reason
    assert "no target UPDATE" in reason
    assert "target stock_meta.circ_shares rows written=0" in reason
    assert "schema_init_listing_flags_normalized=0" in reason
    assert "no stock_meta data rows" not in reason
    assert "no target data rows were written" not in reason
    assert "DDL may have changed schema" not in reason
    assert "completed" not in reason.lower()
    assert report["target_column"] == "circ_shares"
    assert report["target_update_ran"] is False
    assert report["listed_flags_null_before_init"] == 0
    assert report["listed_flags_null_after_init"] == 0
    assert report["schema_init_listing_flags_normalized"] == 0
    assert report["exchange_summary_before_init"] == external_summary
    assert _actual_rows(duckdb_store) == rows_after_external_writer
    assert _events_with_sql(events, EXPECTED_UPDATE_NORM) == []
    assert _events_with_sql(events, EXPECTED_COUNT_NORM) == []
    assert not any(event[0] == "backup" for event in events)
    assert any(event[0] == "init_schema" and event[1] is True for event in events)
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_backup_failure_propagates_without_target_mutation_but_schema_init_ran(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    expected_rows = _rows_from_seed(SEED_ROWS)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    with duckdb_store.write_connection() as conn:
        conn.execute("DROP TABLE IF EXISTS schema_migrations")
    assert duckdb_store.read_query(
        "SELECT table_name FROM duckdb_tables() WHERE table_name = 'schema_migrations'"
    ) == []
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)

    def fail_backup() -> None:
        raise RuntimeError("backup disk full")

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file, backup_hook=fail_backup,
    )
    with pytest.raises(RuntimeError, match="backup disk full"):
        revert.main(["--yes"])
    output = capsys.readouterr().out
    assert [line for line in output.splitlines() if line.lstrip().startswith("{")] == []
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert any(event[0] == "init_schema" and event[1] is True for event in events)
    assert any(event[0] == "backup" and event[1] is True for event in events)
    assert _events_with_sql(events, EXPECTED_UPDATE_NORM) == []
    assert _actual_rows(duckdb_store) == expected_rows
    assert duckdb_store.read_query(
        "SELECT table_name FROM duckdb_tables() WHERE table_name = 'schema_migrations'"
    ) == [{"table_name": "schema_migrations"}]
    assert _project_backup_dirs() == backups_before


def test_transaction_failure_after_update_rolls_back_and_emits_no_report(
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
    lock_file = _lock_path(paths)

    def fail_after_target_update(sql: str, params: Any, lock_held: bool, _raw: Any) -> None:
        if _norm_sql(str(sql)) == EXPECTED_UPDATE_NORM:
            assert params is _MISSING
            assert lock_held is True
            raise RuntimeError("injected after-update failure")

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file, execute_hook=fail_after_target_update,
    )
    with pytest.raises(RuntimeError, match="injected after-update failure"):
        revert.main(["--yes"])
    output = capsys.readouterr().out
    assert [line for line in output.splitlines() if line.lstrip().startswith("{")] == []
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _actual_rows(duckdb_store) == expected_rows
    assert _project_backup_dirs() == backups_before
    assert any(event[0] == "backup" and event[1] is True for event in events)
    update_events = _events_with_sql(events, EXPECTED_UPDATE_NORM)
    count_events = _events_with_sql(events, EXPECTED_COUNT_NORM)
    assert len(update_events) == 1 and update_events[0][3] is True
    assert len(count_events) == 1 and count_events[0][3] is True


def test_write_transaction_zero_before_count_skips_update_after_gate(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    preview_rows = _rows_from_seed(SEED_ROWS)
    preview_summary = _expected_summary(preview_rows)
    rows_after_external_writer = _expected_rows_after(preview_rows)
    external_summary = _expected_summary(rows_after_external_writer)
    _seed_rows(duckdb_store, SEED_ROWS)
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)

    def remove_targets_during_backup() -> None:
        assert lock_file.exists(), "the script must hold the writer lock during backup"
        # Injected non-cooperating write: a compliant writer would wait on exclusive_update.
        other = DuckDBStore(paths=paths)
        with other.write_connection() as conn:
            conn.execute(revert.UPDATE_SQL)

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file, backup_hook=remove_targets_during_backup,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["preview_planned"] == 2
    assert report["lock_gate_candidates"] == 2
    assert report["locked_candidates"] == 0
    assert report["before_count"] == 0
    assert report["after_count"] == 0
    assert report["written"] == 0
    assert report["actual_written"] == 0
    assert report["had_write"] is False
    assert report["status"] == "no_candidates_at_write"
    assert report["exposure_phase"] == "write_transaction"
    assert report["schema_init_started"] is True
    assert report["schema_init_ran"] is True
    assert report["backup_started"] is True
    assert report["backup_completed"] is True
    assert report["exchange_summary_before"] == preview_summary
    assert report["exchange_summary_at_lock"] == preview_summary
    assert report["exchange_summary_after"] == external_summary
    reason = str(report["reason"])
    assert "lock candidate gate saw 2" in reason
    assert "stock_meta backup completed" in reason
    assert "target UPDATE was skipped" in reason
    assert "wrote 0 target stock_meta.circ_shares rows" in reason
    assert "schema_init_listing_flags_normalized=0" in reason
    assert "no stock_meta data rows" not in reason
    assert "literal UPDATE committed" not in reason
    assert report["target_update_ran"] is False
    assert report["target_update_attempted"] is False
    assert report["net_delta"] == 0
    assert report["committed"] is False
    assert report["transaction_committed"] is True
    assert report["rolled_back"] is False
    assert report["listed_flags_null_before_init"] == 0
    assert report["listed_flags_null_after_init"] == 0
    assert report["schema_init_listing_flags_normalized"] == 0
    assert report["exchange_summary_before_init"] == preview_summary
    assert _actual_rows(duckdb_store) == rows_after_external_writer
    assert _events_with_sql(events, EXPECTED_UPDATE_NORM) == []
    count_events = _events_with_sql(events, EXPECTED_COUNT_NORM)
    assert len(count_events) == 2 and all(event[3] is True for event in count_events)
    assert any(event[0] == "backup" and event[1] is True for event in events)
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_backup_write_lock_error_reports_true_schema_backup_progress(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    raw_rows = (*SEED_ROWS, ("600009", "上交所未定上市", "SSE", None, 700, None))
    expected_rows = _rows_after_schema_init_listing(_rows_from_seed(raw_rows))
    _seed_rows(duckdb_store, raw_rows)
    assert duckdb_store.read_query(
        "SELECT is_listed FROM stock_meta WHERE stock_code = '600009'"
    )[0]["is_listed"] is None
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)

    def lock_error_during_backup() -> None:
        raise DuckDBWriteLockError("injected write lock held")

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file, backup_hook=lock_error_during_backup,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 3
    assert report["status"] == "aborted_locked"
    assert report["exposure_phase"] == "lock_conflict"
    assert report["had_write"] is False
    assert report["written"] == 0
    assert report["actual_written"] == 0
    assert report["schema_init_started"] is True
    assert report["schema_init_ran"] is True
    assert report["backup_started"] is True
    assert report["backup_completed"] is False
    assert report["target_update_ran"] is False
    assert report["target_column"] == "circ_shares"
    assert report["listed_flags_null_before_init"] == 1
    assert report["listed_flags_null_after_init"] == 0
    assert report["schema_init_listing_flags_normalized"] == 1
    assert _listed_by_exchange(report["exchange_summary_at_lock"])["SSE"] == (
        _listed_by_exchange(report["exchange_summary_before_init"])["SSE"] + 1
    )
    reason = str(report["reason"])
    assert "another writer holds" in reason
    assert "target stock_meta.circ_shares UPDATE did not run" in reason
    assert "wrote 0 target circ_shares rows" in reason
    assert "schema_init_ran=true" in reason
    assert "schema_init_listing_flags_normalized=1" in reason
    assert "stock_meta backup did not complete" in reason
    assert "no target data rows were written" not in reason
    assert "no stock_meta data rows" not in reason
    assert "nothing written" not in reason
    assert _actual_rows(duckdb_store) == expected_rows
    assert _events_with_sql(events, EXPECTED_UPDATE_NORM) == []
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before

def test_single_field_update_with_other_missing_fields_reports_exact_count(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    rows = (
        ("610001", "单字段缺失A", "SSE", True, None, 100),
        ("610002", "单字段缺失B", "SSE", True, 0, 200),
        ("610003", "单字段缺失C", "SSE", True, None, None),
        ("610004", "单字段缺失D", "SSE", True, None, 0),
        ("610005", "单字段缺失E", "SZSE", True, None, 300),
        ("610006", "单字段缺失F", "SSE", False, None, 400),
    )
    expected_before = _rows_from_seed(rows)
    expected_candidates = _expected_candidates(expected_before)
    assert expected_candidates == ["610001", "610002"]
    expected_after = _expected_rows_after(expected_before)
    expected_before_summary = _expected_summary(expected_before)
    expected_after_summary = _expected_summary(expected_after)
    # A global "rows still missing any field" heuristic would be unchanged here:
    # candidate rows keep total_shares missing (NULL/0) after only circ_shares is cleared.
    missing_any_sql = (
        "SELECT COUNT(*) AS n FROM stock_meta WHERE exchange = 'SSE' "
        "AND is_listed IS TRUE AND (total_shares IS NULL OR total_shares = 0 "
        "OR circ_shares IS NULL OR circ_shares = 0)"
    )
    _seed_rows(duckdb_store, rows)
    remaining_before = int(duckdb_store.read_query(missing_any_sql)[0]["n"])
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)
    _install_write_spies(monkeypatch, revert, paths, events, lock_file)
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert report["preview_planned"] == 2
    assert report["candidate_codes"] == ["610001", "610002"]
    assert report["lock_gate_candidates"] == 2
    assert report["locked_candidates"] == 2
    assert report["before_count"] == 2
    assert report["after_count"] == 0
    assert report["written"] == 2
    assert report["actual_written"] == 2
    assert report["had_write"] is True
    assert report["status"] == "completed"
    assert report["exchange_summary_before"] == expected_before_summary
    assert report["exchange_summary_after"] == expected_after_summary
    actual_rows = _actual_rows(duckdb_store)
    assert actual_rows == expected_after
    remaining_after = int(duckdb_store.read_query(missing_any_sql)[0]["n"])
    assert remaining_before == remaining_after == 4
    assert report["written"] == report["before_count"] - report["after_count"]
    assert report["written"] != remaining_before - remaining_after
    by_code = {row["stock_code"]: row for row in actual_rows}
    assert by_code["610001"]["total_shares"] is None
    assert by_code["610001"]["circ_shares"] is None
    assert by_code["610002"]["total_shares"] == 0
    assert by_code["610002"]["circ_shares"] is None
    assert by_code["610005"]["circ_shares"] == 300
    assert by_code["610006"]["circ_shares"] == 400
    assert _lock_sequence_problems(events) == [], events
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_new_count_predicate_invariants_have_negative_counterexamples() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert _structural_problems(source) == []

    def mutated(old: str, new: str) -> str:
        assert old in source, old
        result = source.replace(old, new, 1)
        assert result != source
        return result

    cases = {
        "update_literal_predicate_drift": mutated(
            '                 AND circ_shares > 0"""',
            '                 AND circ_shares >= 0"""',
        ),
        "count_predicate_drift": mutated(
            'COUNT_SQL = "SELECT COUNT(*) AS n FROM stock_meta WHERE " + UPDATE_PREDICATE',
            '''COUNT_SQL = "SELECT COUNT(*) AS n FROM stock_meta WHERE exchange = 'SZSE' AND is_listed IS TRUE AND circ_shares IS NOT NULL AND circ_shares > 0"''',
        ),
        "candidate_predicate_drift": _mutations()["default_candidate_source_mismatch"],
        "written_from_plan_length": mutated(
            "    actual_written = before_count - after_count",
            '    actual_written = len(plan["candidates"])',
        ),
        "before_count_not_sql": mutated(
            "                    before_count = int(conn.execute(COUNT_SQL).fetchone()[0])",
            '                    before_count = len(plan["candidates"])',
        ),
        "gate_disabled": mutated(
            "            if lock_gate_candidates == 0:",
            "            if False:",
        ),
    }
    for name, candidate in cases.items():
        assert _structural_problems(candidate), f"{name} must fail the structural contract"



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
    if name == "default_candidate_source_mismatch":
        # F2: candidate literal drift is rejected at import before any store access.
        _seed_rows(duckdb_store, SEED_ROWS)
        expected_rows = _rows_from_seed(SEED_ROWS)
        connect_calls: list[dict[str, Any]] = []
        original_connect = duckdb_store_module._store_connect

        def probe_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
            connect_calls.append(dict(kwargs))
            return original_connect(database, *args, **kwargs)

        monkeypatch.setattr(duckdb_store_module, "_store_connect", probe_connect)
        with pytest.raises(ValueError, match="CANDIDATE_SQL predicate drifted"):
            _load_mutant(source, tmp_path, name)
        assert connect_calls == []
        monkeypatch.setattr(duckdb_store_module, "_store_connect", original_connect)
        assert not _lock_path(paths).exists()
        assert _actual_rows(duckdb_store) == expected_rows
        return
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


def test_shared_predicate_import_validation_rejects_candidate_count_update_drift_before_store_access(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")

    def mutated(old: str, new: str) -> str:
        assert old in source, old
        result = source.replace(old, new, 1)
        assert result != source
        return result

    cases = {
        "candidate_predicate_drift": (
            _mutations()["default_candidate_source_mismatch"],
            "CANDIDATE_SQL predicate drifted from UPDATE_PREDICATE",
        ),
        "count_predicate_drift": (
            mutated(
                'COUNT_SQL = "SELECT COUNT(*) AS n FROM stock_meta WHERE " + UPDATE_PREDICATE',
                '''COUNT_SQL = "SELECT COUNT(*) AS n FROM stock_meta WHERE exchange = 'SZSE' AND is_listed IS TRUE AND circ_shares IS NOT NULL AND circ_shares > 0"''',
            ),
            "COUNT_SQL predicate drifted from UPDATE_PREDICATE",
        ),
        "update_literal_predicate_drift": (
            mutated(
                '                 AND circ_shares > 0"""',
                '                 AND circ_shares >= 0"""',
            ),
            "UPDATE_SQL predicate drifted from UPDATE_PREDICATE",
        ),
        "update_predicate_drift_only": (
            mutated(
                "    \"exchange = 'SSE' AND is_listed IS TRUE AND circ_shares IS NOT NULL \"\n"
                "    \"AND circ_shares > 0\"",
                "    \"exchange = 'SZSE' AND is_listed IS TRUE AND circ_shares IS NOT NULL \"\n"
                "    \"AND circ_shares > 0\"",
            ),
            "UPDATE_SQL predicate drifted from UPDATE_PREDICATE",
        ),
    }
    connect_calls: list[dict[str, Any]] = []
    original_connect = duckdb_store_module._store_connect

    def probe_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        connect_calls.append(dict(kwargs))
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(duckdb_store_module, "_store_connect", probe_connect)
    for name, (drifted, message) in cases.items():
        assert _structural_problems(drifted), f"{name} must also fail the structural contract"
        with pytest.raises(ValueError, match=message):
            _load_mutant(drifted, tmp_path, name)
    assert connect_calls == []


def test_schema_init_normalizes_null_is_listed_while_target_circ_zero(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    preview_rows = _rows_from_seed(S7_ROWS)
    preview_summary = _expected_summary(preview_rows)
    rows_after_confirm = _expected_rows_after(preview_rows)
    before_init_summary = _expected_summary(rows_after_confirm)
    rows_after_init = _rows_after_schema_init_listing(rows_after_confirm)
    after_summary = _expected_summary(rows_after_init)
    assert _expected_candidates(preview_rows) == ["600001", "600003"]
    assert _expected_candidates(rows_after_confirm) == []
    assert _expected_candidates(rows_after_init) == []
    assert preview_summary != before_init_summary
    assert before_init_summary != after_summary
    _seed_rows(duckdb_store, S7_ROWS)
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS n FROM stock_meta WHERE is_listed IS NULL"
    )[0]["n"] == 2
    backups_before = _project_backup_dirs()
    events: list[tuple[Any, ...]] = []
    lock_file = _lock_path(paths)

    def clear_targets_before_lock(yes: bool) -> bool:
        assert yes is True
        assert not lock_file.exists()
        with exclusive_update(paths.duckdb_path):
            other = DuckDBStore(paths=paths)
            with other.write_connection() as conn:
                conn.execute(revert.UPDATE_SQL)
        return True

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file,
        confirm_impl=clear_targets_before_lock,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert rc == 0
    assert report["mode"] == "write"
    assert report["yes"] is True
    assert report["target"] == "stock_meta.circ_shares"
    assert report["target_column"] == "circ_shares"
    assert "circ_shares" in report["target_scope"]
    assert report["target_update_ran"] is False
    assert report["preview_planned"] == 2
    assert report["candidates"] == 2
    assert report["candidate_codes"] == ["600001", "600003"]
    assert report["lock_gate_candidates"] == 0
    assert report["locked_candidates"] == 0
    assert report["before_count"] is None
    assert report["after_count"] is None
    assert report["written"] == 0
    assert report["actual_written"] == 0
    assert report["had_write"] is False
    assert report["status"] == "no_candidates_at_lock"
    assert report["exposure_phase"] == "lock_gate"
    assert report["schema_init_started"] is True
    assert report["schema_init_ran"] is True
    assert report["backup_started"] is False
    assert report["backup_completed"] is False
    assert report["exchange_summary_before"] == preview_summary
    assert report["exchange_summary_before_init"] == before_init_summary
    assert report["exchange_summary_at_lock"] == after_summary
    assert report["exchange_summary_after"] == after_summary
    assert report["listed_flags_null_before_init"] == 2
    assert report["listed_flags_null_after_init"] == 0
    assert report["schema_init_listing_flags_normalized"] == 2
    assert _listed_by_exchange(report["exchange_summary_at_lock"])["SSE"] == (
        _listed_by_exchange(report["exchange_summary_before_init"])["SSE"] + 2
    )
    assert _listed_by_exchange(report["exchange_summary_at_lock"])["SSE"] == 5
    actual_rows = _actual_rows(duckdb_store)
    assert actual_rows == rows_after_init
    by_code = {row["stock_code"]: row for row in actual_rows}
    assert by_code["600007"]["is_listed"] is True
    assert by_code["600007"]["circ_shares"] == 0
    assert by_code["600008"]["is_listed"] is True
    assert by_code["600008"]["circ_shares"] is None
    assert by_code["600001"]["circ_shares"] is None
    assert by_code["600003"]["circ_shares"] is None
    assert by_code["600005"]["is_listed"] is False
    assert by_code["000001"]["circ_shares"] == 500_000_000
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS n FROM stock_meta WHERE is_listed IS NULL"
    )[0]["n"] == 0
    assert duckdb_store.read_query(revert.COUNT_SQL)[0]["n"] == 0
    assert _events_with_sql(events, EXPECTED_UPDATE_NORM) == []
    assert _events_with_sql(events, EXPECTED_COUNT_NORM) == []
    assert not any(event[0] == "backup" for event in events)
    assert any(event[0] == "init_schema" and event[1] is True for event in events)
    reason = str(report["reason"])
    for phrase in (
        "schema_init_ran=true",
        "no backup",
        "no target UPDATE",
        "target stock_meta.circ_shares rows written=0",
        "schema_init_listing_flags_normalized=2",
    ):
        assert phrase in reason, (phrase, reason)
    assert "no stock_meta data rows" not in reason
    assert "no stock_meta data rows changed" not in reason
    assert "no target data rows were written" not in reason
    assert "DDL may have changed schema" not in reason
    assert "completed" not in reason.lower()
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_backup_runtime_error_with_null_is_listed_writes_init_data_effect_without_target_write(
    monkeypatch: pytest.MonkeyPatch,
    revert_env: DatabasePathSet,
    duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = revert_env
    rows = (
        ("600001", "上交所候选A", "SSE", True, 900_000_000, 800_000_000),
        ("600003", "上交所候选B", "SSE", True, 0, 100_000_000),
        ("600007", "上交所未定上市", "SSE", None, 700, None),
        ("600005", "上交所未上市", "SSE", False, 55, 66),
        ("000001", "深交所样本", "SZSE", True, 600_000_000, 500_000_000),
    )
    _seed_rows(duckdb_store, rows)
    assert duckdb_store.read_query(
        "SELECT is_listed FROM stock_meta WHERE stock_code = '600007'"
    )[0]["is_listed"] is None
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS n FROM stock_meta WHERE is_listed IS NULL"
    )[0]["n"] == 1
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
    output = capsys.readouterr().out
    assert [line for line in output.splitlines() if line.lstrip().startswith("{")] == []
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert any(event[0] == "init_schema" and event[1] is True for event in events)
    assert any(event[0] == "backup" and event[1] is True for event in events)
    assert _events_with_sql(events, EXPECTED_UPDATE_NORM) == []
    actual_rows = _actual_rows(duckdb_store)
    by_code = {row["stock_code"]: row for row in actual_rows}
    assert by_code["600001"]["circ_shares"] == 800_000_000
    assert by_code["600003"]["circ_shares"] == 100_000_000
    assert by_code["600007"]["is_listed"] is True
    assert by_code["600007"]["circ_shares"] is None
    assert by_code["600005"]["is_listed"] is False
    assert by_code["000001"]["circ_shares"] == 500_000_000
    assert duckdb_store.read_query(
        "SELECT COUNT(*) AS n FROM stock_meta WHERE is_listed IS NULL"
    )[0]["n"] == 0
    assert duckdb_store.read_query(
        "SELECT table_name FROM duckdb_tables() WHERE table_name = 'schema_migrations'"
    ) == [{"table_name": "schema_migrations"}]
    assert _project_backup_dirs() == backups_before

def _assert_postcondition_rollback_report(
    report: dict[str, Any],
    *,
    rc: int,
    before: int,
    after: int,
) -> None:
    """Failure must disclose attempted statement/net delta/rollback, never success."""
    assert rc == 4
    assert report["status"] == "postcondition_failed"
    assert report["exposure_phase"] == "rolled_back"
    assert report["target_update_attempted"] is True
    assert report["target_update_ran"] is True
    assert report["before_count"] == before
    assert report["after_count"] == after
    assert report["net_delta"] == before - after
    assert report["committed"] is False
    assert report["transaction_committed"] is False
    assert report["rolled_back"] is True
    assert report["had_write"] is False
    assert report["written"] == 0
    assert report["actual_written"] == 0
    assert report["schema_init_ran"] is True
    assert report["backup_completed"] is True
    assert report["schema_init_effects"] == revert.SCHEMA_INIT_EFFECTS
    reason = str(report["reason"])
    for phrase in (
        "target postcondition failed",
        f"before_count={before}",
        f"after_count={after}",
        f"net_delta={before - after}",
        "target_update_ran=true",
        "target_update_attempted=true",
        "transaction was rolled back",
        "committed target rows changed=0",
        "raw_response_archive_valid_hash",
        "raw_response_archive_partitions",
        "schema_migrations",
        "DML",
    ):
        assert phrase in reason, (phrase, reason)
    for forbidden in (
        "literal UPDATE committed",
        "0 target stock_meta.circ_shares rows were cleared/written",
        "nothing written",
    ):
        assert forbidden not in reason, (forbidden, reason)
    assert "completed" not in report["status"]


def _assert_target_tx_did_not_exit_after_update(events: list[tuple[Any, ...]]) -> None:
    update_events = _events_with_sql(events, EXPECTED_UPDATE_NORM)
    assert len(update_events) == 1 and update_events[0][3] is True
    update_index = next(index for index, event in enumerate(events) if event is update_events[0])
    # Interrupted context-manager unwind emits no lock_exit/transaction_exit for the
    # target write; callers separately assert the lock files are gone after return.
    exits = [
        index for index, event in enumerate(events)
        if event[0] == "transaction_exit" and index > update_index
    ]
    assert exits == [], f"rolled-back target transaction must not emit a normal exit: {events}"


def test_restore_after_update_rolls_back_and_reports_postcondition_failure(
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
    lock_file = _lock_path(paths)
    restore_snapshots: list[int] = []

    def restore_targets_after_update(
        sql: str, params: Any, lock_held: bool, raw: Any,
    ) -> None:
        if _norm_sql(str(sql)) != EXPECTED_UPDATE_NORM:
            return
        assert params is _MISSING
        assert lock_held is True
        raw.execute(
            "UPDATE stock_meta SET circ_shares = CASE stock_code "
            "WHEN '600001' THEN 800000000 WHEN '600003' THEN 100000000 END "
            "WHERE stock_code IN ('600001', '600003')"
        )
        raw.execute("UPDATE stock_meta SET circ_shares = 777 WHERE stock_code = '600005'")
        restore_snapshots.append(int(raw.execute(revert.COUNT_SQL).fetchone()[0]))

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file,
        execute_hook=restore_targets_after_update,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert restore_snapshots == [2]
    _assert_postcondition_rollback_report(report, rc=rc, before=2, after=2)
    # Real DB re-check: target rows keep original positive circ_shares and the
    # non-target marker is restored, so the whole transaction really rolled back.
    actual_rows = _actual_rows(duckdb_store)
    assert actual_rows == expected_rows
    by_code = {row["stock_code"]: row for row in actual_rows}
    assert by_code["600001"]["circ_shares"] == 800_000_000
    assert by_code["600003"]["circ_shares"] == 100_000_000
    assert by_code["600005"]["circ_shares"] == 66
    assert _events_with_sql(events, EXPECTED_COUNT_NORM) and all(
        event[3] is True for event in _events_with_sql(events, EXPECTED_COUNT_NORM)
    )
    _assert_target_tx_did_not_exit_after_update(events)
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_noop_update_statement_fails_final_check_and_rolls_back(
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
    lock_file = _lock_path(paths)
    rewritten: list[str] = []
    noop_snapshots: list[int] = []
    noop_sql = (
        "UPDATE stock_meta SET circ_shares = circ_shares WHERE exchange = 'SSE' "
        "AND is_listed IS TRUE AND circ_shares IS NOT NULL AND circ_shares > 0"
    )

    def rewrite_target_update_to_noop(sql: str) -> str:
        if _norm_sql(str(sql)) == EXPECTED_UPDATE_NORM:
            rewritten.append(sql)
            return noop_sql
        return sql

    def mark_after_noop(sql: str, params: Any, lock_held: bool, raw: Any) -> None:
        if _norm_sql(str(sql)) != EXPECTED_UPDATE_NORM:
            return
        assert params is _MISSING
        assert lock_held is True
        noop_snapshots.append(int(raw.execute(revert.COUNT_SQL).fetchone()[0]))
        raw.execute("UPDATE stock_meta SET circ_shares = 777 WHERE stock_code = '600005'")

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file,
        execute_hook=mark_after_noop, sql_rewrite=rewrite_target_update_to_noop,
    )
    assert _norm_sql(noop_sql) != EXPECTED_UPDATE_NORM
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert len(rewritten) == 1
    assert noop_snapshots == [2]
    _assert_postcondition_rollback_report(report, rc=rc, before=2, after=2)
    actual_rows = _actual_rows(duckdb_store)
    assert actual_rows == expected_rows
    by_code = {row["stock_code"]: row for row in actual_rows}
    assert by_code["600001"]["circ_shares"] == 800_000_000
    assert by_code["600003"]["circ_shares"] == 100_000_000
    assert by_code["600005"]["circ_shares"] == 66
    _assert_target_tx_did_not_exit_after_update(events)
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_negative_delta_after_update_still_fails_and_rolls_back(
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
    lock_file = _lock_path(paths)
    snapshots: list[int] = []

    def grow_after_update(sql: str, params: Any, lock_held: bool, raw: Any) -> None:
        if _norm_sql(str(sql)) != EXPECTED_UPDATE_NORM:
            return
        assert params is _MISSING
        assert lock_held is True
        raw.execute(
            "UPDATE stock_meta SET circ_shares = CASE stock_code "
            "WHEN '600001' THEN 800000000 WHEN '600003' THEN 100000000 END "
            "WHERE stock_code IN ('600001', '600003')"
        )
        raw.execute("UPDATE stock_meta SET circ_shares = 12345 WHERE stock_code = '600004'")
        raw.execute("UPDATE stock_meta SET circ_shares = 777 WHERE stock_code = '600005'")
        snapshots.append(int(raw.execute(revert.COUNT_SQL).fetchone()[0]))

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file, execute_hook=grow_after_update,
    )
    rc = revert.main(["--yes"])
    output = capsys.readouterr().out
    report, _lines = _parse_stdout(output)
    assert snapshots == [3]
    assert report["net_delta"] == -1
    _assert_postcondition_rollback_report(report, rc=rc, before=2, after=3)
    actual_rows = _actual_rows(duckdb_store)
    assert actual_rows == expected_rows
    by_code = {row["stock_code"]: row for row in actual_rows}
    assert by_code["600001"]["circ_shares"] == 800_000_000
    assert by_code["600003"]["circ_shares"] == 100_000_000
    assert by_code["600004"]["circ_shares"] is None
    assert by_code["600005"]["circ_shares"] == 66
    _assert_target_tx_did_not_exit_after_update(events)
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_after_count_failure_rolls_back_before_commit(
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
    lock_file = _lock_path(paths)
    count_seen: list[int] = []

    def fail_on_second_count(sql: str, params: Any, lock_held: bool, _raw: Any) -> None:
        if _norm_sql(str(sql)) != EXPECTED_COUNT_NORM:
            return
        assert params is _MISSING
        assert lock_held is True
        count_seen.append(1)
        if len(count_seen) == 2:
            raise RuntimeError("injected after-count failure")

    _install_write_spies(
        monkeypatch, revert, paths, events, lock_file, execute_hook=fail_on_second_count,
    )
    with pytest.raises(RuntimeError, match="injected after-count failure"):
        revert.main(["--yes"])
    output = capsys.readouterr().out
    assert [line for line in output.splitlines() if line.lstrip().startswith("{")] == []
    assert count_seen == [1, 1]
    assert _actual_rows(duckdb_store) == expected_rows
    by_code = {row["stock_code"]: row for row in _actual_rows(duckdb_store)}
    assert by_code["600001"]["circ_shares"] == 800_000_000
    assert by_code["600003"]["circ_shares"] == 100_000_000
    _assert_target_tx_did_not_exit_after_update(events)
    assert not lock_file.exists()
    assert not _write_lock_path(paths).exists()
    assert _project_backup_dirs() == backups_before


def test_postcondition_invariants_have_static_negative_counterexamples() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert _structural_problems(source) == []

    def mutated(old: str, new: str) -> str:
        assert old in source, old
        result = source.replace(old, new, 1)
        assert result != source
        return result

    guard = (
        "                    if after_count > 0:\n"
        "                        raise TargetPostconditionError(\n"
        "                            before_count,\n"
        "                            after_count,\n"
        "                            attempted=update_executed,\n"
        "                        )\n"
    )
    cases = {
        "postcondition_guard_removed": mutated(guard, ""),
        "postcondition_guard_does_not_raise": mutated(
            guard,
            "                    if after_count > 0:\n"
            "                        pass\n",
        ),
        "old_no_target_mutation_status_restored": mutated(
            'report["status"] = "postcondition_failed"',
            'report["status"] = "no_target_mutation"',
        ),
        "completed_guard_weakened": mutated(
            "if update_executed and after_count == 0 and transaction_committed:",
            "if True:",
        ),
        "completed_ignores_after_count": mutated(
            "if update_executed and after_count == 0 and transaction_committed:",
            "if update_executed and transaction_committed:",
        ),
        "target_update_ran_forced_false": mutated(
            'report["target_update_ran"] = error.attempted',
            'report["target_update_ran"] = False',
        ),
        "postcondition_nonzero_exit_removed": mutated("        return 4\n", "        return 0\n"),
        "postcondition_handler_swallows": mutated(
            "        _print_summary(\"before\", plan[\"summary\"])\n"
            "        _emit(report)\n"
            "        return 4\n",
            "        _print_summary(\"before\", plan[\"summary\"])\n"
            "        _emit(report)\n",
        ),
        "commit_not_tracked_after_transaction": mutated(
            "                transaction_committed = True\n",
            "",
        ),
        "schema_disclosure_drops_archive_tables": mutated(
            '    "INSERT/UPDATE raw_response_archive_valid_hash and "\n'
            '    "raw_response_archive_partitions during archive migrations; target "\n',
            '    "target "\n',
        ),
    }
    for name, candidate in cases.items():
        assert _structural_problems(candidate), f"{name} must fail the structural contract"
