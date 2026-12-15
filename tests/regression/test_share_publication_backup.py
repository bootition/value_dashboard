"""Task-217 regression: real stock_meta backup and actual publication counts.

Covers the two share-capital write entries:
  - scripts/rebuild_share_capital.py
  - scripts/repair_sse_circ_from_tencent.py

All external HTTP/source calls are mocked.  Database work uses real temporary
DuckDB stores, real canonical writer locks and real parquet backups under a
temporary project root; every test asserts the temp root is isolated from the
repository/formal database before running.  No real --yes maintenance run, no
official database access, no network, no S1 suite.
"""

from __future__ import annotations

import ast
import contextlib
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import DatabasePathSet, VdEnv, canonicalize_path  # noqa: E402
from scripts import _maintenance_safety  # noqa: E402
from scripts import rebuild_share_capital as rebuild  # noqa: E402
from scripts import repair_sse_circ_from_tencent as repair  # noqa: E402
from scripts.verify_no_dangerous_maintenance import scan_script  # noqa: E402

ORIGINAL_REPAIR_UPDATE_SQL = (
    "UPDATE stock_meta SET circ_shares = ?, "
    "total_shares = COALESCE(NULLIF(total_shares,0), ?) WHERE stock_code = ?"
)
ORIGINAL_REPAIR_CANDIDATE_SQL = """SELECT stock_code FROM stock_meta
   WHERE is_listed IS TRUE AND exchange = 'SSE'
     AND (circ_shares IS NULL OR circ_shares = 0)
   ORDER BY stock_code"""
ORIGINAL_REPAIR_REMAINING_SQL = """SELECT COUNT(*) AS cnt FROM stock_meta
   WHERE is_listed IS TRUE AND exchange='SSE' AND (circ_shares IS NULL OR circ_shares=0)"""
ORIGINAL_REBUILD_UPDATE_NORM = (
    "UPDATE stock_meta SET total_shares = ?, circ_shares = ?, updated_at = now() "
    "WHERE stock_code = ?"
)
ORIGINAL_REBUILD_FETCH_BATCH_NORM = (
    "INSERT INTO fetch_batch (batch_id, data_type, source, adapter_version, fetch_time, "
    "raw_response_hash, row_count, confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
ORIGINAL_REBUILD_RAW_NORM = (
    "INSERT INTO raw_response_archive (raw_response_hash, source, fetch_time, payload, "
    "api_version, integrity_verified) VALUES (?, ?, ?, ?, ?, TRUE) "
    "ON CONFLICT(raw_response_hash) DO NOTHING"
)
ORIGINAL_REBUILD_AUDIT_NORM = (
    "INSERT INTO source_audit (stock_code, field_name, report_date, value, source, "
    "fetch_batch_id, fetch_time, raw_response_hash, confidence, reason_code, api_version) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _norm_sql(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _assert_isolated_temp(paths: DatabasePathSet) -> Path:
    root = canonicalize_path(paths.duckdb_path.parent)
    assert paths.env is VdEnv.TEST
    assert root == canonicalize_path(paths.run_root)
    assert root.is_dir()
    project = canonicalize_path(PROJECT_ROOT)
    assert root != project and project not in root.parents, f"non-temp root: {root}"
    assert paths.duckdb_path.name == "valuedashboard.duckdb"
    return root


def _lock_file(paths: DatabasePathSet) -> Path:
    return paths.duckdb_path.parent / ".value-dashboard.update.lock"


def _temp_project(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    project = root / "project-root"
    project.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", project)
    return project


class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code
        self.encoding = "utf-8"


def _quote_json(output: str) -> dict[str, Any]:
    for line in reversed([line for line in output.splitlines() if line.strip()]):
        if line.lstrip().startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON report in output: {output!r}")


def _read_parquet(store: DuckDBStore, path: Path, columns: str, order: str = "") -> list[dict]:
    sql = f"SELECT {columns} FROM read_parquet('{path.as_posix()}')"
    if order:
        sql += f" ORDER BY {order}"
    return store.read_query(sql)


class _HookConnection:
    """Wrap the real transaction connection: record SQL+lock and inject faults."""

    def __init__(self, raw: Any, events: list[tuple[Any, ...]], lock_file: Path,
                 hook: Any = None, partial_fail_on: str = "") -> None:
        self._raw = raw
        self._events = events
        self._lock = lock_file
        self._hook = hook
        self._partial_fail_on = partial_fail_on

    def execute(self, sql: str, params: Any = None) -> Any:
        self._events.append(("execute", sql, params, self._lock.exists()))
        if self._hook is not None:
            self._hook("execute", sql, params)
        if params is None:
            return self._raw.execute(sql)
        return self._raw.execute(sql, params)

    def executemany(self, sql: str, params: Any) -> Any:
        self._events.append(("executemany", sql, params, self._lock.exists()))
        if self._hook is not None:
            self._hook("executemany", sql, params)
        if self._partial_fail_on and self._partial_fail_on in sql and params:
            self._raw.execute(sql, params[0])
            raise RuntimeError(f"injected partial failure at {self._partial_fail_on}")
        return self._raw.executemany(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _HookStore:
    """Wrap a real temp DuckDBStore; backup uses the real write_connection path."""

    def __init__(self, inner: DuckDBStore, events: list[tuple[Any, ...]],
                 lock_file: Path, hook: Any = None, partial_fail_on: str = "") -> None:
        self._inner = inner
        self._events = events
        self._lock = lock_file
        self._hook = hook
        self._partial_fail_on = partial_fail_on

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        self._events.append(("read_query", sql, self._lock.exists()))
        return self._inner.read_query(sql, params)

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock.exists()))
        with self._inner.transaction(*args, **kwargs) as connection:
            yield _HookConnection(
                connection, self._events, self._lock, self._hook, self._partial_fail_on,
            )
        self._events.append(("transaction_exit", self._lock.exists()))


def _seed_meta(store: DuckDBStore, rows: list[tuple[str, str, str, int | None, int | None]]) -> None:
    with store.write_connection() as connection:
        connection.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, is_listed, total_shares, circ_shares) "
            "VALUES (?, ?, ?, TRUE, ?, ?)",
            rows,
        )


def _seed_lineage(store: DuckDBStore) -> None:
    ts = dt.datetime(2026, 12, 15, 9, 0, 0)
    with store.write_connection() as connection:
        connection.execute(
            "INSERT INTO fetch_batch (batch_id, data_type, source, adapter_version, fetch_time, "
            "raw_response_hash, row_count, confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ["old-batch", "share_capital", "old-source", "old-1.0", ts, "oldhash", 1, "approximate"],
        )
        connection.execute(
            "INSERT INTO raw_response_archive (raw_response_hash, source, fetch_time, payload, "
            "api_version, integrity_verified) VALUES (?, ?, ?, ?, ?, TRUE)",
            ["oldhash", "old-source", ts, b"old-payload", "old-1.0"],
        )
        connection.execute(
            "INSERT INTO source_audit (stock_code, field_name, report_date, value, source, "
            "fetch_batch_id, fetch_time, raw_response_hash, confidence, reason_code, api_version) "
            "VALUES ('600001', 'total_shares', DATE '2026-12-15', 1.0, 'old-source', "
            "'old-batch', ?, 'oldhash', 'approximate', NULL, 'old-1.0')",
            [ts],
        )


def _meta_rows(store: DuckDBStore) -> list[dict]:
    return store.read_query(
        "SELECT stock_code, total_shares, circ_shares FROM stock_meta ORDER BY stock_code"
    )


def _lineage_snapshot(store: DuckDBStore) -> dict[str, Any]:
    return {
        "fetch_batch": store.read_query("SELECT batch_id, row_count FROM fetch_batch ORDER BY batch_id"),
        "raw": store.read_query(
            "SELECT raw_response_hash, payload FROM raw_response_archive ORDER BY raw_response_hash"
        ),
        "source_audit": store.read_query(
            "SELECT stock_code, field_name, value, fetch_batch_id FROM source_audit "
            "ORDER BY stock_code, field_name, fetch_batch_id"
        ),
    }


def _scan_mutated(tmp_path: Path, name: str, script_name: str, mutate: Any) -> list:
    source = (SCRIPTS_DIR / script_name).read_text(encoding="utf-8")
    mutated = mutate(source)
    assert mutated != source, f"{script_name}:{name} mutation did not change source"
    case = tmp_path / name
    case.mkdir()
    target = case / script_name
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


# ─── static / scanner: original identity + backup legal aux only ────────────
def _main_function(tree: ast.Module) -> ast.FunctionDef:
    mains = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"]
    assert len(mains) == 1
    return mains[0]


@pytest.mark.parametrize(
    ("module", "script_name", "expected_tables"),
    [
        (rebuild, "rebuild_share_capital.py", ["stock_meta"]),
        (repair, "repair_sse_circ_from_tencent.py", ["stock_meta"]),
    ],
)
def test_structural_original_identity_and_backup_order(module: Any, script_name: str, expected_tables: list[str]) -> None:
    path = SCRIPTS_DIR / script_name
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    imports = {
        item.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        and node.module == "scripts._maintenance_safety" for item in node.names
    }
    assert {"backup_tables", "confirm_destructive"} <= imports
    main = _main_function(tree)
    # literal --yes switch + canonical dry-run/confirmation gates survive.
    yes_calls = [
        node for node in ast.walk(main) if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument"
        and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "--yes"
    ]
    assert len(yes_calls) == 1
    keywords = {kw.arg: kw.value for kw in yes_calls[0].keywords if kw.arg}
    assert isinstance(keywords.get("action"), ast.Constant) and keywords["action"].value == "store_true"
    assert isinstance(keywords.get("default"), ast.Constant) and keywords["default"].value is False
    guard_tests = [node.test for node in main.body if isinstance(node, ast.If)]
    assert any(isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not)
               and isinstance(t.operand, ast.Attribute) and t.operand.attr == "yes" for t in guard_tests)
    assert any(isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not)
               and isinstance(t.operand, ast.Call) and isinstance(t.operand.func, ast.Name)
               and t.operand.func.id == "confirm_destructive" for t in guard_tests)
    # one canonical exclusive_update(paths.duckdb_path) enclosing init -> backup -> transaction.
    lock_withs = [
        node for node in ast.walk(main) if isinstance(node, ast.With)
        and any(isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Name)
                and item.context_expr.func.id == "exclusive_update"
                and item.context_expr.args and isinstance(item.context_expr.args[0], ast.Attribute)
                and item.context_expr.args[0].attr == "duckdb_path" for item in node.items)
    ]
    assert len(lock_withs) == 1
    lock_node = lock_withs[0]
    init_line = next(
        node.lineno for node in ast.walk(lock_node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "init_duckdb_schema"
    )
    backup_calls = [
        node for node in ast.walk(lock_node) if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name) and node.func.id == "backup_tables"
    ]
    assert len(backup_calls) == 1
    backup_call = backup_calls[0]
    transaction_line = next(
        node.lineno for node in ast.walk(lock_node) if isinstance(node, ast.With)
        and isinstance(node.items[0].context_expr, ast.Call)
        and isinstance(node.items[0].context_expr.func, ast.Attribute)
        and node.items[0].context_expr.func.attr == "transaction"
    )
    assert init_line < backup_call.lineno < transaction_line
    assert len(backup_call.args) >= 2
    assert isinstance(backup_call.args[0], ast.Name) and backup_call.args[0].id == "duck"
    tables = ast.literal_eval(backup_call.args[1])
    assert tables == expected_tables
    tag = next(kw.value for kw in backup_call.keywords if kw.arg == "tag")
    assert isinstance(tag, ast.Constant) and isinstance(tag.value, str) and tag.value
    assert "no_lock" not in source
    # The execution paths are asserted in runtime tests; here the original SQL
    # predicate/literal identity is compared against the pre-change text.
    normalized = _norm_sql(source)
    if script_name == "rebuild_share_capital.py":
        assert module.TENCENT_URL == "https://qt.gtimg.cn/q="
        assert module.TOLERANCE_REL == 0.005 and module.CLAMP_REL == 0.001
        assert module.BATCH_SIZE == 50
        for expected in (
            ORIGINAL_REBUILD_UPDATE_NORM, ORIGINAL_REBUILD_FETCH_BATCH_NORM,
            ORIGINAL_REBUILD_RAW_NORM, ORIGINAL_REBUILD_AUDIT_NORM,
        ):
            assert _norm_sql(expected) in normalized
        assert "ON CONFLICT(raw_response_hash) DO NOTHING" in source
        assert '("total_shares", row["total"]), ("circ_shares", row["circ"])' in source
    else:
        assert module.UPDATE_SQL == ORIGINAL_REPAIR_UPDATE_SQL
        assert module.CANDIDATE_SQL == ORIGINAL_REPAIR_CANDIDATE_SQL
        assert module.REMAINING_SQL == ORIGINAL_REPAIR_REMAINING_SQL
        assert module.URL == "http://qt.gtimg.cn/q="
        assert module.HEADERS == {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"}
        anchor = "            with duck.transaction() as conn:\n                conn.executemany(UPDATE_SQL, plan[\"updates\"])"
        assert anchor in source


@pytest.mark.parametrize("script_name", ["rebuild_share_capital.py", "repair_sse_circ_from_tencent.py"])
def test_scanner_accepts_real_backup_as_aux_only(script_name: str) -> None:
    findings = scan_script(SCRIPTS_DIR / script_name, root=SCRIPTS_DIR)
    assert findings and all(not f.violation for f in findings), [f.describe() for f in findings]
    target = next(
        f for f in findings if f.table == "stock_meta" and f.op == "update" and f.function == "main"
    )
    assert target.has_lock and target.has_guard and target.requires_lock
    assert "confirm=confirm_destructive,yes" in target.evidence
    assert "exclusive_update(paths.duckdb_path)" in target.evidence


def _remove_backup_call(source: str) -> str:
    return source.replace("backup_tables(", "_not_backup_tables(", 1)


def _backup_outside_lock(source: str) -> str:
    mutated = source.replace("backup_tables(", "_dead_backup(", 1)
    return mutated.replace(
        "        with exclusive_update(paths.duckdb_path):\n",
        '        early_backup = backup_tables(duck, ["stock_meta"], tag="early")\n'
        "        with exclusive_update(paths.duckdb_path):\n",
        1,
    )


def _wrong_backup_table(source: str) -> str:
    mutated = re.sub(
        r'(backup_tables\([^)]*?)\["stock_meta"\]',
        r'\1["fetch_batch"]', source, count=1, flags=re.S,
    )
    assert mutated != source
    return mutated


def _fake_lock_alias(source: str) -> str:
    return source.replace(
        "from app.core.storage.update_lock import UpdateLockError, exclusive_update",
        "from app.core.storage.update_lock import UpdateLockError\n"
        "from contextlib import nullcontext\n"
        "exclusive_update = nullcontext",
        1,
    )


def _noop_transaction(source: str) -> str:
    mutated = source.replace(
        "with duck.transaction() as conn:", "with contextlib.nullcontext() as conn:", 1,
    )
    if "import contextlib" not in mutated:
        mutated = mutated.replace("import argparse\n", "import argparse\nimport contextlib\n", 1)
    return mutated


def _remove_yes_argument(source: str) -> str:
    mutated = re.sub(
        r'    parser\.add_argument\(\n        "--yes", action="store_true", default=False,\n        help="[^"]*",\n    \)\n',
        "", source, count=1,
    )
    assert mutated != source
    return mutated


_MUTATIONS = (
    ("no_backup", _remove_backup_call, "backup_tables"),
    ("backup_outside_lock", _backup_outside_lock, "backup@line"),
    ("wrong_backup_table", _wrong_backup_table, "backup_tables"),
    ("delete_lock", lambda s: s.replace("        with exclusive_update(paths.duckdb_path):", "        if True:", 1), "missing writer lock"),
    ("fake_lock_alias", _fake_lock_alias, "missing writer lock"),
    ("noop_transaction", _noop_transaction, "transaction()"),
    ("remove_yes_guard", lambda s: s.replace("if not args.yes:", "if False:", 1), "missing dominating --yes/dry-run gate"),
    ("remove_confirm_gate", lambda s: s.replace("if not confirm_destructive(args.yes):", "if False:", 1), "missing dominating canonical confirm_destructive gate"),
    ("parser_unbound", lambda s: s.replace("args = parser.parse_args(argv)", "args = None", 1), "parser not bound"),
    ("remove_yes_argument", _remove_yes_argument, "missing --yes write switch"),
)


@pytest.mark.parametrize("script_name", ["rebuild_share_capital.py", "repair_sse_circ_from_tencent.py"])
def test_backup_aux_does_not_mask_negative_counter_cases(tmp_path: Path, script_name: str) -> None:
    for name, mutate, expected in _MUTATIONS:
        findings = _scan_mutated(tmp_path, f"{script_name[:-3]}-{name}", script_name, mutate)
        violations = [f for f in findings if f.violation]
        assert violations, f"{script_name}:{name} must stay a scanner violation"
        assert any(expected in (f.contract_problem or "") for f in violations), (
            script_name, name, expected, [(f.describe(), f.contract_problem) for f in violations],
        )


@pytest.mark.parametrize("script_name", ["rebuild_share_capital.py", "repair_sse_circ_from_tencent.py"])
def test_removing_backup_is_the_only_new_reason_when_other_guards_stay(tmp_path: Path, script_name: str) -> None:
    findings = _scan_mutated(tmp_path, f"{script_name[:-3]}-only-backup", script_name, _remove_backup_call)
    violations = [f for f in findings if f.violation]
    assert violations
    assert all("backup" in (f.contract_problem or "") for f in violations), [
        (f.describe(), f.contract_problem) for f in violations
    ]


# ─── runtime helpers (real temp DB, real locks, mocked external sources) ────
def _setup_rebuild(monkeypatch: pytest.MonkeyPatch, paths: DatabasePathSet) -> tuple[Path, Path]:
    root = _assert_isolated_temp(paths)
    monkeypatch.setenv("VD_ENV", "test")
    monkeypatch.setenv("VD_TEST_RUN_ROOT", str(root))
    monkeypatch.setenv("VD_DUCKDB_PATH", str(paths.duckdb_path))
    monkeypatch.setenv("VD_SQLITE_PATH", str(paths.sqlite_path))
    monkeypatch.setattr(rebuild.time, "sleep", lambda _seconds: None)
    project = _temp_project(monkeypatch, root)
    return root, project


_REBUILD_QUOTES: dict[str, dict[str, Any]] = {
    "600001": {"total": 100000000, "circ": 80000000, "name": "测试股份", "quote_time": "20261215150000", "price": 10.0},
    "000001": {"total": 500000000, "circ": 400000000, "name": "深市测试", "quote_time": "20261215150000", "price": 20.0},
}


def _install_rebuild_sources(monkeypatch: pytest.MonkeyPatch, *, fail_codes: set[str] | None = None) -> list[tuple[str, ...]]:
    quotes = dict(_REBUILD_QUOTES)
    fail_codes = fail_codes or set()
    calls: list[tuple[str, ...]] = []

    def fake_tencent(codes: list[str]):
        calls.append(tuple(codes))
        if any(code in fail_codes for code in codes):
            raise RuntimeError("tencent chunk down")
        return ({code: quotes[code] for code in codes if code in quotes}, "tencent-raw")

    monkeypatch.setattr(rebuild, "fetch_tencent", fake_tencent)
    monkeypatch.setattr(
        rebuild, "fetch_szse_official",
        lambda: ({"000001": {"total": 500000000, "circ": 400000000, "as_of": None}}, "szse-raw"),
    )
    monkeypatch.setattr(rebuild, "fetch_bse_official", lambda: ({}, "bse-raw"))
    monkeypatch.setattr(rebuild, "fetch_sina_structure", lambda code: None)
    monkeypatch.setitem(sys.modules, "akshare", None)
    return calls


def _wire_rebuild_spies(
    monkeypatch: pytest.MonkeyPatch, paths: DatabasePathSet, store: DuckDBStore,
    events: list[tuple[Any, ...]], *, confirm_hook: Any = None, lock_hook: Any = None,
    hook: Any = None, partial_fail_on: str = "", failing_backup: bool = False,
) -> Path:
    lock_file = _lock_file(paths)
    real_confirm = rebuild.confirm_destructive
    real_lock = rebuild.exclusive_update
    real_init = rebuild.init_duckdb_schema
    real_backup = rebuild.backup_tables

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", yes))
        if confirm_hook is not None:
            confirm_hook()
        return real_confirm(yes)

    @contextlib.contextmanager
    def lock_spy(path: Path):
        assert path == paths.duckdb_path
        events.append(("lock_enter", lock_file.exists()))
        if lock_hook is not None:
            lock_hook()
        with real_lock(path):
            events.append(("lock_held", lock_file.exists()))
            yield
        events.append(("lock_exit", lock_file.exists()))

    def init_spy(duck: DuckDBStore) -> None:
        events.append(("init_schema", lock_file.exists()))
        real_init(duck)

    def backup_spy(duck: Any, tables: list[str], tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        if failing_backup:
            raise RuntimeError("injected backup failure")
        return real_backup(duck, tables, tag)

    monkeypatch.setattr(rebuild, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(rebuild, "exclusive_update", lock_spy)
    monkeypatch.setattr(rebuild, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(rebuild, "backup_tables", backup_spy)
    monkeypatch.setattr(
        rebuild, "DuckDBStore",
        lambda paths: _HookStore(store, events, lock_file, hook, partial_fail_on),
    )
    return lock_file


def _setup_repair(monkeypatch: pytest.MonkeyPatch, paths: DatabasePathSet) -> tuple[Path, Path]:
    root = _assert_isolated_temp(paths)
    monkeypatch.setattr(repair, "require_formal_maintenance_paths", lambda: paths)
    monkeypatch.setattr(repair.time, "sleep", lambda _seconds: None)
    project = _temp_project(monkeypatch, root)
    return root, project


def _repair_quote_text(code: str, close: float, total_mkt: float, circ_mkt: float) -> str:
    values = [""] * 46
    values[1] = f"测试{code}"
    values[3] = f"{close}"
    values[44] = f"{total_mkt}"
    values[45] = f"{circ_mkt}"
    return f'v_sh{code}="{"~".join(values)}";'


def _repair_quotes(codes: tuple[str, ...], *, omit: set[str] | None = None) -> str:
    omit = omit or set()
    table = {
        "600001": ("600001", 10.0, 100.0, 80.0),
        "600002": ("600002", 5.0, 25.0, 20.0),
        "600003": ("600003", 10.0, 30.0, 20.0),
    }
    return "".join(_repair_quote_text(*table[code]) for code in codes if code in table and code not in omit)


def _install_repair_http(
    monkeypatch: pytest.MonkeyPatch, *, omit: set[str] | None = None, fail_after: int | None = None,
) -> list[str]:
    omit = omit or set()
    calls: list[str] = []

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        assert kwargs.get("headers") == repair.HEADERS
        assert kwargs.get("timeout") == 15
        calls.append(url)
        if fail_after is not None and len(calls) > fail_after:
            raise RuntimeError("supplier batch down")
        symbols = url.removeprefix(repair.URL).split(",")
        codes = tuple(symbol.removeprefix("sh") for symbol in symbols)
        return _FakeResponse(_repair_quotes(codes, omit=omit), 200)

    monkeypatch.setattr(repair.requests, "get", fake_get)
    monkeypatch.setitem(sys.modules, "akshare", None)
    return calls


def _wire_repair_spies(
    monkeypatch: pytest.MonkeyPatch, paths: DatabasePathSet, store: DuckDBStore,
    events: list[tuple[Any, ...]], *, confirm_hook: Any = None, lock_hook: Any = None,
    hook: Any = None, partial_fail_on: str = "", failing_backup: bool = False,
) -> Path:
    lock_file = _lock_file(paths)
    real_confirm = repair.confirm_destructive
    real_lock = repair.exclusive_update
    real_init = repair.init_duckdb_schema
    real_backup = repair.backup_tables

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", yes))
        if confirm_hook is not None:
            confirm_hook()
        return real_confirm(yes)

    @contextlib.contextmanager
    def lock_spy(path: Path):
        assert path == paths.duckdb_path
        events.append(("lock_enter", lock_file.exists()))
        if lock_hook is not None:
            lock_hook()
        with real_lock(path):
            events.append(("lock_held", lock_file.exists()))
            yield
        events.append(("lock_exit", lock_file.exists()))

    def init_spy(duck: DuckDBStore) -> None:
        events.append(("init_schema", lock_file.exists()))
        real_init(duck)

    def backup_spy(duck: Any, tables: list[str], tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        if failing_backup:
            raise RuntimeError("injected backup failure")
        return real_backup(duck, tables, tag)

    monkeypatch.setattr(repair, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(repair, "exclusive_update", lock_spy)
    monkeypatch.setattr(repair, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(repair, "backup_tables", backup_spy)
    monkeypatch.setattr(
        repair, "DuckDBStore",
        lambda paths: _HookStore(store, events, lock_file, hook, partial_fail_on),
    )
    return lock_file


def _backup_dirs(project: Path, tag: str) -> list[Path]:
    planning = project / ".planning"
    return sorted(planning.glob(f"maintenance-backup-{tag}-*")) if planning.is_dir() else []


# ─── default dry-run / confirmation false: no backup, lock or mutation ──────
@pytest.mark.parametrize("script_name", ["rebuild_share_capital.py", "repair_sse_circ_from_tencent.py"])
def test_default_plan_and_guard_false_never_backup_lock_or_mutate(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str], script_name: str,
) -> None:
    _assert_isolated_temp(database_paths)
    if script_name == "rebuild_share_capital.py":
        _root, project = _setup_rebuild(monkeypatch, database_paths)
        _seed_meta(duckdb_store, [("600001", "测试股份", "SSE", 1, 2), ("000001", "深市测试", "SZSE", 3, 4)])
        _install_rebuild_sources(monkeypatch)
        module, tag = rebuild, "rebuild-share-capital"
    else:
        _root, project = _setup_repair(monkeypatch, database_paths)
        _seed_meta(duckdb_store, [("600001", "上交所一", "SSE", 900000000, None), ("600002", "上交所二", "SSE", 0, 0)])
        _install_repair_http(monkeypatch)
        module, tag = repair, "repair-sse-circ"
    before = _meta_rows(duckdb_store)
    lock_file = _lock_file(database_paths)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("backup/schema init/writer lock must not run in plan or unconfirmed path")

    monkeypatch.setattr(module, "backup_tables", forbidden)
    monkeypatch.setattr(module, "init_duckdb_schema", forbidden)
    monkeypatch.setattr(module, "exclusive_update", forbidden)
    if script_name == "rebuild_share_capital.py":
        evidence = tmp_path / "dry-evidence.json"
        assert module.main(["--evidence", str(evidence)]) == 0
        report = json.loads(evidence.read_text(encoding="utf-8"))
    else:
        assert module.main([]) == 0
        report = _quote_json(capsys.readouterr().out)
    assert report["written"] == 0 and report["backup"] == {"executed": False}
    assert not _backup_dirs(project, tag) and not lock_file.exists()
    assert _meta_rows(duckdb_store) == before
    monkeypatch.setattr(module, "confirm_destructive", lambda yes: False)
    if script_name == "rebuild_share_capital.py":
        evidence = tmp_path / "unconfirmed-evidence.json"
        assert module.main(["--yes", "--evidence", str(evidence)]) == 2
        report = json.loads(evidence.read_text(encoding="utf-8"))
    else:
        assert module.main(["--yes"]) == 2
        report = _quote_json(capsys.readouterr().out)
    assert report["status"] == "aborted_unconfirmed" and report["written"] == 0
    assert report["backup"]["executed"] is False
    assert not _backup_dirs(project, tag) and not lock_file.exists()
    assert _meta_rows(duckdb_store) == before


# ─── rebuild runtime: happy, lineage, backup ordering, actual counts ────────
def test_rebuild_happy_backup_order_lineage_conflict_and_actual_deltas(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_rebuild(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "测试股份", "SSE", 200, 100), ("000001", "深市测试", "SZSE", 400, 300)])
    expected_raw = b"tencent-raw\n===SZSE===\nszse-raw\n===BSE===\nbse-raw"
    expected_hash = hashlib.sha256(expected_raw).hexdigest()
    # Existing lineage rows: expected hash already exists (ON CONFLICT DO NOTHING
    # must leave the old raw row untouched; old fetch_batch/source_audit rows
    # stay readable and new auto-id rows append).
    ts = dt.datetime(2026, 12, 15, 9, 0, 0)
    with duckdb_store.write_connection() as connection:
        connection.execute(
            "INSERT INTO fetch_batch (batch_id, data_type, source, adapter_version, fetch_time, raw_response_hash, row_count, confidence) "
            "VALUES ('old-batch', 'share_capital', 'old-source', 'old-1.0', ?, ?, 1, 'approximate')",
            [ts, expected_hash],
        )
        connection.execute(
            "INSERT INTO raw_response_archive (raw_response_hash, source, fetch_time, payload, api_version, integrity_verified) "
            "VALUES (?, 'old-source', ?, ?, 'old-1.0', TRUE)",
            [expected_hash, ts, b"OLD-PAYLOAD"],
        )
        connection.execute(
            "INSERT INTO source_audit (stock_code, field_name, report_date, value, source, fetch_batch_id, fetch_time, raw_response_hash, confidence, reason_code, api_version) "
            "VALUES ('600001', 'total_shares', DATE '2026-12-15', 1.0, 'old-source', 'old-batch', ?, ?, 'approximate', NULL, 'old-1.0')",
            [ts, expected_hash],
        )
    _install_rebuild_sources(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _wire_rebuild_spies(monkeypatch, database_paths, duckdb_store, events)
    evidence = tmp_path / "rebuild-happy.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 0 and report["status"] == "completed"
    assert report["planned"] == 2 and report["written"] == 2
    assert report["changed_rows"] == 2 and report["changed_fields"] == 4
    assert report["locked_targets"] == 2 and report["missing_at_lock"] == 0
    assert report["unchanged_at_lock"] == 0 and report["deleted_during_tx"] == 0
    assert report["per_exchange"] == {"SZSE": {"planned": 1, "written": 1}, "SSE": {"planned": 1, "written": 1}}
    assert report["backup"]["executed"] is True and report["backup"]["tables"] == ["stock_meta"]
    assert report["backup"]["lineage_protection"]["existing_rows_modified"] is False
    assert report["schema_init"]["ran"] is True and report["schema_init"]["rolled_back"] is False
    assert report["raw_response_hash"] == expected_hash
    assert report["post_verification"]["audit_rows_for_batch"] == 4
    assert not lock_file.exists()
    # real lock held at backup and every target DML; init precedes backup precedes tx.
    names = [event[0] for event in events]
    assert names.index("confirm") < names.index("lock_enter")
    backup_event = next(event for event in events if event[0] == "backup")
    assert backup_event[1] is True and backup_event[2] == ["stock_meta"] and backup_event[3] == "rebuild-share-capital"
    backup_index = events.index(backup_event)
    init_index = names.index("init_schema")
    publication_tx = next(
        index for index, event in enumerate(events)
        if event[0] == "transaction_enter" and index > backup_index
    )
    assert names.index("lock_held") < init_index < backup_index < publication_tx
    target_events = [
        event for event in events if event[0] in {"execute", "executemany"} and isinstance(event[1], str)
        and (event[1].lstrip().startswith("UPDATE stock_meta SET total_shares")
             or "INSERT INTO fetch_batch\n" in event[1]
             or "INSERT INTO raw_response_archive\n" in event[1]
             or "INSERT INTO source_audit\n" in event[1])
    ]
    assert target_events and all(event[-1] is True for event in target_events)
    first_target = min(events.index(event) for event in target_events)
    assert events.index(backup_event) < first_target
    # backup parquet read: lock-time old values, stock_meta only.
    dirs = _backup_dirs(project, "rebuild-share-capital")
    assert len(dirs) == 1 and dirs[0] == Path(report["backup"]["directory"])
    assert (dirs[0] / "stock_meta.parquet").exists()
    assert not (dirs[0] / "fetch_batch.parquet").exists()
    backed_up = _read_parquet(
        duckdb_store, dirs[0] / "stock_meta.parquet", "stock_code, total_shares, circ_shares", "stock_code",
    )
    assert backed_up == [
        {"stock_code": "000001", "total_shares": 400, "circ_shares": 300},
        {"stock_code": "600001", "total_shares": 200, "circ_shares": 100},
    ]
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "000001", "total_shares": 500000000, "circ_shares": 400000000},
        {"stock_code": "600001", "total_shares": 100000000, "circ_shares": 80000000},
    ]
    lineage = _lineage_snapshot(duckdb_store)
    batch_rows = {row["batch_id"]: row["row_count"] for row in lineage["fetch_batch"]}
    assert batch_rows == {"old-batch": 1, report["batch_id"]: 2}
    # expected raw hash already existed: old raw row is untouched, no payload overwrite.
    assert lineage["raw"] == [{"raw_response_hash": expected_hash, "payload": b"OLD-PAYLOAD"}]
    assert len(lineage["source_audit"]) == 5
    old_audit = [row for row in lineage["source_audit"] if row["fetch_batch_id"] == "old-batch"]
    assert len(old_audit) == 1 and old_audit[0]["value"] == 1.0
    assert "stock_meta.parquet" in report["backup"]["restore_hint"]
    assert "lineage inserts are removed" in report["backup"]["restore_hint"]


def test_rebuild_partial_source_failure_is_partial_publication_with_actual_written(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_rebuild(monkeypatch, database_paths)
    monkeypatch.setattr(rebuild, "BATCH_SIZE", 1)
    _seed_meta(duckdb_store, [("600001", "测试股份", "SSE", 200, 100), ("000001", "深市测试", "SZSE", 400, 300)])
    _install_rebuild_sources(monkeypatch, fail_codes={"000001"})
    events: list[tuple[Any, ...]] = []
    lock_file = _wire_rebuild_spies(monkeypatch, database_paths, duckdb_store, events)
    evidence = tmp_path / "rebuild-partial.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 1 and report["status"] == "partial_publication"
    assert report["fetch_failures"] == 1 and report["skipped"]["tencent_fetch_failed"] == 1
    assert report["planned"] == 1 and report["written"] == 1
    assert report["changed_rows"] == 1 and report["changed_fields"] == 2
    assert report["per_exchange"] == {"SSE": {"planned": 1, "written": 1}}
    assert "partial source health" in report["reason"]
    assert not lock_file.exists() and len(_backup_dirs(project, "rebuild-share-capital")) == 1
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "000001", "total_shares": 400, "circ_shares": 300},
        {"stock_code": "600001", "total_shares": 100000000, "circ_shares": 80000000},
    ]
    lineage = _lineage_snapshot(duckdb_store)
    assert len(lineage["fetch_batch"]) == 1 and lineage["fetch_batch"][0]["row_count"] == 1
    assert len(lineage["raw"]) == 1 and bytes(lineage["raw"][0]["payload"]) == (
        b"tencent-raw\n===SZSE===\nszse-raw\n===BSE===\nbse-raw"
    )
    assert len(lineage["source_audit"]) == 2


def test_rebuild_external_same_value_before_confirm_not_blind_and_backup_has_lock_state(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_rebuild(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "测试股份", "SSE", 200, 100), ("000001", "深市测试", "SZSE", 400, 300)])
    _install_rebuild_sources(monkeypatch)

    def external_same_value() -> None:
        with duckdb_store.write_connection() as connection:
            connection.execute(
                "UPDATE stock_meta SET total_shares = 100000000, circ_shares = 80000000 WHERE stock_code = '600001'"
            )

    events: list[tuple[Any, ...]] = []
    _wire_rebuild_spies(
        monkeypatch, database_paths, duckdb_store, events, confirm_hook=external_same_value,
    )
    evidence = tmp_path / "rebuild-same.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 1 and report["status"] == "partial_write"
    assert report["planned"] == 2 and report["written"] == 1
    assert report["changed_rows"] == 1 and report["changed_fields"] == 2
    assert report["unchanged_at_lock"] == 1 and report["missing_at_lock"] == 0
    assert report["per_exchange"] == {"SZSE": {"planned": 1, "written": 1}, "SSE": {"planned": 1, "written": 0}}
    dirs = _backup_dirs(project, "rebuild-share-capital")
    assert len(dirs) == 1
    backed_up = _read_parquet(
        duckdb_store, dirs[0] / "stock_meta.parquet", "stock_code, total_shares, circ_shares", "stock_code",
    )
    assert backed_up == [
        {"stock_code": "000001", "total_shares": 400, "circ_shares": 300},
        {"stock_code": "600001", "total_shares": 100000000, "circ_shares": 80000000},
    ]
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "000001", "total_shares": 500000000, "circ_shares": 400000000},
        {"stock_code": "600001", "total_shares": 100000000, "circ_shares": 80000000},
    ]


def test_rebuild_external_different_value_overwritten_but_backup_keeps_old_value(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_rebuild(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "测试股份", "SSE", 200, 100), ("000001", "深市测试", "SZSE", 400, 300)])
    _install_rebuild_sources(monkeypatch)

    def external_different() -> None:
        with duckdb_store.write_connection() as connection:
            connection.execute(
                "UPDATE stock_meta SET total_shares = 777, circ_shares = 888 WHERE stock_code = '600001'"
            )

    events: list[tuple[Any, ...]] = []
    _wire_rebuild_spies(
        monkeypatch, database_paths, duckdb_store, events, lock_hook=external_different,
    )
    evidence = tmp_path / "rebuild-different.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 0 and report["status"] == "completed"
    assert report["planned"] == 2 and report["written"] == 2 and report["changed_fields"] == 4
    dirs = _backup_dirs(project, "rebuild-share-capital")
    backed_up = _read_parquet(
        duckdb_store, dirs[0] / "stock_meta.parquet", "stock_code, total_shares, circ_shares", "stock_code",
    )
    assert backed_up[1] == {"stock_code": "600001", "total_shares": 777, "circ_shares": 888}
    assert _meta_rows(duckdb_store)[1] == {"stock_code": "600001", "total_shares": 100000000, "circ_shares": 80000000}


def test_rebuild_external_delete_before_lock_not_blind_and_backup_lacks_deleted_row(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_rebuild(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "测试股份", "SSE", 200, 100), ("000001", "深市测试", "SZSE", 400, 300)])
    _install_rebuild_sources(monkeypatch)

    def delete_candidate() -> None:
        with duckdb_store.write_connection() as connection:
            connection.execute("DELETE FROM stock_meta WHERE stock_code = '000001'")

    events: list[tuple[Any, ...]] = []
    _wire_rebuild_spies(
        monkeypatch, database_paths, duckdb_store, events, lock_hook=delete_candidate,
    )
    evidence = tmp_path / "rebuild-deleted.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 1 and report["status"] == "partial_write"
    assert report["planned"] == 2 and report["written"] == 1 and report["missing_at_lock"] == 1
    assert report["per_exchange"] == {"SZSE": {"planned": 1, "written": 0}, "SSE": {"planned": 1, "written": 1}}
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "600001", "total_shares": 100000000, "circ_shares": 80000000}
    ]
    backup = _read_parquet(
        duckdb_store, _backup_dirs(project, "rebuild-share-capital")[0] / "stock_meta.parquet",
        "stock_code, total_shares, circ_shares", "stock_code",
    )
    assert backup == [{"stock_code": "600001", "total_shares": 200, "circ_shares": 100}]


@pytest.mark.parametrize("stage", ["update", "fetch_batch", "raw_response_archive", "source_audit", "backup"])
def test_rebuild_fault_injection_rolls_back_all_tables_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, stage: str,
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_rebuild(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "测试股份", "SSE", 200, 100), ("000001", "深市测试", "SZSE", 400, 300)])
    _seed_lineage(duckdb_store)
    before_meta = _meta_rows(duckdb_store)
    before_lineage = _lineage_snapshot(duckdb_store)
    _install_rebuild_sources(monkeypatch)
    events: list[tuple[Any, ...]] = []
    counts = {"updates": 0}

    def hook(kind: str, sql: str, params: Any) -> None:
        if stage == "update" and kind == "execute" and "UPDATE stock_meta SET total_shares" in sql:
            counts["updates"] += 1
            if counts["updates"] >= 2:
                raise RuntimeError("injected update failure")
        if stage == "fetch_batch" and kind == "execute" and "INSERT INTO fetch_batch\n" in sql:
            raise RuntimeError("injected fetch_batch failure")
        if stage == "raw_response_archive" and kind == "execute" and "INSERT INTO raw_response_archive\n" in sql:
            raise RuntimeError("injected raw_response_archive failure")
        if stage == "source_audit" and kind == "executemany" and "INSERT INTO source_audit\n" in sql:
            raise RuntimeError("injected source_audit failure")

    lock_file = _wire_rebuild_spies(
        monkeypatch, database_paths, duckdb_store, events, hook=hook,
        failing_backup=(stage == "backup"),
    )
    evidence = tmp_path / f"rebuild-fault-{stage}.json"
    rc = rebuild.main(["--yes", "--evidence", str(evidence)])
    report = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == 5 and report["status"] == "failed"
    assert report["written"] == 0 and report["committed"] is False and report["rolled_back"] is True
    assert report["schema_init_ran"] is True
    assert "completed" not in report["status"] and "completed" not in report["reason"]
    assert not lock_file.exists()
    assert _meta_rows(duckdb_store) == before_meta
    assert _lineage_snapshot(duckdb_store) == before_lineage
    dirs = _backup_dirs(project, "rebuild-share-capital")
    if stage == "backup":
        assert report["backup"]["executed"] is False
    else:
        assert len(dirs) == 1 and (dirs[0] / "stock_meta.parquet").exists()
        backup = _read_parquet(
            duckdb_store, dirs[0] / "stock_meta.parquet", "stock_code, total_shares, circ_shares", "stock_code",
        )
        assert backup[1] == {"stock_code": "600001", "total_shares": 200, "circ_shares": 100}


# ─── repair_sse runtime: happy, actual fields, source gaps, external drift ──
def test_repair_happy_backup_order_and_actual_field_deltas(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_repair(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [
        ("600001", "上交所一", "SSE", 900000000, None),
        ("600002", "上交所二", "SSE", 0, 0),
        ("000001", "深交所一", "SZSE", 100, None),
    ])
    _install_repair_http(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _wire_repair_spies(monkeypatch, database_paths, duckdb_store, events)
    rc = repair.main(["--yes"])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 0 and report["status"] == "completed"
    assert report["planned"] == 2 and report["written"] == 2
    assert report["changed_rows"] == 2 and report["changed_fields"] == 3
    assert report["locked_targets"] == 2 and report["missing_at_lock"] == 0
    assert report["unchanged_at_lock"] == 0
    assert report["remaining_null_circ"] == 0 and report["remaining_null_circ_before"] == 2
    assert report["backup"]["executed"] is True and report["backup"]["tables"] == ["stock_meta"]
    assert report["backup"]["lineage_protection"]["tables"] == []
    assert report["schema_init"]["ran"] is True and report["schema_init"]["rolled_back"] is False
    assert report["actual"]["changed_total_fields"] == 1 and report["actual"]["changed_circ_fields"] == 2
    assert report["source"]["candidates"] == 2 and report["source"]["planned"] == 2
    assert not lock_file.exists()
    names = [event[0] for event in events]
    assert names.index("confirm") < names.index("lock_enter")
    backup_event = next(event for event in events if event[0] == "backup")
    assert backup_event[1] is True and backup_event[2] == ["stock_meta"] and backup_event[3] == "repair-sse-circ"
    backup_index = events.index(backup_event)
    init_index = names.index("init_schema")
    publication_tx = next(
        index for index, event in enumerate(events)
        if event[0] == "transaction_enter" and index > backup_index
    )
    assert names.index("lock_held") < init_index < backup_index < publication_tx
    update_events = [event for event in events if event[0] == "executemany" and event[1] == repair.UPDATE_SQL]
    assert len(update_events) == 1 and update_events[0][-1] is True
    assert update_events[0][2] == [(800000000, 1000000000, "600001"), (400000000, 500000000, "600002")]
    first_target = events.index(update_events[0])
    assert events.index(backup_event) < first_target
    assert not any(event[0] == "transaction_enter" and event[1] is False for event in events)
    # lock stays held after target SQL (transaction_exit/read_query still locked).
    assert events[first_target][-1] is True
    assert any(event[0] == "transaction_exit" and event[1] is True for event in events)
    assert any(event[0] == "read_query" and event[2] is True for event in events)
    dirs = _backup_dirs(project, "repair-sse-circ")
    assert len(dirs) == 1 and dirs[0] == Path(report["backup"]["directory"])
    backed_up = _read_parquet(
        duckdb_store, dirs[0] / "stock_meta.parquet", "stock_code, total_shares, circ_shares", "stock_code",
    )
    assert backed_up == [
        {"stock_code": "000001", "total_shares": 100, "circ_shares": None},
        {"stock_code": "600001", "total_shares": 900000000, "circ_shares": None},
        {"stock_code": "600002", "total_shares": 0, "circ_shares": 0},
    ]
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "000001", "total_shares": 100, "circ_shares": None},
        {"stock_code": "600001", "total_shares": 900000000, "circ_shares": 800000000},
        {"stock_code": "600002", "total_shares": 500000000, "circ_shares": 400000000},
    ]
    assert "stock_meta.parquet" in report["backup"]["restore_hint"]


def test_repair_source_no_value_is_partial_source_not_all_success(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _root, _project = _setup_repair(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [
        ("600001", "上交所一", "SSE", 900000000, None),
        ("600002", "上交所二", "SSE", 0, 0),
        ("600003", "上交所三", "SSE", 0, 0),
    ])
    _install_repair_http(monkeypatch, omit={"600003"})
    events: list[tuple[Any, ...]] = []
    _wire_repair_spies(monkeypatch, database_paths, duckdb_store, events)
    rc = repair.main(["--yes"])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 1 and report["status"] == "partial_publication"
    assert report["candidates"] == 3 and report["planned"] == 2 and report["written"] == 2
    assert report["source"]["missing_or_unparsed"] == 1 and report["source"]["failed_batches"] == 0
    assert report["actual"]["source_missing_or_unparsed"] == 1
    assert "source no-value" in report["reason"] and "partial" in report["status"]
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "600001", "total_shares": 900000000, "circ_shares": 800000000},
        {"stock_code": "600002", "total_shares": 500000000, "circ_shares": 400000000},
        {"stock_code": "600003", "total_shares": 0, "circ_shares": 0},
    ]


def test_repair_partial_batch_failure_aborts_before_backup_and_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_repair(monkeypatch, database_paths)
    monkeypatch.setattr(repair, "BATCH", 1)
    _seed_meta(duckdb_store, [("600001", "上交所一", "SSE", 900000000, None), ("600002", "上交所二", "SSE", 0, 0)])
    before = _meta_rows(duckdb_store)
    calls = _install_repair_http(monkeypatch, fail_after=1)
    lock_file = _lock_file(database_paths)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("failed plan must not backup/lock/init schema")

    monkeypatch.setattr(repair, "backup_tables", forbidden)
    monkeypatch.setattr(repair, "init_duckdb_schema", forbidden)
    monkeypatch.setattr(repair, "exclusive_update", forbidden)
    rc = repair.main(["--yes"])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 1 and report["status"] == "incomplete_fetch"
    assert report["candidates"] == 2 and report["planned"] == 1 and report["written"] == 0
    assert report["failed_batches"] == 1 and report["source"]["missing_or_unparsed"] == 1
    assert report["backup"]["executed"] is False
    assert len(calls) == 2
    assert "nothing written" in report["reason"] and "completed" not in report["status"]
    assert not lock_file.exists() and not _backup_dirs(project, "repair-sse-circ")
    assert _meta_rows(duckdb_store) == before


def test_repair_external_same_and_different_value_before_lock_not_blind(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_repair(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "上交所一", "SSE", 900000000, None), ("600002", "上交所二", "SSE", 0, 0)])
    _install_repair_http(monkeypatch)

    def external_change() -> None:
        with duckdb_store.write_connection() as connection:
            connection.execute(
                "UPDATE stock_meta SET total_shares = 900000000, circ_shares = 800000000 WHERE stock_code = '600001'"
            )
            connection.execute(
                "UPDATE stock_meta SET total_shares = 500000000, circ_shares = 123000000 WHERE stock_code = '600002'"
            )

    events: list[tuple[Any, ...]] = []
    _wire_repair_spies(
        monkeypatch, database_paths, duckdb_store, events, confirm_hook=external_change,
    )
    rc = repair.main(["--yes"])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 1 and report["status"] == "partial_write"
    assert report["planned"] == 2 and report["written"] == 1
    assert report["changed_rows"] == 1 and report["changed_fields"] == 1
    assert report["unchanged_at_lock"] == 1 and report["missing_at_lock"] == 0
    assert report["actual"]["locked_candidates"] == 0
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "600001", "total_shares": 900000000, "circ_shares": 800000000},
        {"stock_code": "600002", "total_shares": 500000000, "circ_shares": 400000000},
    ]
    dirs = _backup_dirs(project, "repair-sse-circ")
    assert len(dirs) == 1
    backed_up = _read_parquet(
        duckdb_store, dirs[0] / "stock_meta.parquet", "stock_code, total_shares, circ_shares", "stock_code",
    )
    assert backed_up == [
        {"stock_code": "600001", "total_shares": 900000000, "circ_shares": 800000000},
        {"stock_code": "600002", "total_shares": 500000000, "circ_shares": 123000000},
    ]


def test_repair_external_delete_before_lock_not_blind_and_backup_lacks_deleted_row(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_repair(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "上交所一", "SSE", 900000000, None), ("600002", "上交所二", "SSE", 0, 0)])
    _install_repair_http(monkeypatch)

    def delete_candidate() -> None:
        with duckdb_store.write_connection() as connection:
            connection.execute("DELETE FROM stock_meta WHERE stock_code = '600002'")

    events: list[tuple[Any, ...]] = []
    _wire_repair_spies(
        monkeypatch, database_paths, duckdb_store, events, lock_hook=delete_candidate,
    )
    rc = repair.main(["--yes"])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 1 and report["status"] == "partial_write"
    assert report["planned"] == 2 and report["written"] == 1 and report["missing_at_lock"] == 1
    assert _meta_rows(duckdb_store) == [
        {"stock_code": "600001", "total_shares": 900000000, "circ_shares": 800000000}
    ]
    backup = _read_parquet(
        duckdb_store, _backup_dirs(project, "repair-sse-circ")[0] / "stock_meta.parquet",
        "stock_code, total_shares, circ_shares", "stock_code",
    )
    assert backup == [{"stock_code": "600001", "total_shares": 900000000, "circ_shares": None}]


@pytest.mark.parametrize("stage", ["update", "backup"])
def test_repair_fault_injection_rolls_back_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str], stage: str,
) -> None:
    _assert_isolated_temp(database_paths)
    _root, project = _setup_repair(monkeypatch, database_paths)
    _seed_meta(duckdb_store, [("600001", "上交所一", "SSE", 900000000, None), ("600002", "上交所二", "SSE", 0, 0)])
    before = _meta_rows(duckdb_store)
    _install_repair_http(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _wire_repair_spies(
        monkeypatch, database_paths, duckdb_store, events,
        partial_fail_on="UPDATE stock_meta SET circ_shares" if stage == "update" else "",
        failing_backup=(stage == "backup"),
    )
    rc = repair.main(["--yes"])
    report = _quote_json(capsys.readouterr().out)
    assert rc == 5 and report["status"] == "failed"
    assert report["written"] == 0 and report["committed"] is False and report["rolled_back"] is True
    assert report["schema_init_ran"] is True
    assert "completed" not in report["status"] and "completed" not in report["reason"]
    assert not lock_file.exists()
    assert _meta_rows(duckdb_store) == before
    dirs = _backup_dirs(project, "repair-sse-circ")
    if stage == "backup":
        assert report["backup"]["executed"] is False
    else:
        assert len(dirs) == 1 and (dirs[0] / "stock_meta.parquet").exists()
        backup = _read_parquet(
            duckdb_store, dirs[0] / "stock_meta.parquet", "stock_code, total_shares, circ_shares", "stock_code",
        )
        assert backup == [
            {"stock_code": "600001", "total_shares": 900000000, "circ_shares": None},
            {"stock_code": "600002", "total_shares": 0, "circ_shares": 0},
        ]
