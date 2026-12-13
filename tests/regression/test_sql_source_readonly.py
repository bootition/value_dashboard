"""只读 SQL 来源证明模块的真实形状与反例（task-89）。

覆盖 scripts/_sql_readonly_ast.py 的四类事实：
- SQLite 惰性 getter 的 mode=ro + uri=True；None/RW fallback/多 return 一律失败；
- _cursor 的真实参数是 strict SELECT/只读 PRAGMA；未知/多态/ATTACH/跨 schema 失败；
- DuckDBStore.read_connection 的真实定义审计：RW fallback 不能靠名字/yield 洗白；
- _RawStore(conn) 到字面 import 的 schema.py::init_duckdb_schema 的 fresh-only 链路，
  以及 schema helper 注入 DML/ATTACH/多语句时的失败方向。

运行：./.venv/Scripts/python.exe scripts/scoped_pytest.py \
      tests/regression/test_sql_source_readonly.py -q
"""

from __future__ import annotations

import ast
import json
import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts._sql_readonly_ast import (  # noqa: E402
    STATUS_PROVEN,
    audit_repository,
    prove_duckdb_read_connection,
    prove_schema_init_fresh_store,
    prove_sqlite_lazy_readonly,
    prove_strict_select_cursor,
)


def _parse(source: str, filename: str = "probe.py") -> ast.Module:
    return ast.parse(source, filename=filename)


def _dump(proof) -> str:
    return json.dumps(proof.to_dict(), ensure_ascii=False)


# --------------------------------------------------------------------------- #
# 1. 真实仓库来源形状（live source）
# --------------------------------------------------------------------------- #
def test_repository_sources_prove_expected_facts() -> None:
    proofs = {proof.name: proof for proof in audit_repository(PROJECT_ROOT)}
    assert set(proofs) == {
        "sqlite_lazy_readonly",
        "cursor_strict_select",
        "duckdb_read_connection",
        "fresh_only_schema_init",
    }

    lazy = proofs["sqlite_lazy_readonly"]
    assert lazy.status == STATUS_PROVEN
    assert lazy.owners == ("scripts/export_data_package.py::_Reader.sqlite",)
    assert len(lazy.bindings) == 1
    uri = lazy.bindings[0].sql
    assert uri.kind == "sqlite_uri_mode_ro"
    assert uri.main_only is True
    assert "uri=True" in uri.evidence and "mode=ro" in uri.evidence
    assert any("primary_database_only" in item for item in lazy.evidence)
    assert any("dynamic path" in item for item in lazy.evidence)

    cursor = proofs["cursor_strict_select"]
    assert cursor.status == STATUS_PROVEN
    assert cursor.bindings, "cursor 必须给出真实参数绑定，不能只有名字"
    kinds = {binding.sql.kind for binding in cursor.bindings}
    assert "readonly_pragma" in kinds
    assert kinds <= {"select", "readonly_pragma"}
    assert all(binding.sql.statements == 1 for binding in cursor.bindings)
    assert all(binding.sql.main_only for binding in cursor.bindings)
    assert all(
        binding.parameter_owner == "scripts/export_data_package.py::_Reader._cursor.sql"
        for binding in cursor.bindings
    )
    assert all(binding.callee_line > 0 and binding.caller_line > 0 for binding in cursor.bindings)
    # 真实源码里的 _cursor 同时有 duck 分支；该连接来源未被证明，必须出现在边界里。
    assert any("duck" in item.lower() for item in cursor.evidence)
    assert any("未证明" in item or "caller-owned" in item for item in cursor.evidence)
    assert any("external" in item.lower() or "模块外" in item for item in cursor.boundaries)

    duck = proofs["duckdb_read_connection"]
    assert duck.status == "unsupported"
    assert duck.rejections
    joined = " ".join(duck.rejections)
    assert "RW fallback" in joined
    assert "not allow_same_process_rw" in joined
    assert "不是字面 True" in joined
    # 名字/装饰器/yield 不是证据：证明必须来自真实 connect 参数。
    assert not duck.bindings

    schema = proofs["fresh_only_schema_init"]
    assert schema.status == STATUS_PROVEN
    assert schema.bindings
    script_bindings = [b for b in schema.bindings if b.callee.endswith("store.execute_script")]
    query_bindings = [b for b in schema.bindings if b.callee.endswith("store.read_query")]
    assert script_bindings, "execute_script 的真实参数绑定缺失"
    assert all(binding.sql.kind in {"ddl_script", "ddl"} for binding in script_bindings)
    assert any(binding.sql.statements >= 40 for binding in script_bindings), (
        "真实 DUCKDB_SCHEMA_V1 是多语句 DDL 常量"
    )
    assert len(query_bindings) >= 3
    assert all(binding.sql.kind == "select" for binding in query_bindings)
    assert all(
        binding.parameter_owner.endswith(".sql")
        and "rebuild_duckdb.py::_RawStore" in binding.parameter_owner
        for binding in query_bindings + script_bindings
    )
    assert any("fresh_destination" in item and "dest.exists()" in item for item in schema.evidence)
    assert any("AttributeError" in item for item in schema.evidence), (
        "_assert_simple_identifier 不在 _RawStore 上，必须写清 fail-closed 原因"
    )
    assert any("transaction()" in item for item in schema.boundaries)
    assert any("其它调用方" in item for item in schema.boundaries)


# --------------------------------------------------------------------------- #
# 2. 真实引擎能力反例（临时库，不碰正式库）
# --------------------------------------------------------------------------- #
_LAZY_READER = """
import sqlite3


class _Reader:
    def __init__(self, sqlite_path):
        self._sqlite_path = sqlite_path
        self._sqlite = None

    def close(self):
        if self._sqlite is not None:
            self._sqlite.close()
            self._sqlite = None

    @property
    def sqlite(self):
        if self._sqlite is None:
            if self._sqlite_path is None:
                raise RuntimeError("SQLite backend missing sqlite_path")
            self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)
        return self._sqlite
"""


def _exec_namespace(source: str) -> dict:
    namespace: dict = {}
    exec(compile(source, "<sql_source_readonly_probe>", "exec"), namespace)  # noqa: S102
    return namespace


def test_live_sqlite_mode_ro_and_attach_boundary(tmp_path: Path) -> None:
    database = tmp_path / "probe.sqlite"
    seed = sqlite3.connect(str(database))
    seed.execute("CREATE TABLE probe (x INTEGER)")
    seed.execute("INSERT INTO probe VALUES (1)")
    seed.commit()
    seed.close()

    read_only = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        for sql in ("DELETE FROM probe", "CREATE TABLE another (x INTEGER)"):
            with pytest.raises(sqlite3.OperationalError):
                read_only.execute(sql)
        # mode=ro 只保护主库：ATTACH 能创建另一个文件。证明因此绝不接受跨 schema。
        other = tmp_path / "other.sqlite"
        read_only.execute(f"ATTACH DATABASE '{other}' AS other")
        assert other.exists()
    finally:
        read_only.close()

    namespace = _exec_namespace(_LAZY_READER)
    reader = namespace["_Reader"](database)
    try:
        with pytest.raises(sqlite3.OperationalError):
            reader.sqlite.execute("DELETE FROM probe")
        assert reader.sqlite.execute("SELECT COUNT(*) FROM probe").fetchone() == (1,)
        assert reader.sqlite.execute("PRAGMA table_info(probe)").fetchall()
    finally:
        reader.close()
    # lazy 属性必须是同一个连接对象，不能每次返回新连接或 fallback。
    assert reader.sqlite is reader.sqlite


def test_live_duckdb_read_only_capability(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    import duckdb

    database = tmp_path / "probe.duckdb"
    seed = duckdb.connect(str(database))
    seed.execute("CREATE TABLE probe (x INTEGER)")
    seed.close()
    read_only = duckdb.connect(str(database), read_only=True)
    try:
        with pytest.raises(duckdb.Error):
            read_only.execute("DELETE FROM probe")
        with pytest.raises(duckdb.Error):
            read_only.execute("ATTACH '" + str(tmp_path / "other.duckdb") + "' AS other")
        assert read_only.execute("SELECT COUNT(*) FROM probe").fetchone() == (0,)
    finally:
        read_only.close()


# --------------------------------------------------------------------------- #
# 3. SQLite 惰性属性：接受与反例
# --------------------------------------------------------------------------- #
def _lazy_source(
    connect_line: str, *, extra: str = "", returns: str = "return self._sqlite"
) -> str:
    return (
        "import sqlite3\n\n\n"
        "class _Reader:\n"
        "    def __init__(self, path=None):\n"
        "        self._sqlite_path = path\n"
        "        self._sqlite = None\n\n"
        "    @property\n"
        "    def sqlite(self):\n"
        "        if self._sqlite is None:\n"
        "            if self._sqlite_path is None:\n"
        '                raise RuntimeError("missing")\n'
        f"            {connect_line}\n"
        f"        {returns}\n"
        f"{extra}"
    )


def _lazy_proof(source: str):
    return prove_sqlite_lazy_readonly(
        _parse(source), module="probe.py", class_name="_Reader", property_name="sqlite"
    )


def test_lazy_property_accepts_only_literal_ro_uri() -> None:
    good = _lazy_proof(
        _lazy_source(
            'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)'
        )
    )
    assert good.status == STATUS_PROVEN
    assert good.bindings[0].sql.kind == "sqlite_uri_mode_ro"
    assert good.bindings[0].sql.main_only is True
    assert any("primary_database_only" in item for item in good.evidence)

    literal = _lazy_proof(
        _lazy_source('self._sqlite = sqlite3.connect("file:C:/tmp/probe.sqlite?mode=ro", uri=True)')
    )
    assert literal.status == STATUS_PROVEN
    assert any("dynamic path" not in item for item in literal.evidence)

    missing_uri = _lazy_proof(
        _lazy_source('self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro")')
    )
    assert missing_uri.status == "unsupported"
    assert any("uri=True" in item or "readonly" in item for item in missing_uri.rejections)


@pytest.mark.parametrize(
    "connect_line",
    [
        'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=rw", uri=True)',
        'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=rwc", uri=True)',
        "self._sqlite = sqlite3.connect(self._sqlite_path)",
        'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}", uri=True)',
        'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro&mode=rw", uri=True)',
    ],
)
def test_lazy_property_rejects_rw_and_malformed_uri(connect_line: str) -> None:
    proof = _lazy_proof(_lazy_source(connect_line))
    assert proof.status == "unsupported", connect_line
    assert proof.rejections


def test_lazy_property_rejects_none_and_unprovable_fallbacks() -> None:
    none_return = _lazy_proof(
        _lazy_source(
            'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)',
            returns="return None",
        )
    )
    assert none_return.status == "unsupported"

    or_fallback = _lazy_proof(
        _lazy_source(
            'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)',
            returns='return self._sqlite or sqlite3.connect(f"file:{self._sqlite_path}?mode=rw", uri=True)',
        )
    )
    assert or_fallback.status == "unsupported"

    try_fallback = _lazy_proof(
        _lazy_source(
            'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)',
            extra=(
                "\n"
                "    def reopen(self):\n"
                "        try:\n"
                '            self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)\n'
                "        except Exception:\n"
                "            self._sqlite = sqlite3.connect(self._sqlite_path)\n"
            ),
        )
    )
    assert try_fallback.status == "unsupported"
    assert any("non-None assignment" in item for item in try_fallback.rejections)

    rebinding = _lazy_proof(
        _lazy_source(
            'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)',
            extra=(
                "\n"
                "    def rebind(self):\n"
                "        self._sqlite = None\n"
                "        self._sqlite = sqlite3.connect(self._sqlite_path)\n"
            ),
        )
    )
    assert rebinding.status == "unsupported"


def test_lazy_property_setter_is_unsupported() -> None:
    source = (
        "import sqlite3\n\n\n"
        "class _Reader:\n"
        "    def __init__(self):\n"
        "        self._sqlite = None\n\n"
        "    @property\n"
        "    def sqlite(self):\n"
        "        if self._sqlite is None:\n"
        '            self._sqlite = sqlite3.connect("file:probe.sqlite?mode=ro", uri=True)\n'
        "        return self._sqlite\n\n"
        "    @sqlite.setter\n"
        "    def sqlite(self, value):\n"
        "        self._sqlite = value\n"
    )
    proof = _lazy_proof(source)
    assert proof.status == "unsupported"
    assert any("setter" in item for item in proof.rejections)


# --------------------------------------------------------------------------- #
# 4. _cursor：严格 SQL 参数
# --------------------------------------------------------------------------- #
_CURSOR_TEMPLATE = """
import sqlite3


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


class _Reader:
    def __init__(self, backend="sqlite", duck=None, sqlite_path=None):
        self.backend = backend
        self._duck = duck
        self._sqlite_path = sqlite_path
        self._sqlite = None

    @property
    def sqlite(self):
        if self._sqlite is None:
            if self._sqlite_path is None:
                raise RuntimeError("SQLite backend missing sqlite_path")
            self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)
        return self._sqlite

    def _cursor(self, sql):
        return self.sqlite.execute(sql) if self.backend == "sqlite" else self._duck.execute(sql)

    def row(self, sql):
        fetched = self._cursor(sql).fetchone()
        return (None,) if fetched is None else tuple(fetched)

    def rows(self, sql):
        return [tuple(item) for item in self._cursor(sql).fetchall()]

    def scalar(self, sql):
        return self.row(sql)[0]

    def columns(self, table):
        pragma = f"PRAGMA table_info({_quoted(table)})"
        return [str(item[1]) for item in self._cursor(pragma).fetchall()]


def use(reader: _Reader):
    return reader.rows("SELECT 1")
"""


def _cursor_source(extra: str) -> str:
    return _CURSOR_TEMPLATE + "\n\n" + extra + "\n"


def _cursor_proof(source: str):
    return prove_strict_select_cursor(
        _parse(source), module="probe.py", class_name="_Reader", method_name="_cursor"
    )


def test_cursor_proves_literal_select_pragma_and_quoted_helper() -> None:
    proof = _cursor_proof(
        _cursor_source(
            "def calls(reader: _Reader):\n"
            '    a = reader.rows(\'SELECT "trade_date" FROM "trading_dates"\')\n'
            "    b = reader.columns('trading_dates')\n"
            "    c = reader.row(f\"SELECT COUNT(*) FROM {_quoted('probe')}\")\n"
            '    d = reader.scalar(f"SELECT MAX(\\"report_date\\") FROM {_quoted(\'probe\')}")\n'
            "    return a, b, c, d\n"
        )
    )
    assert proof.status == STATUS_PROVEN, proof.rejections
    assert len(proof.bindings) >= 4
    assert {binding.sql.kind for binding in proof.bindings} == {"select", "readonly_pragma"}
    assert all(binding.sql.main_only and binding.sql.statements == 1 for binding in proof.bindings)
    assert all(binding.parameter_owner.endswith("_cursor.sql") for binding in proof.bindings)
    assert any("quoting helper" in item for item in proof.evidence)
    assert any("external" in item.lower() or "模块外" in item for item in proof.boundaries)


def test_cursor_rejects_unknown_attach_cross_schema_and_multistatement() -> None:
    unknown = _cursor_proof(
        _cursor_source("def calls(reader: _Reader, sql):\n    return reader.rows(sql)\n")
    )
    assert unknown.status == "unsupported"
    assert any("not resolvable" in item for item in unknown.rejections)

    attach = _cursor_proof(
        _cursor_source(
            "def calls(reader: _Reader):\n"
            "    return reader.rows(\"ATTACH DATABASE 'other.sqlite' AS other\")\n"
        )
    )
    assert attach.status == "unsupported"
    assert any("attach" in item.lower() for item in attach.rejections)

    other_schema = _cursor_proof(
        _cursor_source(
            "def calls(reader: _Reader):\n    return reader.rows('SELECT * FROM other.tbl')\n"
        )
    )
    assert other_schema.status == "unsupported"
    assert any("non-main schema" in item for item in other_schema.rejections)

    multistatement = _cursor_proof(
        _cursor_source(
            "def calls(reader: _Reader):\n    return reader.rows('SELECT 1; SELECT 2')\n"
        )
    )
    assert multistatement.status == "unsupported"

    write_pragma = _cursor_proof(
        _cursor_source(
            "def calls(reader: _Reader):\n    return reader._cursor('PRAGMA journal_mode=WAL')\n"
        )
    )
    assert write_pragma.status == "unsupported"
    assert any("PRAGMA" in item for item in write_pragma.rejections)

    getattr_call = _cursor_proof(
        _cursor_source(
            "def calls(reader: _Reader):\n    return getattr(reader, 'rows')('SELECT 1')\n"
        )
    )
    assert getattr_call.status == "unsupported"


def test_cursor_rejects_when_sqlite_property_has_rw_fallback() -> None:
    rw_source = _CURSOR_TEMPLATE.replace(
        'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)',
        'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=rw", uri=True)',
    )
    proof = _cursor_proof(
        rw_source + "\n\ndef calls(reader: _Reader):\n    return reader.rows('SELECT 1')\n"
    )
    assert proof.status == "unsupported"
    assert any("sqlite receiver" in item or "mode=ro" in item for item in proof.rejections)


# --------------------------------------------------------------------------- #
# 5. DuckDB read_connection：真实定义审计
# --------------------------------------------------------------------------- #
_DUCK_MODULE_TEMPLATE = """
from __future__ import annotations

import duckdb


def _store_connect(database, *args, **kwargs):
    return duckdb.connect(database, *args, **kwargs)


class DuckDBStore:
    def __init__(self, path):
        self._db_path = path

    def read_connection(self):
        conn, read_only = self._open_read_connection()
        try:
            yield conn
        finally:
            conn.close()

    def _open_read_connection(self):
        __RO_CONNECT__
        return conn, True
"""


def _duck_project(tmp_path: Path, read_connect: str) -> Path:
    module_dir = tmp_path / "app" / "core" / "storage"
    module_dir.mkdir(parents=True, exist_ok=True)
    module = _DUCK_MODULE_TEMPLATE.replace("__RO_CONNECT__", read_connect)
    (module_dir / "duckdb_store.py").write_text(module, encoding="utf-8")
    return tmp_path


def _duck_proof(tmp_path: Path, read_connect: str):
    root = _duck_project(tmp_path, read_connect)
    caller = _parse(
        "from app.core.storage.duckdb_store import DuckDBStore\n\n"
        "def run(store):\n"
        "    return store.read_connection()\n"
    )
    return prove_duckdb_read_connection(caller, caller_module="scripts/probe.py", project_root=root)


def test_duckdb_read_connection_proves_only_literal_true(tmp_path: Path) -> None:
    proven = _duck_proof(tmp_path, "conn = _store_connect(str(self._db_path), read_only=True)")
    assert proven.status == STATUS_PROVEN
    assert proven.bindings and proven.bindings[0].sql.kind == "duckdb_read_only_connect"

    fallback = _duck_proof(
        tmp_path,
        "allow_same_process_rw = False\n"
        "        conn = _store_connect(str(self._db_path), read_only=not allow_same_process_rw)",
    )
    assert fallback.status == "unsupported"
    assert any("RW fallback" in item for item in fallback.rejections)
    assert any("not allow_same_process_rw" in item for item in fallback.rejections)
    # 名字/yield/装饰器都不算证据：没有字面 True 就绝不能给 binding。
    assert not fallback.bindings


def test_duckdb_read_connection_requires_literal_import(tmp_path: Path) -> None:
    root = _duck_project(tmp_path, "pass")
    caller = _parse("def run(store):\n    return store.read_connection()\n")
    proof = prove_duckdb_read_connection(
        caller, caller_module="scripts/probe.py", project_root=root
    )
    assert proof.status == "unsupported"
    assert any("literal" in item for item in proof.rejections)


# --------------------------------------------------------------------------- #
# 6. _RawStore -> init_duckdb_schema（fresh-only）
# --------------------------------------------------------------------------- #
_SCHEMA_MODULE = '''
from __future__ import annotations

DUCKDB_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS alpha (x INTEGER);
CREATE TABLE IF NOT EXISTS beta (y TEXT);
"""


def init_duckdb_schema(store):
    store.execute_script(DUCKDB_SCHEMA_V1)
    with store.transaction() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS gamma (z INTEGER)")
    rows = store.read_query("SELECT 1 FROM alpha")
    if rows:
        store.execute_script(DUCKDB_SCHEMA_V1)
'''


def _schema_project(tmp_path: Path, schema_source: str = _SCHEMA_MODULE) -> Path:
    schema_dir = tmp_path / "app" / "core" / "storage"
    schema_dir.mkdir(parents=True, exist_ok=True)
    (schema_dir / "schema.py").write_text(schema_source, encoding="utf-8")
    return tmp_path


_CALLER_TEMPLATE = """
import argparse
from pathlib import Path

import duckdb


def _connect(path, read_only=False):
    config = {"memory_limit": "2GB"}
    return duckdb.connect(str(path), read_only=read_only, config=config)


def cmd_import(args):
    src = Path(args.src)
    dest = Path(args.dest)
    __GUARD__
    import contextlib

    from app.core.storage.schema import init_duckdb_schema

    dest.parent.mkdir(parents=True, exist_ok=True)

    class _RawStore:
        def __init__(self, conn):
            self.conn = conn

        def execute_script(self, sql):
            self.conn.execute(sql)

        def read_query(self, sql, params=None):
            return self.conn.execute(sql, params or []).fetchall()

        @contextlib.contextmanager
        def transaction(self):
            yield self.conn

        @contextlib.contextmanager
        def write_connection(self):
            yield self.conn

    conn = _connect(dest, read_only=False)
    __BEFORE_CALL__
    init_duckdb_schema(_RawStore(conn))
    return src
"""


def _schema_caller(
    *,
    guard: str = "if dest.exists():\n        raise SystemExit('refusing to overwrite')",
    before: str = "",
) -> ast.Module:
    return _parse(_CALLER_TEMPLATE.replace("__GUARD__", guard).replace("__BEFORE_CALL__", before))


def _schema_proof(tmp_path: Path, caller: ast.Module, schema_source: str = _SCHEMA_MODULE):
    root = _schema_project(tmp_path, schema_source)
    return prove_schema_init_fresh_store(
        caller, caller_module="scripts/rebuild_probe.py", project_root=root
    )


def test_schema_fresh_only_chain_proves_ddl_and_read_query(tmp_path: Path) -> None:
    proof = _schema_proof(tmp_path, _schema_caller())
    assert proof.status == STATUS_PROVEN, proof.rejections
    scripts = [b for b in proof.bindings if b.callee.endswith("store.execute_script")]
    reads = [b for b in proof.bindings if b.callee.endswith("store.read_query")]
    assert scripts and reads
    assert all(binding.sql.kind == "ddl_script" for binding in scripts)
    assert scripts[0].sql.statements == 2
    assert all(binding.sql.kind == "select" for binding in reads)
    assert any("fresh_destination" in item for item in proof.evidence)
    assert any("pass through" in item or "pass-through" in item for item in proof.evidence)
    assert any("transaction()" in item for item in proof.boundaries)
    # binding 必须带真实 callee/parameter owner，而不是字符串名字。
    assert all("_RawStore" in binding.parameter_owner for binding in proof.bindings)
    assert all(binding.callee_line > 0 for binding in proof.bindings)


def test_schema_rejects_existing_destination_and_guard_after_connect(tmp_path: Path) -> None:
    no_guard = _schema_proof(tmp_path, _schema_caller(guard="pass"))
    assert no_guard.status == "unsupported"
    assert any("dest.exists()" in item for item in no_guard.rejections)

    late = _schema_caller(
        guard="pass", before="if dest.exists():\n        raise SystemExit('late')"
    )
    late_proof = _schema_proof(tmp_path, late)
    assert late_proof.status == "unsupported"


def test_schema_rejects_dangerous_dml_injected_in_helper(tmp_path: Path) -> None:
    injected = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        '    rows = store.read_query("SELECT 1 FROM alpha")\n    _inject(store)',
    ).replace(
        "def init_duckdb_schema(store):",
        "def _inject(store):\n"
        '    store.execute_script("DELETE FROM price_daily_raw")\n\n\n'
        "def init_duckdb_schema(store):",
    )
    proof = _schema_proof(tmp_path, _schema_caller(), injected)
    assert proof.status == "unsupported"
    assert any("dml" in item for item in proof.rejections)

    attach = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        '    rows = store.read_query("SELECT 1 FROM alpha")\n'
        "    store.execute_script(\"ATTACH DATABASE 'other.duckdb' AS other\")",
    )
    attach_proof = _schema_proof(tmp_path, _schema_caller(), attach)
    assert attach_proof.status == "unsupported"
    assert any("attach" in item for item in attach_proof.rejections)

    multi = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        '    rows = store.read_query("SELECT 1 FROM alpha")\n'
        '    store.execute_script("CREATE TABLE t (x INTEGER); DELETE FROM alpha")',
    )
    multi_proof = _schema_proof(tmp_path, _schema_caller(), multi)
    assert multi_proof.status == "unsupported"

    bad_read = _SCHEMA_MODULE.replace(
        'store.read_query("SELECT 1 FROM alpha")',
        'store.read_query("DELETE FROM alpha")',
    )
    bad_read_proof = _schema_proof(tmp_path, _schema_caller(), bad_read)
    assert bad_read_proof.status == "unsupported"


def test_schema_rejects_schema_mismatch_store_rewrite_and_unknown_callee(tmp_path: Path) -> None:
    rewritten = (
        _CALLER_TEMPLATE.replace(
            "        def execute_script(self, sql):\n            self.conn.execute(sql)",
            "        def execute_script(self, sql):\n"
            '            self.conn.execute(sql + "; DROP TABLE alpha")',
        )
        .replace(
            "__GUARD__",
            "if dest.exists():\n        raise SystemExit('refusing to overwrite')",
        )
        .replace("__BEFORE_CALL__", "")
    )
    proof = _schema_proof(tmp_path, _parse(rewritten))
    assert proof.status == "unsupported"
    assert any("execute_script" in item for item in proof.rejections)

    dynamic = (
        _CALLER_TEMPLATE.replace(
            "        def __init__(self, conn):\n            self.conn = conn",
            "        def __init__(self, conn):\n            self.conn = conn\n\n"
            "        def __getattr__(self, name):\n            raise AttributeError(name)",
        )
        .replace(
            "__GUARD__",
            "if dest.exists():\n        raise SystemExit('refusing to overwrite')",
        )
        .replace("__BEFORE_CALL__", "")
    )
    dynamic_proof = _schema_proof(tmp_path, _parse(dynamic))
    assert dynamic_proof.status == "unsupported"

    wrong_import = _parse(
        "from app.core.storage.other_schema import init_duckdb_schema\n\n"
        "def run(store):\n    return init_duckdb_schema(store)\n"
    )
    wrong_proof = _schema_proof(tmp_path, wrong_import)
    assert wrong_proof.status == "unsupported"
    assert any("literal import" in item for item in wrong_proof.rejections)


# --------------------------------------------------------------------------- #
# 7. facts 可消费性与“不只是字符串绿”
# --------------------------------------------------------------------------- #
def test_proof_facts_are_structured_for_main_scanner() -> None:
    proofs = audit_repository(PROJECT_ROOT)
    payload = json.loads(json.dumps([proof.to_dict() for proof in proofs], ensure_ascii=False))
    assert all(
        {"name", "status", "owners", "bindings", "evidence", "rejections"} <= set(item)
        for item in payload
    )
    for proof in proofs:
        if proof.status == STATUS_PROVEN:
            assert proof.bindings or proof.evidence
        else:
            assert proof.rejections, f"{proof.name}: unsupported 必须给原因"

    # 仅仅名字/注释/字符串里出现 readonly/Query 不能产生 binding。
    sneaky = (
        "def _quoted(name):\n"
        "    return '\"' + name.replace('\"', '\"\"') + '\"'\n\n"
        "class _Reader:\n"
        "    def __init__(self, path=None):\n"
        "        self._sqlite_path = path\n"
        "        self._sqlite = None\n\n"
        "    @property\n"
        "    def sqlite(self):\n"
        "        # readonly mode=ro uri=True Query 注释不是证据\n"
        "        self._sqlite = sqlite3.connect(self._sqlite_path)\n"
        "        return self._sqlite\n\n"
        "    def _cursor(self, sql):\n"
        "        return self.sqlite.execute(sql)\n\n"
        "def use(reader: _Reader):\n"
        "    return reader._cursor('SELECT 1')\n"
    )
    source = "import sqlite3\n\n\n" + sneaky
    lazy = _lazy_proof(source)
    assert lazy.status == "unsupported"
    cursor = _cursor_proof(source)
    assert cursor.status == "unsupported"
    assert cursor.rejections and lazy.rejections
