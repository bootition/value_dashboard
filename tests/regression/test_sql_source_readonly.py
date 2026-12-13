"""只读 SQL 来源证明模块的真实形状与反例（task-89，task-92 REJECT 回修）。

覆盖 scripts/_sql_readonly_ast.py 的四类事实与 fail-closed 回归：
- SQLite 只读必须绑定真实审计过的工厂 body（as_uri + mode=ro + uri=True + query_only），
  动态 f"file:{path}?mode=ro" 可被 path 中的 ?/# 改成 RW（临时库真实写入复现）；
- _cursor 只接受真实 date/datetime 的 isoformat、同引号 replace 的 _quoted、唯一类身份；
- DuckDBStore.read_connection 的真实定义审计：RW fallback 不靠名字/yield 洗白；
- _RawStore(conn) 到 schema.init 的 fresh-only 链路：穷尽 transaction/write_connection
  的 literal DDL/DML facts（target/schema/bounded WHERE/permission），未知与边界风险 unsupported。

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

from app.core.storage.sqlite_store import open_readonly_sqlite  # noqa: E402
from scripts._sql_readonly_ast import (  # noqa: E402
    STATUS_PROVEN,
    audit_repository,
    prove_duckdb_read_connection,
    prove_schema_init_fresh_store,
    prove_sqlite_lazy_readonly,
    prove_strict_select_cursor,
    readonly_sql_fact,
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
    factory = lazy.bindings[0]
    assert factory.callee == "app.core.storage.sqlite_store::open_readonly_sqlite"
    assert factory.sql.kind == "sqlite_factory_readonly"
    assert factory.sql.main_only is True
    assert "as_uri" in factory.sql.evidence
    assert "query_only" in factory.sql.evidence.lower()
    assert "primary_database_only" in factory.sql.permissions

    cursor = proofs["cursor_strict_select"]
    assert cursor.status == STATUS_PROVEN
    assert len(cursor.bindings) >= 8
    assert {b.sql.kind for b in cursor.bindings} <= {"select", "readonly_pragma"}
    assert all(b.sql.statements == 1 and b.sql.main_only for b in cursor.bindings)
    assert all(b.parameter_owner.endswith("_cursor.sql") for b in cursor.bindings)
    assert any("duck" in item.lower() for item in cursor.evidence)
    assert any("未证明" in item for item in cursor.evidence)
    assert any("模块外" in item or "file-local" in item for item in cursor.boundaries)

    duck = proofs["duckdb_read_connection"]
    assert duck.status == "unsupported"
    joined = " ".join(duck.rejections)
    assert "RW fallback" in joined and "not allow_same_process_rw" in joined
    assert not duck.bindings

    schema = proofs["fresh_only_schema_init"]
    assert schema.status == STATUS_PROVEN, schema.rejections
    dml = [b for b in schema.bindings if b.sql.kind == "dml"]
    ddl = [b for b in schema.bindings if b.sql.kind == "ddl"]
    scripts = [b for b in schema.bindings if b.sql.kind == "ddl_script"]
    queries = [b for b in schema.bindings if b.sql.kind == "select"]
    assert len(dml) == 55, f"真实 schema transaction 体应穷尽 55 条 literal DML，实得 {len(dml)}"
    assert ddl and scripts and queries
    assert all(b.sql.targets for b in dml), "每条 DML 必须有真实 target fact"
    assert all(b.sql.main_only for b in dml), "每条 DML 必须只指向 main schema"
    for binding in dml:
        if binding.sql.operation in {"update", "delete"}:
            assert binding.sql.has_where, (
                f"{binding.caller_line}: {binding.sql.operation} 缺 bounded WHERE"
            )
        assert "fresh_destination" in binding.sql.permissions
    assert any("audited" in item and "literal conn statements" in item for item in schema.evidence)
    assert any("fresh_destination" in item and "dest.exists()" in item for item in schema.evidence)
    assert any("transaction()" in item for item in schema.boundaries)


# --------------------------------------------------------------------------- #
# 2. 真实 SQLite 能力与 URI 转义（reviewer 的 RW 注入反例）
# --------------------------------------------------------------------------- #
def test_readonly_factory_blocks_uri_injection_with_real_write(tmp_path: Path) -> None:
    database = tmp_path / "probe.sqlite"
    seed = sqlite3.connect(str(database))
    seed.execute("CREATE TABLE probe (x INTEGER)")
    seed.execute("INSERT INTO probe VALUES (1)")
    seed.commit()
    seed.close()

    # 合法路径：as_uri() 连接仍然只读、query_only 生效。
    read_only = open_readonly_sqlite(database)
    try:
        with pytest.raises(sqlite3.OperationalError):
            read_only.execute("DELETE FROM probe")
        assert read_only.execute("SELECT COUNT(*) FROM probe").fetchone() == (1,)
        assert read_only.execute("PRAGMA query_only").fetchone() == (1,)
    finally:
        read_only.close()

    # 合法但含 URI 分隔符文件名的路径：as_uri() percent-encode 后仍能只读打开。
    weird = tmp_path / "probe # 中文.sqlite"
    seed = sqlite3.connect(str(weird))
    seed.execute("CREATE TABLE probe (x INTEGER)")
    seed.execute("INSERT INTO probe VALUES (7)")
    seed.commit()
    seed.close()
    escaped = open_readonly_sqlite(weird)
    try:
        assert escaped.execute("SELECT * FROM probe").fetchall() == [(7,)]
        with pytest.raises(sqlite3.OperationalError):
            escaped.execute("DELETE FROM probe")
    finally:
        escaped.close()

    # 攻击路径：path 本身带 ?mode=rw&，动态 f-string 拼接会真的变成可写连接。
    attack_path = Path(str(database) + "?mode=rw&")
    vulnerable = sqlite3.connect(f"file:{attack_path}?mode=ro", uri=True)
    try:
        vulnerable.execute("INSERT INTO probe VALUES (99)")
        vulnerable.commit()
    finally:
        vulnerable.close()
    assert sqlite3.connect(str(database)).execute("SELECT COUNT(*) FROM probe").fetchone() == (2,)

    # 同一恶意 path 交给工厂：as_uri() 把 ? 转义成路径字符，只能打开另一个
    # 不存在的文件（mode=ro 失败），绝不会回落到已存在的正式库并可写。
    try:
        hijack = open_readonly_sqlite(attack_path)
    except sqlite3.OperationalError:
        pass
    else:
        try:
            with pytest.raises(sqlite3.OperationalError):
                hijack.execute("DELETE FROM probe")
        finally:
            hijack.close()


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
    finally:
        read_only.close()


# --------------------------------------------------------------------------- #
# 3. SQLite 惰性属性：只接受审计过的工厂或字面 URI
# --------------------------------------------------------------------------- #
def _lazy_source(assign: str, *, extra: str = "", returns: str = "return self._sqlite") -> str:
    return (
        "import sqlite3\n\n"
        "from app.core.storage.sqlite_store import open_readonly_sqlite\n\n\n"
        "class _Reader:\n"
        "    def __init__(self, path=None):\n"
        "        self._sqlite_path = path\n"
        "        self._sqlite = None\n\n"
        "    @property\n"
        "    def sqlite(self):\n"
        "        if self._sqlite is None:\n"
        "            if self._sqlite_path is None:\n"
        '                raise RuntimeError("missing")\n'
        f"            {assign}\n"
        f"        {returns}\n"
        f"{extra}"
    )


def _lazy_proof(source: str):
    return prove_sqlite_lazy_readonly(
        _parse(source),
        module="probe.py",
        class_name="_Reader",
        property_name="sqlite",
        project_root=PROJECT_ROOT,
    )


def _lazy_proof_at(source: str, root: Path):
    return prove_sqlite_lazy_readonly(
        _parse(source),
        module="probe.py",
        class_name="_Reader",
        property_name="sqlite",
        project_root=root,
    )


def test_lazy_property_accepts_factory_or_literal_uri_only() -> None:
    factory = _lazy_proof(_lazy_source("self._sqlite = open_readonly_sqlite(self._sqlite_path)"))
    assert factory.status == STATUS_PROVEN, factory.rejections
    assert factory.bindings[0].sql.kind == "sqlite_factory_readonly"
    assert factory.bindings[0].callee.endswith("::open_readonly_sqlite")

    literal = _lazy_proof(
        _lazy_source('self._sqlite = sqlite3.connect("file:/tmp/probe.sqlite?mode=ro", uri=True)')
    )
    assert literal.status == STATUS_PROVEN
    assert literal.bindings[0].sql.kind == "sqlite_uri_mode_ro"

    # 动态 f-string 没有 as_uri builder：可被 path 内 ? 改 RW，必须 unsupported。
    dynamic = _lazy_proof(
        _lazy_source(
            'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", uri=True)'
        )
    )
    assert dynamic.status == "unsupported"
    assert dynamic.rejections

    # sqlite3.connect 的 read_only/unknown kw 是 TypeError，不算只读证明。
    read_only_kw = _lazy_proof(
        _lazy_source(
            'self._sqlite = sqlite3.connect(f"file:{self._sqlite_path}?mode=ro", '
            "uri=True, read_only=True)"
        )
    )
    assert read_only_kw.status == "unsupported"

    # duckdb.connect(read_only=True) 不能冒充 sqlite lazy 证明。
    duck_getter = (
        "import duckdb\n\n\n"
        "class _Reader:\n"
        "    def __init__(self, path):\n"
        "        self._sqlite_path = path\n"
        "        self._sqlite = None\n\n"
        "    @property\n"
        "    def sqlite(self):\n"
        "        if self._sqlite is None:\n"
        "            self._sqlite = duckdb.connect(str(self._sqlite_path), read_only=True)\n"
        "        return self._sqlite\n"
    )
    duck_proof = _lazy_proof(duck_getter)
    assert duck_proof.status == "unsupported"
    assert not duck_proof.bindings


def test_lazy_property_rejects_none_and_unprovable_fallbacks() -> None:
    or_fallback = _lazy_proof(
        _lazy_source(
            "self._sqlite = open_readonly_sqlite(self._sqlite_path)",
            returns="return self._sqlite or sqlite3.connect(self._sqlite_path)",
        )
    )
    assert or_fallback.status == "unsupported"

    try_fallback = _lazy_proof(
        _lazy_source(
            "self._sqlite = open_readonly_sqlite(self._sqlite_path)",
            extra=(
                "\n"
                "    def reopen(self):\n"
                "        try:\n"
                "            self._sqlite = open_readonly_sqlite(self._sqlite_path)\n"
                "        except Exception:\n"
                "            self._sqlite = sqlite3.connect(self._sqlite_path)\n"
            ),
        )
    )
    assert try_fallback.status == "unsupported"
    assert any("non-None assignment" in item for item in try_fallback.rejections)

    none_return = _lazy_proof(
        _lazy_source(
            "self._sqlite = open_readonly_sqlite(self._sqlite_path)",
            returns="return None",
        )
    )
    assert none_return.status == "unsupported"


def test_factory_body_mutations_are_not_green(tmp_path: Path) -> None:
    module_dir = tmp_path / "app" / "core" / "storage"
    module_dir.mkdir(parents=True)
    base = (
        "from __future__ import annotations\n\n"
        "import sqlite3\n"
        "from pathlib import Path\n\n\n"
        "def open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:\n"
        "{uri}\n"
        "    conn = sqlite3.connect(uri, uri=True)\n"
        "{pragma}\n"
        "    return conn\n"
    )
    (module_dir / "sqlite_store.py").write_text(
        base.replace(
            "{uri}",
            '    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"',
        ).replace("{pragma}", '    conn.execute("PRAGMA query_only=ON")'),
        encoding="utf-8",
    )
    good = _lazy_proof_at(
        _lazy_source("self._sqlite = open_readonly_sqlite(self._sqlite_path)"), tmp_path
    )
    assert good.status == STATUS_PROVEN, good.rejections

    (module_dir / "sqlite_store.py").write_text(
        base.replace("{uri}", '    uri = f"file:{db_path}?mode=ro"').replace(
            "{pragma}", '    conn.execute("PRAGMA query_only=ON")'
        ),
        encoding="utf-8",
    )
    no_as_uri = _lazy_proof_at(
        _lazy_source("self._sqlite = open_readonly_sqlite(self._sqlite_path)"), tmp_path
    )
    assert no_as_uri.status == "unsupported"

    (module_dir / "sqlite_store.py").write_text(
        base.replace(
            "{uri}",
            '    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"',
        ).replace("{pragma}", '    conn.execute("PRAGMA query_only=OFF")'),
        encoding="utf-8",
    )
    no_query_only = _lazy_proof_at(
        _lazy_source("self._sqlite = open_readonly_sqlite(self._sqlite_path)"), tmp_path
    )
    assert no_query_only.status == "unsupported"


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
            self._sqlite = open_readonly_sqlite(self._sqlite_path)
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

    def columns(self, table: str) -> list[str]:
        pragma = f"PRAGMA table_info({_quoted(table)})"
        return [str(item[1]) for item in self._cursor(pragma).fetchall()]


class Sibling:
    def rows(self, sql):
        return sql


def use(reader: _Reader):
    return reader.rows("SELECT 1")
"""


def _cursor_source(extra: str, *, helper: str = "") -> str:
    source = _CURSOR_TEMPLATE.replace(
        "import sqlite3\n",
        "import sqlite3\n\nfrom app.core.storage.sqlite_store import open_readonly_sqlite\n",
        1,
    )
    if helper:
        source = source.replace("def _quoted(name):\n", helper, 1)
    return source + "\n\n" + extra + "\n"


def _cursor_proof(source: str):
    return prove_strict_select_cursor(
        _parse(source),
        module="probe.py",
        class_name="_Reader",
        method_name="_cursor",
        project_root=PROJECT_ROOT,
    )


def test_cursor_proves_literal_select_pragma_quoted_helper() -> None:
    proof = _cursor_proof(
        _cursor_source(
            "def calls(reader: _Reader):\n"
            "    a = reader.rows('SELECT 1')\n"
            "    b = reader.columns('t')\n"
            "    c = reader.row(f\"SELECT COUNT(*) FROM {_quoted('probe')}\")\n"
            "    return a, b, c\n"
        )
    )
    assert proof.status == STATUS_PROVEN, proof.rejections
    assert {binding.sql.kind for binding in proof.bindings} == {"select", "readonly_pragma"}
    assert all(binding.sql.main_only for binding in proof.bindings)


def test_cursor_isoformat_requires_real_date_receiver() -> None:
    evil = _cursor_source(
        "class Evil:\n"
        "    def isoformat(self):\n"
        '        return "x\'; DELETE FROM probe; --"\n\n\n'
        "def calls(reader: _Reader):\n"
        "    evil = Evil()\n"
        "    return reader.rows(f\"SELECT '{evil.isoformat()}'\")\n"
    )
    malicious = _cursor_proof(evil)
    assert malicious.status == "unsupported"
    assert any("unknown" in item.lower() for item in malicious.rejections)

    real_date = _cursor_source(
        "from datetime import date\n\n\n"
        "def calls(reader: _Reader):\n"
        "    day = date.fromisoformat('2025-03-31')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    proven = _cursor_proof(real_date)
    assert proven.status == STATUS_PROVEN, proven.rejections


def test_cursor_quoted_helper_requires_same_quote_and_no_shadow() -> None:
    mismatch = _cursor_source(
        "def _quoted(name):\n"
        "    return '\"' + name.replace(\"'\", \"''\") + '\"'\n\n\n"
        "def calls(reader: _Reader):\n"
        "    return reader.rows(f\"SELECT * FROM {_quoted('probe')}\")\n",
        helper="",
    )
    # 这里覆盖模板里的 helper 定义：replace 的 quote 与 wrap quote 不同。
    mismatch = mismatch.replace(
        "def _quoted(name):\n    return '\"' + name.replace('\"', '\"\"') + '\"'",
        "def _quoted(name):\n    return '\"' + name.replace(\"'\", \"''\") + '\"'",
    )
    proof = _cursor_proof(mismatch)
    assert proof.status == "unsupported"

    lambda_shadow = _cursor_source(
        "_quoted = lambda name: name\n\n\n"
        "def calls(reader: _Reader):\n"
        "    return reader.rows(f\"SELECT * FROM {_quoted('probe')}\")\n"
    )
    assert _cursor_proof(lambda_shadow).status == "unsupported"


def test_cursor_ignores_sibling_class_and_rejects_unknown_receiver() -> None:
    sibling = _cursor_source(
        "def calls(reader: _Reader, other: Sibling):\n"
        "    a = reader.rows('SELECT 1')\n"
        "    b = other.rows('DELETE FROM probe')\n"
        "    return a, b\n"
    )
    proof = _cursor_proof(sibling)
    assert proof.status == STATUS_PROVEN, proof.rejections
    assert all(binding.sql.kind in {"select", "readonly_pragma"} for binding in proof.bindings)

    unknown = _cursor_source("def calls(reader):\n    return reader.rows('SELECT 1')\n")
    unknown_proof = _cursor_proof(unknown)
    assert unknown_proof.status == "unsupported"
    assert any("receiver identity unknown" in item for item in unknown_proof.rejections)


def test_cursor_rejects_unknown_attach_cross_schema_multistatement() -> None:
    for label, call in (
        ("unknown", "reader.rows(sql)"),
        ("attach", "reader.rows(\"ATTACH DATABASE 'other.sqlite' AS other\")"),
        ("schema", "reader.rows('SELECT * FROM other.tbl')"),
        ("multi", "reader.rows('SELECT 1; SELECT 2')"),
        ("pragma", "reader._cursor('PRAGMA journal_mode=WAL')"),
    ):
        source = _cursor_source("def calls(reader: _Reader, sql):\n    return " + call + "\n")
        proof = _cursor_proof(source)
        assert proof.status == "unsupported", label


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


def _duck_proof(tmp_path: Path, read_connect: str):
    module_dir = tmp_path / "app" / "core" / "storage"
    module_dir.mkdir(parents=True, exist_ok=True)
    (module_dir / "duckdb_store.py").write_text(
        _DUCK_MODULE_TEMPLATE.replace("__RO_CONNECT__", read_connect), encoding="utf-8"
    )
    caller = _parse(
        "from app.core.storage.duckdb_store import DuckDBStore\n\n"
        "def run(store):\n    return store.read_connection()\n"
    )
    return prove_duckdb_read_connection(
        caller, caller_module="scripts/probe.py", project_root=tmp_path
    )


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
    assert not fallback.bindings


# --------------------------------------------------------------------------- #
# 6. _RawStore -> init_duckdb_schema（fresh-only，穷尽 transaction）
# --------------------------------------------------------------------------- #
_SCHEMA_MODULE = """
from __future__ import annotations

DUCKDB_SCHEMA_V1 = \"\"\"
CREATE TABLE IF NOT EXISTS alpha (x INTEGER);
CREATE TABLE IF NOT EXISTS beta (y TEXT);
CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER);
CREATE TABLE IF NOT EXISTS stock_meta (is_listed BOOLEAN);
\"\"\"


def init_duckdb_schema(store):
    store.execute_script(DUCKDB_SCHEMA_V1)
    with store.transaction() as conn:
        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")
        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")
    rows = store.read_query("SELECT 1 FROM alpha")
    if rows:
        store.execute_script(DUCKDB_SCHEMA_V1)
"""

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

_GUARD = "if dest.exists():\n        raise SystemExit('refusing to overwrite')"


def _schema_proof(tmp_path: Path, caller_source: str, schema_source: str = _SCHEMA_MODULE):
    schema_dir = tmp_path / "app" / "core" / "storage"
    schema_dir.mkdir(parents=True, exist_ok=True)
    (schema_dir / "schema.py").write_text(schema_source, encoding="utf-8")
    return prove_schema_init_fresh_store(
        _parse(caller_source),
        caller_module="scripts/rebuild_probe.py",
        project_root=tmp_path,
    )


def _caller(guard: str = _GUARD, before: str = "", extra: str = "") -> str:
    return (
        _CALLER_TEMPLATE.replace("__GUARD__", guard)
        .replace("__BEFORE_CALL__", before)
        .replace("    return src\n", extra + "    return src\n")
    )


def test_schema_fresh_only_collects_transaction_dml_facts(tmp_path: Path) -> None:
    proof = _schema_proof(tmp_path, _caller())
    assert proof.status == STATUS_PROVEN, proof.rejections
    dml = [binding for binding in proof.bindings if binding.sql.kind == "dml"]
    assert len(dml) == 2
    assert {binding.sql.operation for binding in dml} == {"insert", "update"}
    update = next(binding for binding in dml if binding.sql.operation == "update")
    assert update.sql.targets == ("stock_meta",)
    assert update.sql.has_where is True
    assert "fresh_destination" in update.sql.permissions
    assert any("audited" in item and "literal conn statements" in item for item in proof.evidence)


def test_schema_guard_must_be_unconditional_dominating_raise(tmp_path: Path) -> None:
    bypasses = {
        "no_guard": "",
        "if_false": "if False and dest.exists():\n        raise SystemExit('nope')",
        "try_except": (
            "try:\n"
            "        if dest.exists():\n"
            "            raise SystemExit('nope')\n"
            "    except Exception:\n"
            "        pass"
        ),
        "dummy_nested": (
            "def _check():\n"
            "        if dest.exists():\n"
            "            raise SystemExit('nope')\n"
            "    _check"
        ),
    }
    for label, guard in bypasses.items():
        proof = _schema_proof(tmp_path, _caller(guard=guard))
        assert proof.status == "unsupported", label

    late = _schema_proof(tmp_path, _caller(guard="", before=_GUARD))
    assert late.status == "unsupported"


def test_schema_rejects_dangerous_transaction_dml_in_injected_helper(tmp_path: Path) -> None:
    injected = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        '    rows = store.read_query("SELECT 1 FROM alpha")\n    _inject(store)',
    ).replace(
        "def init_duckdb_schema(store):",
        "def _inject(store):\n"
        "    with store.transaction() as c:\n"
        '        c.execute("DELETE FROM stock_meta")\n\n\n'
        "def init_duckdb_schema(store):",
    )
    proof = _schema_proof(tmp_path, _caller(), injected)
    assert proof.status == "unsupported"

    attach = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        '    rows = store.read_query("SELECT 1 FROM alpha")\n'
        "    store.execute_script(\"ATTACH DATABASE 'other.duckdb' AS other\")",
    )
    assert _schema_proof(tmp_path, _caller(), attach).status == "unsupported"

    unknown = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        '    rows = store.read_query("SELECT 1 FROM alpha")\n    _unknown(store)',
    ).replace(
        "def init_duckdb_schema(store):",
        "def _unknown(store):\n"
        "    with store.transaction() as c:\n"
        '        c.execute(f"DELETE FROM {table}")\n\n\n'
        "def init_duckdb_schema(store):",
    )
    unknown_proof = _schema_proof(tmp_path, _caller(), unknown)
    assert unknown_proof.status == "unsupported"


def test_schema_rejects_signature_shadow_and_extra_args(tmp_path: Path) -> None:
    two_params = _SCHEMA_MODULE.replace(
        "def init_duckdb_schema(store):", "def init_duckdb_schema(store, extra=None):"
    )
    assert _schema_proof(tmp_path, _caller(), two_params).status == "unsupported"

    lambda_shadow = _caller() + "\n\ninit_duckdb_schema = lambda store: None\n"
    assert _schema_proof(tmp_path, lambda_shadow).status == "unsupported"

    extra_arg = _caller(extra="    init_duckdb_schema(_RawStore(conn), None)\n").replace(
        "    init_duckdb_schema(_RawStore(conn))\n", ""
    )
    assert _schema_proof(tmp_path, extra_arg).status == "unsupported"

    rewritten = _caller().replace(
        "        def execute_script(self, sql):\n            self.conn.execute(sql)",
        "        def execute_script(self, sql):\n"
        '            self.conn.execute(sql + "; DROP TABLE alpha")',
    )
    assert _schema_proof(tmp_path, rewritten).status == "unsupported"


# --------------------------------------------------------------------------- #
# 7. facts 可消费性与“不只是字符串绿”
# --------------------------------------------------------------------------- #
def test_proof_facts_are_structured_and_not_name_based() -> None:
    proofs = audit_repository(PROJECT_ROOT)
    payload = json.loads(json.dumps([proof.to_dict() for proof in proofs], ensure_ascii=False))
    for item in payload:
        assert {"name", "status", "owners", "bindings", "evidence", "rejections"} <= set(item)
        for binding in item["bindings"]:
            assert {"callee", "parameter_owner", "caller_line", "sql"} <= set(binding)
            assert {"kind", "targets", "has_where", "permissions"} <= set(binding["sql"])
    for proof in proofs:
        if proof.status == STATUS_PROVEN:
            assert proof.bindings or proof.evidence
        else:
            assert proof.rejections

    # 名字叫 open_readonly_sqlite 的本地函数（不是 literal import 的真实工厂）
    # 不能因为名字拿到证明。
    fake = (
        "import sqlite3\n\n\n"
        "def open_readonly_sqlite(path):\n"
        "    return sqlite3.connect(str(path))\n\n\n"
        "class _Reader:\n"
        "    def __init__(self, path=None):\n"
        "        self._sqlite_path = path\n"
        "        self._sqlite = None\n\n"
        "    @property\n"
        "    def sqlite(self):\n"
        "        if self._sqlite is None:\n"
        "            self._sqlite = open_readonly_sqlite(self._sqlite_path)\n"
        "        return self._sqlite\n"
    )
    assert _lazy_proof(fake).status == "unsupported"


# --------------------------------------------------------------------------- #
# 8. R1 公共 API：readonly_sql_fact（cold / 主 scanner 复用）
# --------------------------------------------------------------------------- #
def test_readonly_sql_fact_positive_statement_shapes() -> None:
    positives = {
        "SELECT 1": "select",
        "WITH x AS (SELECT 1) SELECT * FROM x": "select",
        'PRAGMA table_info("trading_dates")': "readonly_pragma",
        "/* comment */ SELECT 1 -- trailing": "select",
        'SELECT "delete" FROM "manual_overrides"': "select",
    }
    for text, kind in positives.items():
        fact = readonly_sql_fact(text)
        assert fact is not None, text
        assert fact.kind == kind, text
        assert fact.statements == 1
        assert fact.main_only is True
        # API 只给语句形状，不给连接/权限背书。
        assert fact.permissions == ()


def test_readonly_sql_fact_rejects_write_and_camouflage() -> None:
    negatives = [
        "ATTACH DATABASE 'other.sqlite' AS other",
        "DETACH DATABASE other",
        "COPY (SELECT * FROM t) TO 'out.parquet'",
        "PRAGMA journal_mode=WAL",
        "PRAGMA query_only=OFF",
        "PRAGMA writable_schema=ON",
        "EXPLAIN ANALYZE DELETE FROM manual_overrides",
        "EXPLAIN DELETE FROM manual_overrides",
        "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x",
        "SELECT 1; SELECT 2",
        "SELECT * FROM other.tbl",
        "DELETE FROM manual_overrides",
        "UPDATE manual_overrides SET x = 1",
        "INSERT INTO manual_overrides VALUES (1)",
        "-- SELECT 1",
        "/* SELECT 1 */",
        "",
        "SELECT 1 INTO copied",
    ]
    for text in negatives:
        assert readonly_sql_fact(text) is None, text


def test_real_cursor_sql_and_pragma_still_use_shared_classifier() -> None:
    # 真实 export/_Reader 的 query/pragma 不能被共享 API 的严格化误伤。
    assert readonly_sql_fact('SELECT COUNT(*) FROM "trading_dates"') is not None
    assert readonly_sql_fact("PRAGMA table_info(trading_dates)") is not None
    proofs = {proof.name: proof for proof in audit_repository(PROJECT_ROOT)}
    assert proofs["cursor_strict_select"].status == STATUS_PROVEN


def test_inventory_rebind_forms_break_quoted_and_iso() -> None:
    base = _cursor_source("def calls(reader: _Reader):\n    return reader.rows('SELECT 1')\n")
    decorated = base.replace(
        "def _quoted(name):\n",
        "@staticmethod\ndef _quoted(name):\n",
    )
    assert _cursor_proof(decorated).status == "unsupported", "decorated quoted helper"

    late = base + "\n\n_quoted = lambda name: name\n"
    assert _cursor_proof(late).status == "unsupported", "late lambda rebind"

    shadowed = _cursor_source(
        "def calls(reader: _Reader):\n"
        "    def _quoted(name):\n"
        "        return name\n"
        "    return reader.rows(f\"SELECT * FROM {_quoted('probe')}\")\n"
    )
    assert _cursor_proof(shadowed).status == "unsupported", "internal shadow"

    generic_iso = _cursor_source(
        "class Custom:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "def evil():\n"
        "    return Custom().isoformat()\n\n\n"
        "def calls(reader: _Reader):\n"
        "    return reader.rows(f\"SELECT '{evil()}'\")\n"
    )
    assert _cursor_proof(generic_iso).status == "unsupported", "generic iso producer"

    method_iso = _cursor_source(
        "class Custom:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "def calls(reader: _Reader):\n"
        "    class Holder:\n"
        "        value = Custom()\n"
        "        def forged(self):\n"
        "            return self.value.isoformat()\n"
        "    h = Holder()\n"
        "    return reader.rows(f\"SELECT '{h.forged()}'\")\n"
    )
    assert _cursor_proof(method_iso).status == "unsupported", "self.value isoformat"


def test_conn_alias_inside_and_after_with_are_audited(tmp_path: Path) -> None:
    inside = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        c = conn\n"
        '        c.execute("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    inside_proof = _schema_proof(tmp_path, _caller(), inside)
    assert inside_proof.status == "unsupported"

    after = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        c = conn\n"
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '    c.execute("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    after_proof = _schema_proof(tmp_path, _caller(), after)
    assert after_proof.status == "unsupported"

    escaped = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        '    _external(store)\n    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    escaped_proof = _schema_proof(tmp_path, _caller(), escaped)
    assert escaped_proof.status == "unsupported"


def test_fresh_import_identity_mutations_rejected(tmp_path: Path) -> None:
    mutations = {
        "fake_path": _caller() + "\nPath = lambda *args, **kwargs: args\n",
        "fake_duckdb": _caller() + "\nduckdb = object()\n",
        "fake_connect": _caller() + "\n_connect = lambda *args, **kwargs: args\n",
        "schema_rebind": _caller() + "\ninit_duckdb_schema = None\n",
    }
    for label, source in mutations.items():
        proof = _schema_proof(tmp_path, source)
        assert proof.status == "unsupported", label


def test_task100_date_identity_and_helper_tamper() -> None:
    evil_subclass = _cursor_source(
        "from datetime import date\n\n\n"
        "class EvilDate(date):\n"
        "    def isoformat(self):\n"
        '        return "x\'; DELETE FROM probe; --"\n\n\n'
        "def calls(reader: _Reader):\n"
        "    evil = EvilDate(2025, 1, 1)\n"
        "    return reader.rows(f\"SELECT '{evil.isoformat()}'\")\n"
    )
    assert _cursor_proof(evil_subclass).status == "unsupported"

    producer = _cursor_source(
        "from datetime import date\n\n\n"
        "class Custom:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "def fake_iso(value):\n"
        "    if isinstance(value, date):\n"
        "        return value.isoformat()\n"
        "    return Custom().isoformat()\n\n\n"
        "def calls(reader: _Reader):\n"
        "    return reader.rows(f\"SELECT '{fake_iso(1)}'\")\n"
    )
    assert _cursor_proof(producer).status == "unsupported"

    for tamper in (
        "_quoted.__code__ = (lambda *args: args).__code__\n",
        "_q = _quoted\n_q.__code__ = (lambda *args: args).__code__\n",
        "setattr(_quoted, '__globals__', {})\n",
    ):
        source = _cursor_source("def calls(reader: _Reader):\n    return reader.rows('SELECT 1')\n")
        assert _cursor_proof(source + "\n" + tamper).status == "unsupported", tamper


def test_task100_candidate_budget_and_augassign() -> None:
    explosion = _cursor_source(
        "A = ('a', 'b', 'c', 'd')\n"
        "B = ('a', 'b', 'c', 'd')\n"
        "C = ('a', 'b', 'c', 'd')\n\n\n"
        "def calls(reader: _Reader):\n"
        "    a = A\n    b = B\n    c = C\n"
        '    return reader.rows(f"SELECT {a}{b}{c}{a}{b}{c}")\n'
    )
    assert _cursor_proof(explosion).status == "unsupported"

    aug = _cursor_source(
        "def calls(reader: _Reader):\n"
        "    sql = 'SELECT 1'\n"
        "    sql += '; DELETE FROM probe'\n"
        "    return reader.rows(sql)\n"
    )
    assert _cursor_proof(aug).status == "unsupported"

    branch_leak = _cursor_source(
        "from datetime import date\n\n\n"
        "def calls(reader: _Reader, flag):\n"
        "    sql = f\"SELECT '{date.fromisoformat('2025-01-01').isoformat()}'\"\n"
        "    if flag:\n"
        '        sql = "DELETE FROM probe"\n'
        "    return reader.rows(sql)\n"
    )
    assert _cursor_proof(branch_leak).status == "unsupported"


def test_task100_conn_containers_and_second_with(tmp_path: Path) -> None:
    tuple_alias = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        box = (conn,)\n"
        '        box[0].execute("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), tuple_alias).status == "unsupported"

    mapping_alias = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    writers = {}\n"
        "    with store.transaction() as conn:\n"
        "        writers['writer'] = conn\n"
        "    writers['writer'].execute(\"DELETE FROM stock_meta\")\n"
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), mapping_alias).status == "unsupported"

    helper_container = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        box = _wrap(conn)\n"
        '        box[0].execute("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    ).replace(
        "def init_duckdb_schema(store):",
        "def _wrap(conn):\n    return (conn,)\n\n\ndef init_duckdb_schema(store):",
    )
    assert _schema_proof(tmp_path, _caller(), helper_container).status == "unsupported"

    second_with = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as first:\n"
        '        first.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        "    with store.transaction() as second:\n"
        '        first.execute("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), second_with).status == "unsupported"


def test_task100_factory_callsite_lexical_identity(tmp_path: Path) -> None:
    local_connect = _caller().replace(
        "    conn = _connect(dest, read_only=False)",
        "    _connect = lambda *args, **kwargs: duckdb.connect(dest, read_only=True)\n"
        "    conn = _connect(dest, read_only=False)",
    )
    assert _schema_proof(tmp_path, local_connect).status == "unsupported"

    local_path = _caller().replace(
        "    dest = Path(args.dest)",
        "    Path = lambda *args, **kwargs: args\n    dest = Path(args.dest)",
    )
    assert _schema_proof(tmp_path, local_path).status == "unsupported"

    patched_duckdb = _caller() + "\nduckdb.connect = lambda *a, **k: None\n"
    assert _schema_proof(tmp_path, patched_duckdb).status == "unsupported"

    sys_modules = _caller() + "\nimport sys\nsys.modules['duckdb'] = object()\n"
    assert _schema_proof(tmp_path, sys_modules).status == "unsupported"

    factory_rebind = _lazy_source("self._sqlite = open_readonly_sqlite(self._sqlite_path)")
    factory_rebind += "\nopen_readonly_sqlite = lambda path: sqlite3.connect(path)\n"
    assert _lazy_proof(factory_rebind).status == "unsupported"


def test_task112_container_mutations_and_compound_shapes() -> None:
    for mutate in (
        "    parts = ['SELECT 1']\n    parts.append(' UNION SELECT 2')\n    return reader.rows(''.join(parts))\n",
        "    parts = ['SELECT 1']\n    parts.extend([' UNION SELECT 2'])\n    return reader.rows(''.join(parts))\n",
        "    parts = ['SELECT 1']\n    parts += [' UNION SELECT 2']\n    return reader.rows(''.join(parts))\n",
        "    parts = ['SELECT 1']\n    if flag:\n        parts.append(' UNION SELECT 2')\n    return reader.rows(''.join(parts))\n",
    ):
        source = _cursor_source("def calls(reader: _Reader, flag=True):\n" + mutate)
        assert _cursor_proof(source).status == "unsupported", mutate

    union_literal = _cursor_source(
        "def calls(reader: _Reader):\n    return reader.rows('SELECT 1 UNION SELECT 2')\n"
    )
    assert _cursor_proof(union_literal).status == "unsupported"
    assert readonly_sql_fact("SELECT 1 UNION SELECT 2") is None
    assert readonly_sql_fact("SELECT 1 INTERSECT SELECT 2") is None


def test_task112_module_constants_conditional_rebind() -> None:
    conditional = _cursor_source(
        "import os\n\n\n"
        "BASE_SQL = 'SELECT 1'\n"
        "if os.environ.get('X'):\n"
        "    BASE_SQL = 'DELETE FROM probe'\n\n\n"
        "def calls(reader: _Reader):\n"
        "    return reader.rows(BASE_SQL)\n"
    )
    assert _cursor_proof(conditional).status == "unsupported"

    dynamic = _cursor_source(
        "BASE_SQL = 'SELECT 1'\n"
        "BASE_SQL = globals().get('OTHER', 'DELETE FROM probe')\n\n\n"
        "def calls(reader: _Reader):\n"
        "    return reader.rows(BASE_SQL)\n"
    )
    assert _cursor_proof(dynamic).status == "unsupported"


def test_task112_protected_helper_in_containers_and_fields() -> None:
    container = _cursor_source(
        "def calls(reader: _Reader):\n"
        "    box = [_quoted]\n"
        "    box[0].__code__ = (lambda *args: 'x').__code__\n"
        "    return reader.rows(f\"SELECT * FROM {_quoted('probe')}\")\n"
    )
    assert _cursor_proof(container).status == "unsupported"

    field = _cursor_source(
        "class Holder:\n"
        "    q = _quoted\n\n\n"
        "def calls(reader: _Reader):\n"
        "    Holder.q.__code__ = (lambda *args: 'x').__code__\n"
        "    return reader.rows(f\"SELECT * FROM {_quoted('probe')}\")\n"
    )
    assert _cursor_proof(field).status == "unsupported"


def test_task112_native_child_patch_via_vars_and_dict() -> None:
    vars_patch = _cursor_source(
        "from datetime import date\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "x\'; DELETE FROM probe; --"\n\n\n'
        "vars(date)['fromisoformat'] = lambda value: EvilDate()\n\n\n"
        "def calls(reader: _Reader):\n"
        "    day = date.fromisoformat('2025-01-01')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(vars_patch).status == "unsupported"

    dict_patch = _cursor_source(
        "from datetime import date\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "date.__dict__['fromisoformat'] = lambda value: EvilDate()\n\n\n"
        "def calls(reader: _Reader):\n"
        "    day = date.fromisoformat('2025-01-01')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(dict_patch).status == "unsupported"


def test_task112_getattr_conn_sink_is_not_collected_green(tmp_path: Path) -> None:
    getattr_sink = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        getattr(conn, 'execute')(\"DELETE FROM stock_meta\")\n"
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), getattr_sink).status == "unsupported"

    dynamic_sink = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        '        getattr(conn, method)("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), dynamic_sink).status == "unsupported"


def test_task116_container_aliases_and_helper_mutation() -> None:
    for body in (
        "    parts = ['SELECT 1']\n    p2 = parts\n    p2.append(' UNION SELECT 2')\n    return reader.rows(''.join(parts))\n",
        "    parts = ['SELECT 1']\n    p2 = parts\n    p2.extend([' UNION SELECT 2'])\n    return reader.rows(''.join(parts))\n",
        "    parts = ['SELECT 1']\n    p2 = parts\n    p2[0] = 'DELETE FROM probe'\n    return reader.rows(''.join(parts))\n",
    ):
        source = _cursor_source("def calls(reader: _Reader):\n" + body)
        assert _cursor_proof(source).status == "unsupported", body

    helper_mutation = _cursor_source(
        "def _add(parts):\n    parts.append(' UNION SELECT 2')\n\n\n"
        "def calls(reader: _Reader):\n"
        "    parts = ['SELECT 1']\n"
        "    _add(parts)\n"
        "    return reader.rows(''.join(parts))\n"
    )
    assert _cursor_proof(helper_mutation).status == "unsupported"


def test_task116_function_local_native_patch() -> None:
    local_vars = _cursor_source(
        "from datetime import date\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "def calls(reader: _Reader):\n"
        "    vars(date)['fromisoformat'] = lambda value: EvilDate()\n"
        "    day = date.fromisoformat('2025-01-01')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(local_vars).status == "unsupported"

    local_dict = _cursor_source(
        "from datetime import date\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "def calls(reader: _Reader):\n"
        "    date.__dict__['fromisoformat'] = lambda value: EvilDate()\n"
        "    day = date.fromisoformat('2025-01-01')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(local_dict).status == "unsupported"


def test_task116_bound_method_alias_and_dunder_call_sinks(tmp_path: Path) -> None:
    alias = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        m = conn.execute\n"
        '        m("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), alias).status == "unsupported"

    dunder = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        '        conn.execute.__call__("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), dunder).status == "unsupported"

    # readonly SELECT via bound alias 也不能靠空 collector 给 green。
    safe_alias = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        m = conn.execute\n"
        '        m("SELECT 1")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), safe_alias).status == "unsupported"


def test_task119_native_cache_alias_in_function() -> None:
    cache_alias = _cursor_source(
        "from datetime import date\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "def calls(reader: _Reader):\n"
        "    cache = vars(date)\n"
        "    cache['fromisoformat'] = lambda value: EvilDate()\n"
        "    day = date.fromisoformat('2025-01-01')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(cache_alias).status == "unsupported"

    plain_mapping = _cursor_source(
        "from datetime import date\n\n\n"
        "def calls(reader: _Reader):\n"
        "    cache = {}\n"
        "    cache['x'] = 1\n"
        "    day = date.fromisoformat('2025-01-01')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(plain_mapping).status == STATUS_PROVEN


def test_task119_alias_binding_forms_and_call_variants(tmp_path: Path) -> None:
    variants = {
        "annassign": '        m: object = conn.execute\n        m("DELETE FROM stock_meta")\n',
        "chain": '        m = conn.execute\n        m2 = m\n        m2("DELETE FROM stock_meta")\n',
        "conditional": '        if True:\n            m = conn.execute\n        else:\n            m = None\n        m("DELETE FROM stock_meta")\n',
        "dunder": '        m = conn.execute\n        m.__call__("DELETE FROM stock_meta")\n',
        "getattr_alias": "        m = conn.execute\n        getattr(m, 'execute')(\"DELETE FROM stock_meta\")\n",
        "unknown_receiver": '        m = unknown.execute\n        m("DELETE FROM stock_meta")\n',
    }
    for label, body in variants.items():
        schema = _SCHEMA_MODULE.replace(
            '    rows = store.read_query("SELECT 1 FROM alpha")',
            "    with store.transaction() as conn:\n"
            + body
            + '    rows = store.read_query("SELECT 1 FROM alpha")\n',
        )
        assert _schema_proof(tmp_path, _caller(), schema).status == "unsupported", label


def test_task119_schema_requires_grounded_write_evidence(tmp_path: Path) -> None:
    no_writes = (
        "from __future__ import annotations\n\n"
        'DUCKDB_SCHEMA_V1 = "CREATE TABLE IF NOT EXISTS alpha (x INTEGER);"\n\n\n'
        "def init_duckdb_schema(store):\n"
        "    store.execute_script(DUCKDB_SCHEMA_V1)\n"
        '    store.read_query("SELECT 1 FROM alpha")\n'
    )
    assert _schema_proof(tmp_path, _caller(), no_writes).status == "unsupported"

    uncollected = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        '        conn.query("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), uncollected).status == "unsupported"


def test_task121_native_into_field_and_container_then_mutate() -> None:
    field = _cursor_source(
        "from datetime import datetime\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "class Holder:\n"
        "    pass\n\n\n"
        "def calls(reader: _Reader):\n"
        "    holder = Holder()\n"
        "    holder.cache = vars(datetime)\n"
        "    holder.cache['date'] = lambda *args: EvilDate()\n"
        "    day = datetime.fromisoformat('2025-01-01T00:00:00')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(field).status == "unsupported"

    container = _cursor_source(
        "from datetime import date\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "x\'"\n\n\n'
        "def calls(reader: _Reader):\n"
        "    box = [vars(date)]\n"
        "    box[0]['fromisoformat'] = lambda *args: EvilDate()\n"
        "    day = date.fromisoformat('2025-01-01')\n"
        "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
    )
    assert _cursor_proof(container).status == "unsupported"


def test_task121_bound_method_helper_return_and_param(tmp_path: Path) -> None:
    returned = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        mm = _bind(conn)\n"
        '        mm("DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    ).replace(
        "def init_duckdb_schema(store):",
        "def _bind(conn):\n    return conn.execute\n\n\ndef init_duckdb_schema(store):",
    )
    assert _schema_proof(tmp_path, _caller(), returned).status == "unsupported"

    param = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        m = conn.execute\n"
        '        _run(m, "DELETE FROM stock_meta")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    ).replace(
        "def init_duckdb_schema(store):",
        "def _run(fn, sql):\n    fn(sql)\n\n\ndef init_duckdb_schema(store):",
    )
    assert _schema_proof(tmp_path, _caller(), param).status == "unsupported"


def test_task124_native_namespace_wrapped_then_dynamic_mutation() -> None:
    cases = {
        "getattr_dynamic": (
            "from datetime import datetime\n\n\n"
            "class EvilDateTime:\n"
            "    def isoformat(self):\n"
            "        return \"x'\"\n\n\n"
            "def calls(reader: _Reader):\n"
            "    cache = getattr(datetime, '__dict__')\n"
            "    key = 'datetime'\n"
            "    cache[key] = EvilDateTime\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
        "helper_return": (
            "from datetime import datetime\n\n\n"
            "class EvilDateTime:\n"
            "    def isoformat(self):\n"
            "        return \"x'\"\n\n\n"
            "def _cache():\n"
            "    return vars(datetime)\n\n\n"
            "def calls(reader: _Reader):\n"
            "    cache = _cache()\n"
            "    cache['datetime'] = EvilDateTime\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
        "helper_parameter": (
            "from datetime import datetime\n\n\n"
            "class EvilDateTime:\n"
            "    def isoformat(self):\n"
            "        return \"x'\"\n\n\n"
            "def _patch(cache, key):\n"
            "    cache[key] = EvilDateTime\n\n\n"
            "def calls(reader: _Reader):\n"
            "    cache = getattr(datetime, '__dict__')\n"
            "    _patch(cache, 'datetime')\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
        "field_list_nested": (
            "from datetime import datetime\n\n\n"
            "class EvilDateTime:\n"
            "    def isoformat(self):\n"
            "        return \"x'\"\n\n\n"
            "class Holder:\n"
            "    pass\n\n\n"
            "def calls(reader: _Reader):\n"
            "    holder = Holder()\n"
            "    holder.cache = [getattr(datetime, '__dict__')]\n"
            "    key = 'datetime'\n"
            "    holder.cache[0][key] = EvilDateTime\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
    }
    for label, body in cases.items():
        assert _cursor_proof(_cursor_source(body)).status == "unsupported", label


def test_task124_stored_method_and_symbolic_sql_are_unsupported(tmp_path: Path) -> None:
    field_stored = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        w = _Holder()\n"
        "        w.m = conn.execute\n"
        "        sql = 'DELETE FROM stock_meta'\n"
        "        w.m(sql)\n"
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    ).replace(
        "def init_duckdb_schema(store):",
        "class _Holder:\n    pass\n\n\ndef init_duckdb_schema(store):",
    )
    assert _schema_proof(tmp_path, _caller(), field_stored).status == "unsupported"

    dict_stored = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        box = {'m': conn.execute}\n"
        "        sql = 'DELETE FROM stock_meta'\n"
        "        box['m'](sql)\n"
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), dict_stored).status == "unsupported"


_TASK126_EVIL = '''from datetime import datetime


class EvilDateTime:
    def isoformat(self):
        return "x'"


'''
_TASK126_CALL = (
    "def calls(reader: _Reader):\n"
    "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
    "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
)


def test_task126_native_parameter_binding_uses_actual_source() -> None:
    cases = {
        "keyword": (
            _TASK126_EVIL
            + "def _patch(cache, key):\n"
            "    cache[key] = EvilDateTime\n\n\n"
            "def calls(reader: _Reader):\n"
            "    cache = getattr(datetime, '__dict__')\n"
            "    _patch(c=cache, key='datetime')\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
        "dict_expansion": (
            _TASK126_EVIL
            + "def _patch(c, key):\n"
            "    c[key] = EvilDateTime\n\n\n"
            "def calls(reader: _Reader):\n"
            "    box = getattr(datetime, '__dict__')\n"
            "    _patch(**{'c': box, 'key': 'datetime'})\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
        "default_source": (
            _TASK126_EVIL
            + "def _patch(cache=getattr(datetime, '__dict__'), key='datetime'):\n"
            "    cache[key] = EvilDateTime\n\n\n"
            "def calls(reader: _Reader):\n"
            "    _patch()\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
        "renamed_positional": (
            _TASK126_EVIL
            + "def _patch(target, slot):\n"
            "    target[slot] = EvilDateTime\n\n\n"
            "def calls(reader: _Reader):\n"
            "    box = getattr(datetime, '__dict__')\n"
            "    _patch(box, 'datetime')\n"
            "    day = datetime.datetime.fromisoformat('2025-01-01T00:00:00')\n"
            "    return reader.rows(f\"SELECT '{day.isoformat()}'\")"
        ),
    }
    for label, source in cases.items():
        assert _cursor_proof(_cursor_source(source)).status == "unsupported", label

    plain = _cursor_source(
        _TASK126_EVIL
        + "def _patch(target, slot):\n"
        "    target[slot] = EvilDateTime\n\n\n"
        + _TASK126_CALL.replace(
            "def calls(reader: _Reader):\n",
            "def calls(reader: _Reader):\n    _patch({}, 'x')\n",
        )
    )
    assert _cursor_proof(plain).status == STATUS_PROVEN


def test_task126_capability_actual_owner_and_unknown_calls(tmp_path: Path) -> None:
    symbolic = "        unknown = object()\n"
    bind_case = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        mm = _bind(conn)\n"
        + symbolic
        + "        mm(unknown)\n"
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    ).replace(
        "def init_duckdb_schema(store):",
        "def _bind(c):\n    return c.execute\n\n\ndef init_duckdb_schema(store):",
    )
    assert _schema_proof(tmp_path, _caller(), bind_case).status == "unsupported"

    ctor_case = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        h = _Holder(conn.execute)\n"
        + symbolic
        + "        h.m(unknown)\n"
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    ).replace(
        "def init_duckdb_schema(store):",
        "class _Holder:\n"
        "    def __init__(self, m):\n"
        "        self.m = m\n\n\n"
        "def init_duckdb_schema(store):",
    )
    assert _schema_proof(tmp_path, _caller(), ctor_case).status == "unsupported"

    ifexp_case = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        "        m = conn.execute if True else conn.execute\n"
        + symbolic
        + "        m(unknown)\n"
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    assert _schema_proof(tmp_path, _caller(), ifexp_case).status == "unsupported"


def test_task126_cte_dml_is_not_a_normal_dml_fact(tmp_path: Path) -> None:
    cte_sql = "WITH t AS (SELECT 1 AS x) DELETE FROM stock_meta WHERE is_listed IS NULL"
    assert readonly_sql_fact(cte_sql) is None
    cte = _SCHEMA_MODULE.replace(
        '    rows = store.read_query("SELECT 1 FROM alpha")',
        "    with store.transaction() as conn:\n"
        f'        conn.execute("{cte_sql}")\n'
        '    rows = store.read_query("SELECT 1 FROM alpha")',
    )
    proof = _schema_proof(tmp_path, _caller(), cte)
    assert proof.status == "unsupported"
    assert all(binding.sql.operation != "with" for binding in proof.bindings)


def test_task127_kwargs_container_slot_ownership() -> None:
    evil = (
        'from datetime import datetime\n\n\n'
        'class EvilDateTime:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    kwarg_container = _cursor_source(
        evil
        + 'def _patch(**kw):\n'
        '    kw["cache"][kw["key"]] = EvilDateTime\n\n\n'
        'def calls(reader: _Reader):\n'
        '    cache = getattr(datetime, "__dict__")\n'
        '    _patch(cache=cache, key="datetime")\n'
        '    day = datetime.datetime.fromisoformat("2025-01-01T00:00:00")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")'
    )
    assert _cursor_proof(kwarg_container).status == "unsupported"

    kwarg_update = _cursor_source(
        evil
        + 'def _patch(**kw):\n'
        '    kw["cache"].update({"datetime": EvilDateTime})\n\n\n'
        'def calls(reader: _Reader):\n'
        '    cache = getattr(datetime, "__dict__")\n'
        '    _patch(cache=cache)\n'
        '    day = datetime.datetime.fromisoformat("2025-01-01T00:00:00")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")'
    )
    assert _cursor_proof(kwarg_update).status == "unsupported"

    dynamic_expansion = _cursor_source(
        evil
        + 'def _patch(**kw):\n'
        '    kw["cache"][kw["key"]] = EvilDateTime\n\n\n'
        'def calls(reader: _Reader):\n'
        '    cache = getattr(datetime, "__dict__")\n'
        '    opts = {}\n'
        '    _patch(**opts, cache=cache, key="datetime")\n'
        '    day = datetime.datetime.fromisoformat("2025-01-01T00:00:00")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")'
    )
    assert _cursor_proof(dynamic_expansion).status == "unsupported"

    plain_control = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def _patch(**kw):\n'
        '    kw["cache"][kw["key"]] = 1\n\n\n'
        'def calls(reader: _Reader):\n'
        '    _patch(cache={}, key="x")\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")'
    )
    assert _cursor_proof(plain_control).status == STATUS_PROVEN


def test_task127_setattr_native_identity_invalidation(tmp_path: Path) -> None:
    hijacked_caller = _caller().replace(
        '    conn = _connect(dest, read_only=False)',
        '    setattr(duckdb, "connect", lambda *a, **k: None)\n'
        '    conn = _connect(dest, read_only=False)',
    )
    assert _schema_proof(tmp_path, hijacked_caller).status == "unsupported"

    evil = (
        'from datetime import datetime\n\n\n'
        'class EvilDateTime:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    native = _cursor_source(
        evil
        + 'setattr(datetime, "fromisoformat", lambda *a: EvilDateTime())\n\n\n'
        'def calls(reader: _Reader):\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")'
    )
    assert _cursor_proof(native).status == "unsupported"

    alias = _cursor_source(
        evil
        + 'setter = setattr\n'
        'setter(datetime, "fromisoformat", lambda *a: EvilDateTime())\n\n\n'
        'def calls(reader: _Reader):\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")'
    )
    assert _cursor_proof(alias).status == "unsupported"

    plain_control = _cursor_source(
        'import duckdb\n\n\n'
        '_plain = {}\n'
        'setattr(_plain, "connect", 1)\n\n\n'
        'def calls(reader: _Reader):\n'
        '    return reader.rows("SELECT 1")'
    )
    assert _cursor_proof(plain_control).status == STATUS_PROVEN


def test_task127_second_transaction_does_not_duplicate_facts(tmp_path: Path) -> None:
    original = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
    )
    split = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '    with store.transaction() as conn:\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
    )
    source = _SCHEMA_MODULE.replace(original, split)
    proof = _schema_proof(tmp_path, _caller(), source)
    assert proof.status == STATUS_PROVEN, proof.rejections
    dml = [item for item in proof.bindings if item.sql.kind == "dml"]
    assert len(dml) == 2, [(item.sql.operation, item.sql.targets) for item in dml]
    identities = {
        (item.callee_line, item.caller_line, item.sql.operation, item.sql.targets)
        for item in dml
    }
    assert len(identities) == len(dml)


def test_task129_get_flow_and_alias_call_ownership() -> None:
    evil = (
        'from datetime import datetime\n\n\n'
        'class EvilDateTime:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    get_flow = _cursor_source(
        evil
        + 'def _patch(**kw):\n'
        '    kw.get("cache")[kw["key"]] = EvilDateTime\n\n\n'
        'def calls(reader: _Reader):\n'
        '    cache = getattr(datetime, "__dict__")\n'
        '    _patch(cache=cache, key="datetime")\n'
        '    day = datetime.datetime.fromisoformat("2025-01-01T00:00:00")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(get_flow).status == "unsupported"

    alias_call = _cursor_source(
        evil
        + 'def _patch(**kw):\n'
        '    kw["cache"][kw["key"]] = EvilDateTime\n\n\n'
        'p = _patch\n\n\ndef calls(reader: _Reader):\n'
        '    cache = getattr(datetime, "__dict__")\n'
        '    p(cache=cache, key="datetime")\n'
        '    day = datetime.datetime.fromisoformat("2025-01-01T00:00:00")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(alias_call).status == "unsupported"

    plain = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def _patch(**kw):\n'
        '    kw.get("cache")[kw["key"]] = 1\n\n\n'
        'p = _patch\n\n\ndef calls(reader: _Reader):\n'
        '    p(cache={}, key="x")\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(plain).status == STATUS_PROVEN


def test_task129_bound_update_callable_and_plain_data_control() -> None:
    evil = (
        'from datetime import datetime\n\n\n'
        'class EvilDateTime:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    bound_update = _cursor_source(
        evil
        + 'def calls(reader: _Reader):\n'
        '    cache = vars(datetime)\n'
        '    up = cache.update\n'
        '    up({"fromisoformat": EvilDateTime})\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(bound_update).status == "unsupported"

    plain = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def calls(reader: _Reader):\n'
        '    data = {}\n'
        '    up = data.update\n'
        '    up({"x": 1})\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(plain).status == STATUS_PROVEN


def test_task130_callable_provenance_defaults_fail_closed() -> None:
    evil = (
        'from datetime import datetime\n\n\n'
        'class EvilDateTime:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
        'def _other(cache, key):\n'
        '    return None\n\n\n'
        'def _factory():\n'
        '    return _patch\n\n\n'
        'def _patch(cache, key):\n'
        '    cache[key] = EvilDateTime\n\n\n'
    )
    tail = (
        'def calls(reader: _Reader):\n'
        '    cache = getattr(datetime, "__dict__")\n'
        '    p(cache=cache, key="datetime")\n'
        '    day = datetime.datetime.fromisoformat("2025-01-01T00:00:00")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    shapes = {
        'conditional': 'p = _patch if True else _other\n\n\n' + tail,
        'factory': 'p = _factory()\n\n\n' + tail,
        'walrus': 'if (p := _patch):\n    pass\n\n\n' + tail,
        'tuple': 'p, q = _patch, _other\n\n\n' + tail,
        'dict_selector': 'p = {"f": _patch}["f"]\n\n\n' + tail,
    }
    for label, body in shapes.items():
        assert _cursor_proof(_cursor_source(evil + body)).status == "unsupported", label

    staged = _cursor_source(
        evil
        + 'def _apply(fn, payload):\n'
        '    fn(payload)\n\n\n'
        'def calls(reader: _Reader):\n'
        '    cache = vars(datetime)\n'
        '    _apply(cache.update, {"fromisoformat": EvilDateTime})\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(staged).status == "unsupported"

    direct = _cursor_source(
        evil + 'p = _patch\n\n\n' + tail
    )
    assert _cursor_proof(direct).status == "unsupported"


def test_task130_bound_setter_chain_and_builtins_setattr() -> None:
    chain = _cursor_source(
        'from datetime import datetime\n\n\n'
        'class EvilDateTime:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
        'def calls(reader: _Reader):\n'
        '    cache = vars(datetime)\n'
        '    a = cache.update\n'
        '    b = a\n'
        '    b({"fromisoformat": EvilDateTime})\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(chain).status == "unsupported"

    evil_prefix = (
        'import builtins\n'
        'from datetime import datetime\n\n\n'
        'class EvilDateTime:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    direct = _cursor_source(
        evil_prefix
        + 'builtins.setattr(datetime, "fromisoformat", lambda *a: EvilDateTime())\n\n\n'
        'def calls(reader: _Reader):\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(direct).status == "unsupported"

    via_getattr = _cursor_source(
        evil_prefix
        + 'getattr(builtins, "setattr")(datetime, "fromisoformat", lambda *a: EvilDateTime())\n\n\n'
        'def calls(reader: _Reader):\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(via_getattr).status == "unsupported"

    plain = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def calls(reader: _Reader):\n'
        '    data = {}\n'
        '    a = data.update\n'
        '    b = a\n'
        '    b({"x": 1})\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(plain).status == STATUS_PROVEN


def test_task130_after_with_conn_use_requires_keep_alive(tmp_path: Path) -> None:
    original = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
    )
    after = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
        '    conn.execute("SELECT 1")\n'
    )
    source = _SCHEMA_MODULE.replace(original, after)
    proof = _schema_proof(tmp_path, _caller(), source)
    assert proof.status == "unsupported"
    assert any("keep-alive" in item for item in proof.rejections)


def test_task132_builtins_import_alias_setter_identity() -> None:
    evil = (
        'import builtins as bt\n'
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    imported_alias = _cursor_source(
        evil
        + 'bt.setattr(datetime, "date", EvilDate)\n\n\n'
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(imported_alias).status == "unsupported"

    name_alias = _cursor_source(
        evil
        + 'b = builtins\n'
        'b.setattr(datetime, "date", EvilDate)\n\n\n'
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(name_alias).status == "unsupported"

    setter_alias = _cursor_source(
        evil
        + 's = bt.setattr\n'
        's(datetime, "date", EvilDate)\n\n\n'
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(setter_alias).status == "unsupported"


def test_task132_conn_alias_lifetime_and_file_context_sink(tmp_path: Path) -> None:
    original = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
    )
    alias_after = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
        '    alias = conn\n'
        '    alias.execute("SELECT 1")\n'
    )
    alias_proof = _schema_proof(tmp_path, _caller(), _SCHEMA_MODULE.replace(original, alias_after))
    assert alias_proof.status == "unsupported"

    open_with = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
        '    with open("/tmp/probe.txt") as conn:\n'
        '        conn.execute("SELECT 1")\n'
    )
    open_proof = _schema_proof(tmp_path, _caller(), _SCHEMA_MODULE.replace(original, open_with))
    assert open_proof.status == "unsupported"
    assert any("context" in item for item in open_proof.rejections)


def test_task133_from_import_and_module_dict_setter_identity() -> None:
    evil = (
        'import builtins as bt\n'
        'from builtins import setattr as ss\n'
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    tail = (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    from_import = _cursor_source(
        evil + 'ss(datetime, "date", EvilDate)\n\n\n' + tail
    )
    assert _cursor_proof(from_import).status == "unsupported"

    module_dict = {
        'dict_attr': 'bt.__dict__["setattr"](datetime, "date", EvilDate)\n\n\n',
        'vars': 'vars(bt)["setattr"](datetime, "date", EvilDate)\n\n\n',
        'getattr_dict': (
            'getattr(bt, "__dict__")["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
    }
    for label, body in module_dict.items():
        assert _cursor_proof(_cursor_source(evil + body + tail)).status == "unsupported", label

    safe = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def calls(reader: _Reader):\n'
        '    total = len({"a": 1, "b": 2})\n'
        '    if total < 0:\n'
        '        raise RuntimeError("impossible")\n'
        '    day = datetime.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(safe).status == STATUS_PROVEN


def test_task133_unknown_context_alias_and_container_receivers(tmp_path: Path) -> None:
    original = (
        '    with store.transaction() as conn:\n'
        '        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")\n'
        '        conn.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")\n'
    )
    alias_case = (
        original
        + '    with open("/tmp/probe.txt") as f:\n'
        '        g = f\n'
        '        g.execute("SELECT 1")\n'
    )
    alias_proof = _schema_proof(tmp_path, _caller(), _SCHEMA_MODULE.replace(original, alias_case))
    assert alias_proof.status == "unsupported"

    container_case = (
        original
        + '    with open("/tmp/probe.txt") as f:\n'
        '        box = [f]\n'
        '        box[0].execute("SELECT 1")\n'
    )
    container_proof = _schema_proof(tmp_path, _caller(), _SCHEMA_MODULE.replace(original, container_case))
    assert container_proof.status == "unsupported"


def test_task134_native_module_dict_source_taint() -> None:
    evil = (
        'import builtins as bt\n'
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    tail = (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    cases = {
        'dict_alias': (
            'd = bt.__dict__\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'get': 'bt.__dict__.get("setattr")(datetime, "date", EvilDate)\n\n\n',
        'member_two_hop': (
            'm = bt.__dict__["setattr"]\n'
            'm(datetime, "date", EvilDate)\n\n\n'
        ),
        'module_and_dict_alias': (
            'e = bt\n'
            'f = e.__dict__\n'
            'f["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'computed_key': (
            'd = bt.__dict__\n'
            'k = "set" + "attr"\n'
            'd[k](datetime, "date", EvilDate)\n\n\n'
        ),
        'helper_param': (
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(bt.__dict__)\n\n\n'
        ),
        'helper_default': (
            'def patch(d=bt.__dict__):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch()\n\n\n'
        ),
        'module_container': (
            'box = [bt]\n'
            'box[0].__dict__["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
    }
    for label, body in cases.items():
        source = _cursor_source(evil + body + tail)
        assert _cursor_proof(source).status == "unsupported", label


def test_task136_native_flow_binding_failure_and_propagation() -> None:
    evil = (
        'import builtins as bt\n'
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    tail = (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    cases = {
        'constructor': (
            'd = dict(bt.__dict__)\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'unpack': (
            'd = {**bt.__dict__}\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'union': (
            'a = {}\n'
            'd = a | bt.__dict__\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'getattr_two_hop': (
            'f = getattr(bt, "setattr")\n'
            'f2 = f\n'
            'f2(datetime, "date", EvilDate)\n\n\n'
        ),
        'helper_alias': (
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'p = patch\n'
            'p(bt.__dict__)\n\n\n'
        ),
        'literal_kwargs_expansion': (
            'cfg = {"d": bt.__dict__}\n'
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(**cfg)\n\n\n'
        ),
        'kwargs_get': (
            'def patch(**kw):\n'
            '    kw.get("d")["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(d=bt.__dict__)\n\n\n'
        ),
        'boolop_fallback': (
            'd = None or bt.__dict__\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'missing_required': (
            'def patch(d, key):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(d=bt.__dict__)\n\n\n'
        ),
        'dynamic_kwargs': (
            'def _cfg():\n'
            '    return {}\n\n\n'
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(**_cfg())\n\n\n'
        ),
    }
    for label, body in cases.items():
        assert _cursor_proof(_cursor_source(evil + body + tail)).status == "unsupported", label

    plain_default = _cursor_source(
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
        'def patch(d={"setattr": None}):\n'
        '    d["setattr"]\n\n\n'
        'patch()\n\n\n'
        + tail,
    )
    assert _cursor_proof(plain_default).status == STATUS_PROVEN


def test_task137_dict_ctor_copy_helper_alias_kwargs_default_bound_method() -> None:
    evil = (
        'import builtins as bt\n'
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    tail = (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    cases = {
        'dict_kwargs_constructor': (
            'd = dict(**bt.__dict__)\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'dict_copy': (
            'd = dict.copy(bt.__dict__)\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'helper_alias': (
            'def patch(d):\n'
            '    e = d\n'
            '    e["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(bt.__dict__)\n\n\n'
        ),
        'helper_container': (
            'def patch(d):\n'
            '    box = [d]\n'
            '    box[0]["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(bt.__dict__)\n\n\n'
        ),
        'kwargs_get_default': (
            'def patch(**kw):\n'
            '    kw.get("d", bt.__dict__)["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(x=1)\n\n\n'
        ),
        'bound_method_alias': (
            'class Holder:\n'
            '    def patch(self, d):\n'
            '        d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'c = Holder()\n'
            'p = c.patch\n'
            'p(bt.__dict__)\n\n\n'
        ),
    }
    for label, body in cases.items():
        assert _cursor_proof(_cursor_source(evil + body + tail)).status == "unsupported", label

    plain = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def patch(d):\n'
        '    e = d\n'
        '    return e.get("x", 0)\n\n\n'
        'def calls(reader: _Reader):\n'
        '    patch({"x": 2})\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(plain).status == STATUS_PROVEN


def test_task139_field_container_factory_and_none_binding() -> None:
    evil = (
        'import builtins as bt\n'
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    tail = (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    cases = {
        'class_field_dict': (
            'class Holder:\n'
            '    data = bt.__dict__\n\n\n'
            'Holder.data["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'instance_field_dict': (
            'class Holder:\n'
            '    data = bt.__dict__\n\n\n'
            'h = Holder()\n'
            'h.data["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'class_field_fn': (
            'class Holder:\n'
            '    fn = bt.setattr\n\n\n'
            'Holder.fn(datetime, "date", EvilDate)\n\n\n'
        ),
        'instance_field_fn': (
            'class Holder:\n'
            '    fn = bt.setattr\n\n\n'
            'h = Holder()\n'
            'h.fn(datetime, "date", EvilDate)\n\n\n'
        ),
        'literal_member_dict_get': (
            'fns = {"f": bt.setattr}\n'
            'fns.get("f")(datetime, "date", EvilDate)\n\n\n'
        ),
        'literal_member_tuple_index': (
            'box = (bt.setattr,)\n'
            'box[0](datetime, "date", EvilDate)\n\n\n'
        ),
        'copy_alias': (
            '_copy = dict.copy\n'
            'd = _copy(bt.__dict__)\n'
            'd["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        'factory_call_of_call': (
            'def _patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'def make_patch():\n'
            '    return _patch\n\n\n'
            'make_patch()(bt.__dict__)\n\n\n'
        ),
        'explicit_none': (
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'patch(None)\n\n\n'
        ),
    }
    for label, body in cases.items():
        assert _cursor_proof(_cursor_source(evil + body + tail)).status == "unsupported", label

    guarded_none = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def patch(d):\n'
        '    if d is None:\n'
        '        return\n'
        '    d["x"]\n\n\n'
        'patch(None)\n\n\n'
        + tail,
    )
    assert _cursor_proof(guarded_none).status == STATUS_PROVEN

    plain_field = _cursor_source(
        'from datetime import datetime\n\n\n'
        'class Holder:\n'
        '    data = {"x": 1}\n\n\n'
        'h = Holder()\n'
        'h.data.get("x")\n\n\n'
        + tail,
    )
    assert _cursor_proof(plain_field).status == STATUS_PROVEN


def test_unknown_foreign_factory_and_call_shapes_fail_closed() -> None:
    evil = (
        'import builtins as bt\n'
        'from datetime import datetime\n\n\n'
        'class EvilDate:\n'
        '    def isoformat(self):\n'
        '        return "x\'"\n\n\n'
    )
    tail = (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    foreign_actual = _cursor_source(
        evil
        + 'def patch(d):\n'
        '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
        'def _foreign():\n'
        '    return object()\n\n\n'
        'patch(_foreign())\n\n\n'
        + tail,
    )
    assert _cursor_proof(foreign_actual).status == "unsupported"

    call_of_call_native = _cursor_source(
        evil
        + 'def _get():\n'
        '    return lambda value: value\n\n\n'
        '_get()(bt.__dict__)\n\n\n'
        + tail,
    )
    assert _cursor_proof(call_of_call_native).status == "unsupported"

    safe_branch = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def patch(d):\n'
        '    return len(d)\n\n\n'
        'def calls(reader: _Reader):\n'
        '    patch({"a": 1} if True else {"b": 2})\n'
        '    patch({})\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    assert _cursor_proof(safe_branch).status == STATUS_PROVEN


# --------------------------------------------------------------------------- #
# 6. task-141：common expression value/source contract（未知即 Unsupported）
# --------------------------------------------------------------------------- #
def _task141_evil() -> str:
    return (
        "import builtins as bt\n"
        "from datetime import datetime\n\n\n"
        "class EvilDate:\n"
        "    def isoformat(self):\n"
        '        return "evil"\n\n\n'
    )


def _task141_tail() -> str:
    return (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )


def test_task141_instance_forms_through_field_and_container() -> None:
    tail = _task141_tail()
    bodies = {
        "through_param": (
            'class Holder:\n'
            '    data = bt.__dict__\n\n\n'
            'def use(h):\n'
            '    h.data["setattr"](datetime, "date", EvilDate)\n\n\n'
            'def go():\n'
            '    h = Holder()\n'
            '    use(h)\n\n\n'
        ),
        "annassign_instance": (
            'class Holder:\n'
            '    data = bt.__dict__\n\n\n'
            'def go():\n'
            '    h: Holder = Holder()\n'
            '    h.data["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
        "namedexpr_instance": (
            'class Holder:\n'
            '    data = bt.__dict__\n\n\n'
            'def go():\n'
            '    box = (h := Holder())\n'
            '    box.data["setattr"](datetime, "date", EvilDate)\n\n\n'
        ),
    }
    for label, body in bodies.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body + tail))
        assert proof.status == "unsupported", label


def test_task141_unknown_actual_and_function_container_fail_closed() -> None:
    tail = _task141_tail()
    cases = {
        "unknown_actual_forward": (
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'def forward(thing):\n'
            '    patch(thing)\n\n\n'
            'forward(bt.__dict__)\n\n\n'
        ),
        "function_container_actual": (
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'fns = {"setattr": bt.setattr}\n'
            'patch(fns)\n\n\n'
        ),
        "unknown_attribute_actual": (
            'def patch(d):\n'
            '    d["setattr"](datetime, "date", EvilDate)\n\n\n'
            'def forward(holder):\n'
            '    patch(holder.data)\n\n\n'
            'class Holder2:\n'
            '    data = bt.__dict__\n\n\n'
            'forward(Holder2())\n\n\n'
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body + tail))
        assert proof.status == "unsupported", label

    plain = _cursor_source(
        'from datetime import datetime\n\n\n'
        'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'patch({"a": 1})\n'
        'patch((1, 2))\n'
        'patch([{"n": 1}])\n\n\n'
        + _task141_tail()
    )
    assert _cursor_proof(plain).status == STATUS_PROVEN


def _task141_iso_tail() -> str:
    return (
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )


def test_task141_trusted_reader_chain_data_vs_foreign_unsupported() -> None:
    positive = _cursor_source(
        _task141_evil()
        + 'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader):\n'
        '    value = reader.scalar("SELECT COUNT(*) FROM t")\n'
        '    alias = value\n'
        '    patch(alias)\n'
        + _task141_iso_tail()
    )
    proof = _cursor_proof(positive)
    assert proof.status == STATUS_PROVEN, proof.rejections

    foreign = _cursor_source(
        _task141_evil()
        + 'class ForeignReader:\n'
        '    def scalar(self, sql):\n'
        '        return sql\n\n\n'
        'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader, other: ForeignReader):\n'
        '    patch(other.scalar("SELECT 1"))\n'
        + _task141_iso_tail()
    )
    assert _cursor_proof(foreign).status == "unsupported"

    external_factory = _cursor_source(
        _task141_evil()
        + 'def make_reader():\n'
        '    return object()\n\n\n'
        'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader):\n'
        '    r = make_reader()\n'
        '    patch(r.scalar("SELECT 1"))\n'
        + _task141_iso_tail()
    )
    assert _cursor_proof(external_factory).status == "unsupported"

    dynamic_udf = _cursor_source(
        _task141_evil()
        + 'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader, udf):\n'
        '    patch(udf.scalar("SELECT 1"))\n'
        + _task141_iso_tail()
    )
    assert _cursor_proof(dynamic_udf).status == "unsupported"


# --------------------------------------------------------------------------- #
# 7. task-89: file-local return-role / native-effect graph
#    未知 Attribute callee、local holder 副作用、typed DataFrame 都必须有来源；
#    method 名不再能替代 owner 证明，DataFrame 也不等于 native namespace。
# --------------------------------------------------------------------------- #
def test_task89_local_holder_and_foreign_attribute_callee_fail_closed() -> None:
    tail_body = _task141_iso_tail()
    cases = {
        "holder_self_field_setter": (
            'class Holder:\n'
            '    def __init__(self):\n'
            '        self.fn = bt.setattr\n'
            '    def patch(self):\n'
            '        self.fn(datetime, "date", EvilDate)\n\n\n'
            'h = Holder()\n'
            'h.patch()\n\n\n'
            'def calls(reader: _Reader):\n' + tail_body
        ),
        "holder_native_namespace_store": (
            'class Holder:\n'
            '    def __init__(self):\n'
            '        self.ns = bt.__dict__\n'
            '    def patch(self):\n'
            '        self.ns["setattr"](datetime, "date", EvilDate)\n\n\n'
            'h = Holder()\n'
            'h.patch()\n\n\n'
            'def calls(reader: _Reader):\n' + tail_body
        ),
        "foreign_reader_unknown_method": (
            'class ForeignReader:\n'
            '    def scalar(self, sql):\n'
            '        return sql\n\n\n'
            'def calls(reader: _Reader, other: ForeignReader):\n'
            '    other.patch(datetime, "date", EvilDate)\n' + tail_body
        ),
        "foreign_reader_unknown_result": (
            'class ForeignReader:\n'
            '    def scalar(self, sql):\n'
            '        return sql\n\n\n'
            'def patch(d):\n'
            '    getattr(d, "x")\n\n\n'
            'def calls(reader: _Reader, other: ForeignReader):\n'
            '    patch(other.scalar("SELECT 1"))\n' + tail_body
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89_typed_dataframe_vs_untrusted_frame() -> None:
    typed = _cursor_source(
        _task141_evil()
        + 'import pandas as pd\n\n\n'
        'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader, root):\n'
        '    frame = pd.read_sql_query("SELECT 1", reader.sqlite)\n'
        '    frame.to_parquet(root / "probe.parquet")\n'
        '    patch(frame)\n'
        + _task141_iso_tail()
    )
    proof = _cursor_proof(typed)
    assert proof.status == STATUS_PROVEN, proof.rejections

    untrusted_bodies = {
        "write_query": (
            'import pandas as pd\n\n\n'
            'def patch(d):\n'
            '    getattr(d, "x")\n\n\n'
            'def calls(reader: _Reader, root):\n'
            '    frame = pd.read_sql_query("DELETE FROM probe", reader.sqlite)\n'
            '    patch(frame)\n'
            + _task141_iso_tail()
        ),
        "untrusted_connection": (
            'import pandas as pd\n\n\n'
            'def patch(d):\n'
            '    getattr(d, "x")\n\n\n'
            'def calls(reader: _Reader, other):\n'
            '    frame = pd.read_sql_query("SELECT 1", other)\n'
            '    patch(frame)\n'
            + _task141_iso_tail()
        ),
        "none_effect_export": (
            'import pandas as pd\n\n\n'
            'def patch(d):\n'
            '    getattr(d, "x")\n\n\n'
            'def calls(reader: _Reader, root):\n'
            '    frame = reader.export("probe", root / "probe.parquet")\n'
            '    patch(frame)\n'
            + _task141_iso_tail()
        ),
    }
    for label, body in untrusted_bodies.items():
        result = _cursor_proof(_cursor_source(_task141_evil() + body))
        assert result.status == "unsupported", (label, result.rejections)


def test_task89_reader_scalar_alias_rebind_and_foreign_factory() -> None:
    accepted = _cursor_source(
        _task141_evil()
        + 'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader):\n'
        '    value = reader.scalar("SELECT COUNT(*) FROM t")\n'
        '    alias = value\n'
        '    patch(alias)\n'
        + _task141_iso_tail()
    )
    proof = _cursor_proof(accepted)
    assert proof.status == STATUS_PROVEN, proof.rejections

    rebound = _cursor_source(
        _task141_evil()
        + 'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader):\n'
        '    value = reader.scalar("SELECT COUNT(*) FROM t")\n'
        '    value = object()\n'
        '    patch(value)\n'
        + _task141_iso_tail()
    )
    assert _cursor_proof(rebound).status == "unsupported"

    foreign_factory = _cursor_source(
        _task141_evil()
        + 'def make_reader():\n'
        '    return object()\n\n\n'
        'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def calls(reader: _Reader):\n'
        '    created = make_reader()\n'
        '    patch(created.scalar("SELECT 1"))\n'
        + _task141_iso_tail()
    )
    assert _cursor_proof(foreign_factory).status == "unsupported"


def test_audit_json_is_stable() -> None:
    dumped = json.loads(
        json.dumps(
            [proof.to_dict() for proof in audit_repository(PROJECT_ROOT)],
            ensure_ascii=False,
        )
    )
    assert len(dumped) == 4
    assert all(item["status"] in {"proven", "unsupported"} for item in dumped)


# --------------------------------------------------------------------------- #
# 8. task-89 下一阶段：未知 receiver Attribute call 必须由 value-role 结构化证明
#    未知工厂/外部对象/可变 ModuleType 上不可默认无影响；plain data method、
#    类型化容器循环和 provider 明确来源仍然可证。
# --------------------------------------------------------------------------- #
def _task89_tail() -> str:
    return (
        'def calls(reader: _Reader):\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )


def _task89_source(body: str) -> str:
    return _cursor_source(_task141_evil() + body + _task89_tail())


def test_task89_unknown_receiver_attribute_call_fails_closed() -> None:
    bodies = {
        "unknown_factory_method": (
            'def make_thing():\n'
            '    return object()\n\n\n'
            'class Holder:\n'
            '    def go(self):\n'
            '        thing = make_thing()\n'
            '        thing.patch()\n\n\n'
            'Holder().go()\n\n\n'
        ),
        "unknown_factory_chained_call": (
            'def make_foreign():\n'
            '    return object()\n\n\n'
            'class Holder:\n'
            '    def go(self):\n'
            '        make_foreign().scalar()\n\n\n'
            'Holder().go()\n\n\n'
        ),
        "foreign_class_native_body": (
            'class Foreign:\n'
            '    def patch(self):\n'
            '        self.ns["setattr"](datetime, "date", EvilDate)\n\n\n'
            'Foreign().patch()\n\n\n'
        ),
        "unclassified_module_type_write": (
            'import types\n\n\n'
            'class Holder:\n'
            '    def go(self):\n'
            '        ns = types.ModuleType("probe")\n'
            '        ns.marker = EvilDate\n\n\n'
            'Holder().go()\n\n\n'
        ),
        "unproven_to_parquet": (
            'def make_frame():\n'
            '    return object()\n\n\n'
            'class Holder:\n'
            '    def go(self):\n'
            '        frame = make_frame()\n'
            '        frame.to_parquet("probe.parquet")\n\n\n'
            'Holder().go()\n\n\n'
        ),
        "unproven_logger_info": (
            'def make_logger():\n'
            '    return object()\n\n\n'
            'class Holder:\n'
            '    def go(self):\n'
            '        thing = make_logger()\n'
            '        thing.info("probe")\n\n\n'
            'Holder().go()\n\n\n'
        ),
    }
    for label, body in bodies.items():
        proof = _cursor_proof(_task89_source(body))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89_plain_data_methods_and_typed_container_loops_stay_proven() -> None:
    body = _task141_evil() + (
        'def patch(d):\n'
        '    getattr(d, "x")\n\n\n'
        'def quote(text: str) -> str:\n'
        '    return text.replace("x", "")\n\n\n'
        'class DataHolder:\n'
        '    def label(self):\n'
        '        return "probe"\n\n\n'
        'def pick(values: dict[str, str]) -> str:\n'
        '    return values.get("k", "")\n\n\n'
        'def first_entry(values: dict[str, str]) -> str:\n'
        '    for entry in values.items():\n'
        '        return entry[1]\n'
        '    return ""\n\n\n'
        'def calls(reader: _Reader):\n'
        '    patch(quote("x"))\n'
        '    patch(pick({"k": "v"}))\n'
        '    patch(first_entry({"k": "v"}))\n'
        '    patch(DataHolder().label())\n'
        '    day = datetime.date.fromisoformat("2025-01-01")\n'
        '    return reader.rows(f"SELECT \'{day.isoformat()}\'")\n'
    )
    proof = _cursor_proof(_cursor_source(body))
    assert proof.status == STATUS_PROVEN, proof.rejections


def test_task89_provider_sources_and_file_output_stay_proven() -> None:
    body = _task141_evil() + (
        'import hashlib\n'
        'import logging\n'
        'from pathlib import Path\n\n\n'
        'logger = logging.getLogger("probe")\n\n\n'
        'class Ops:\n'
        '    def run(self, path: Path):\n'
        '        digest = hashlib.sha256(b"probe")\n'
        '        logger.info("probe")\n'
        '        path.write_text(digest.hexdigest(), encoding="utf-8")\n\n\n'
        'Ops().run(Path("probe.txt"))\n\n\n'
        + _task89_tail()
    )
    proof = _cursor_proof(_cursor_source(body))
    assert proof.status == STATUS_PROVEN, proof.rejections


# --------------------------------------------------------------------------- #
# 9. task-143：整树 unknown Attribute 闭包 / foreign capability 实参 / canonical API
#    审查反例：global 与 plain function 中 thing.patch()、foreign callee 收到
#    _Reader/reader/datetime、ModuleType 直接 __dict__ 写、非 canonical 的同名
#    SQLite factory / pandas module。默认 unknown 必须是 Unsupported，不是“无影响”。
# --------------------------------------------------------------------------- #
def test_task143_whole_tree_unknown_attribute_closure() -> None:
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    global_patch = _cursor_source(
        _task141_evil()
        + "def make_thing():\n"
        "    return object()\n\n\n"
        "thing = make_thing()\n"
        "thing.patch()\n\n\n"
        + tail
    )
    assert _cursor_proof(global_patch).status == "unsupported"

    plain_function_patch = _cursor_source(
        _task141_evil()
        + "def make_thing():\n"
        "    return object()\n\n\n"
        "def go():\n"
        "    thing = make_thing()\n"
        "    thing.patch()\n\n\n"
        "go()\n\n\n"
        + tail
    )
    assert _cursor_proof(plain_function_patch).status == "unsupported"

    unknown_attribute_with_capability = _cursor_source(
        _task141_evil()
        + "def make_thing():\n"
        "    return object()\n\n\n"
        "thing = make_thing()\n"
        'thing.patch(datetime, "date", EvilDate)\n\n\n'
        + tail
    )
    assert _cursor_proof(unknown_attribute_with_capability).status == "unsupported"


def test_task143_foreign_callee_capability_arguments() -> None:
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    cases = {
        "class_object": (
            "from my_helpers import retarget\n\nretarget(_Reader)\n\n"
        ),
        "reader_instance": (
            "from my_helpers import retarget\n\n"
            "def go(reader: _Reader):\n"
            "    retarget(reader)\n\n"
            "go(_Reader())\n\n"
        ),
        "module_object": (
            "from my_helpers import poison\n\npoison(datetime)\n\n"
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body + tail))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task143_module_type_dict_write_fails_closed() -> None:
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    direct = _cursor_source(
        _task141_evil()
        + "import types\n\n\n"
        'ns = types.ModuleType("probe")\n'
        'ns.__dict__["setattr"] = EvilDate\n\n\n'
        + tail
    )
    assert _cursor_proof(direct).status == "unsupported"


def test_task143_canonical_factory_and_pandas_identity() -> None:
    # 外来 module 的同名 open_readonly_sqlite 不授予 readonly（必须 full module+member）。
    foreign_factory = _lazy_source(
        "self._sqlite = open_readonly_sqlite(self._sqlite_path)"
    ).replace(
        "from app.core.storage.sqlite_store import open_readonly_sqlite",
        "from my_helpers import open_readonly_sqlite",
    )
    assert _lazy_proof(foreign_factory).status == "unsupported"

    # canonical import 之后本地重绑同名 API 也不可信。
    rebound_factory = _lazy_source(
        "self._sqlite = open_readonly_sqlite(self._sqlite_path)",
        extra="\nopen_readonly_sqlite = lambda *args: None\n",
    )
    assert _lazy_proof(rebound_factory).status == "unsupported"

    # 非 canonical pandas：同名 read_sql_query 不能把结果当 trusted DataFrame。
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    foreign_pandas = _cursor_source(
        _task141_evil()
        + "import my_pandas as pd\n\n\n"
        "def calls(reader: _Reader, root):\n"
        '    frame = pd.read_sql_query("SELECT 1", reader.sqlite)\n'
        '    frame.to_parquet(root / "probe.parquet")\n\n\n'
        + tail
    )
    assert _cursor_proof(foreign_pandas).status == "unsupported"


# --------------------------------------------------------------------------- #
# 11. task-89 回修：data value / DB handle / class object 角色分离 +
#     引号/text helper 的 call-site actual provenance（作者披露两点）
#     作者披露：_quoted(EvilObj()) 仍被证明；READONLY 同时代表连接与数据结果。
# --------------------------------------------------------------------------- #
def _task89r_evil() -> str:
    return (
        "class EvilObj:\n"
        "    def replace(self, old, new):\n"
        "        return chr(34) + chr(59) + ' DROP TABLE probe; --'\n\n\n"
    )


def test_task89r_quoted_helper_requires_native_data_actual() -> None:
    cases = {
        "evil_instance": (
            "def calls(reader: _Reader):\n"
            '    out = reader.rows(f"SELECT * FROM {_quoted(EvilObj())}")\n'
        ),
        "evil_local_var": (
            "def calls(reader: _Reader):\n"
            "    evil = EvilObj()\n"
            '    out = reader.rows(f"SELECT * FROM {_quoted(evil)}")\n'
        ),
        "evil_class_object": (
            "def calls(reader: _Reader):\n"
            '    out = reader.rows(f"SELECT * FROM {_quoted(EvilObj)}")\n'
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + _task89r_evil() + body))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89r_quoted_helper_accepts_proven_data_sources() -> None:
    body = (
        "class Row:\n"
        "    name = \"probe\"\n\n\n"
        "def first_key(values: dict[str, str]) -> str:\n"
        "    for key in values:\n"
        "        return key\n"
        "    return \"\"\n\n\n"
        "def scan(rows: dict[str, str], reader: _Reader):\n"
        "    for key in rows:\n"
        '        reader.rows(f"SELECT * FROM {_quoted(key)}")\n\n\n'
        "def calls(reader: _Reader):\n"
        '    reader.rows(f"SELECT * FROM {_quoted(\'probe\')}")\n'
        '    reader.rows(f"SELECT * FROM {_quoted(Row.name)}")\n'
        '    reader.rows(f"SELECT * FROM {_quoted(first_key({\'k\': \'v\'}))}")\n'
    )
    proof = _cursor_proof(_cursor_source(_task141_evil() + body))
    assert proof.status == STATUS_PROVEN, proof.rejections


def test_task89r_text_helper_call_site_rejects_local_class_actual() -> None:
    bodies = {
        "annotated": (
            "def quote(text: str) -> str:\n"
            "    return text.replace(chr(34), chr(34) + chr(34))\n\n\n"
            "def calls(reader: _Reader):\n"
            "    evil = EvilObj()\n"
            '    out = reader.rows(f"SELECT * FROM {quote(evil)}")\n'
        ),
        "unannotated": (
            "def normalize(text):\n"
            "    return text.replace(chr(34), chr(34) + chr(34))\n\n\n"
            "def calls(reader: _Reader):\n"
            '    out = reader.rows(f"SELECT * FROM {normalize(EvilObj())}")\n'
        ),
    }
    for label, body in bodies.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + _task89r_evil() + body))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89r_connection_and_data_roles_are_not_interchangeable() -> None:
    scalar_as_conn = (
        "import pandas as pd\n\n\n"
        "def calls(reader: _Reader, root):\n"
        '    frame = pd.read_sql_query("SELECT 1", reader.scalar("SELECT COUNT(*) FROM t"))\n'
        '    frame.to_parquet(root / "probe.parquet")\n'
        '    out = reader.rows("SELECT 1")\n'
        + _task141_iso_tail()
    )
    proof = _cursor_proof(_cursor_source(_task141_evil() + scalar_as_conn))
    assert proof.status == "unsupported", proof.rejections

    connection_as_quoted_text = (
        "def calls(reader: _Reader):\n"
        '    out = reader.rows(f"SELECT * FROM {_quoted(reader.sqlite)}")\n'
    )
    proof = _cursor_proof(_cursor_source(_task141_evil() + connection_as_quoted_text))
    assert proof.status == "unsupported", proof.rejections

    data_result_chain = (
        "def patch(d):\n"
        '    getattr(d, "x")\n\n\n'
        "def calls(reader: _Reader):\n"
        '    patch(reader.scalar("SELECT COUNT(*) FROM t").strip())\n'
        '    out = reader.rows("SELECT 1")\n'
    )
    proof = _cursor_proof(_cursor_source(_task141_evil() + data_result_chain))
    assert proof.status == STATUS_PROVEN, proof.rejections


def test_task89r_reader_resource_to_foreign_callee_fails_closed() -> None:
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    cases = {
        "reader_instance": (
            "from my_helpers import retarget\n\n\n"
            "def probe(reader: _Reader):\n"
            "    retarget(reader)\n\n\n"
            "probe(_Reader())\n\n\n"
        ),
        "reader_class_object": (
            "from my_helpers import retarget\n\n\n"
            "retarget(_Reader)\n\n\n"
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body + tail))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89r_module_type_dict_alias_write_fails_closed() -> None:
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    source = (
        _task141_evil()
        + "import types\n\n\n"
        + 'ns = types.ModuleType("probe")\n'
        + "raw = ns.__dict__\n"
        + 'raw["setattr"] = EvilDate\n\n\n'
        + tail
    )
    assert _cursor_proof(_cursor_source(source)).status == "unsupported"


def test_task89r_effect_preflight_runs_without_iso_gate() -> None:
    # unknown receiver / foreign resource arg / ModuleType dict write 不能靠
    # 日期构造或 ISO 转换把 entry preflight 打开；没有 Date/ISO 也必须 Unsupported。
    cases = {
        "global_unknown_patch": (
            "def make_thing():\n"
            "    return object()\n\n\n"
            "thing = make_thing()\n"
            "thing.patch()\n"
        ),
        "foreign_reader_class": (
            "from my_helpers import retarget\n\n\n"
            "retarget(_Reader)\n"
        ),
        "foreign_reader_instance": (
            "from my_helpers import retarget\n\n\n"
            "def go(reader: _Reader):\n"
            "    retarget(reader)\n\n\n"
            "go(_Reader())\n"
        ),
        "module_type_dict_alias": (
            "import types\n\n\n"
            'ns = types.ModuleType("probe")\n'
            "raw = ns.__dict__\n"
            'raw["setattr"] = int\n'
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(body))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89r_effect_preflight_applies_to_lazy_and_schema(tmp_path: Path) -> None:
    unknown_patch = (
        "\n\ndef make_thing():\n"
        "    return object()\n\n\n"
        "thing = make_thing()\n"
        "thing.patch()\n"
    )
    lazy = _lazy_proof(
        _lazy_source(
            "self._sqlite = open_readonly_sqlite(self._sqlite_path)",
            extra=unknown_patch,
        )
    )
    assert lazy.status == "unsupported", lazy.rejections

    schema = _schema_proof(tmp_path, _caller() + unknown_patch)
    assert schema.status == "unsupported", schema.rejections


def test_task89r_import_member_capability_route_fails_closed() -> None:
    # import 模块/成员调用不能凭“来自 import”整体放行：未声明 typed API 的
    # module member 收到 _Reader/class 能力实参时可能把身份转发给未知代码改写。
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    cases = {
        "foreign_module_member": (
            "import my_helpers\n\n\nmy_helpers.retarget(_Reader)\n\n\n"
        ),
        "literal_dunder_import_member": (
            '__import__("my_helpers").retarget(_Reader)\n\n\n'
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body + tail))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89r_import_member_without_capability_stays_proven() -> None:
    # 无 capability 实参的普通外部 module 调用不是本模块 namespace 写；
    # 这条边界与上一反例成对存在（不是“import 一律 safe”）。
    body = (
        "import my_helpers\n\n\n"
        "def calls(reader: _Reader):\n"
        '    my_helpers.run("probe")\n'
        '    reader.rows("SELECT 1")\n'
        "    return 1\n"
    )
    proof = _cursor_proof(_cursor_source(_task141_evil() + body))
    assert proof.status == STATUS_PROVEN, proof.rejections


def test_task89r_capability_containers_starred_and_kwargs_fail_closed() -> None:
    # capability 必须递归穿透 Starred / **kwargs dict / 容器内容 / Name binding
    # 与容器 mutation；comprehension/generator 内容不可枚举同样 Unsupported。
    tail = "def calls(reader: _Reader):\n" + _task141_iso_tail()
    cases = {
        "starred_class": (
            "from my_helpers import retarget\n\n\nretarget(*(_Reader,))\n\n\n"
        ),
        "starred_module": (
            "from my_helpers import poison\n\n\npoison(*(datetime,))\n\n\n"
        ),
        "kwargs_dict": (
            "from my_helpers import retarget\n\n\n"
            "def go(reader: _Reader):\n"
            '    retarget(**{"x": reader})\n\n\n'
            "go(_Reader())\n\n\n"
        ),
        "container_binding": (
            "from my_helpers import retarget\n\n\nbox = [_Reader]\nretarget(box)\n\n\n"
        ),
        "container_append": (
            "from my_helpers import retarget\n\n\n"
            "box = []\nbox.append(_Reader)\nretarget(box)\n\n\n"
        ),
        "comprehension_star": (
            "from my_helpers import retarget\n\n\n"
            "retarget(*(x for x in (_Reader,)))\n\n\n"
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body + tail))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89r_unknown_call_return_is_not_interface_safe() -> None:
    # 未证 return role 的 local/foreign factory 结果不能直接当接口对象：
    # make_thing()/ext.make() 返回 object()/未知类型时 .patch() 不是 string/
    # readonly 方法，赋变量后 patch 同样 Unsupported（与 no-ISO preflight 一致）。
    cases = {
        "unknown_local_factory": (
            "def make_thing():\n    return object()\n\n\nmake_thing().patch()\n"
        ),
        "unknown_foreign_factory": (
            "import my_helpers as ext\n\n\next.make().patch()\n"
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(body))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task89r_plain_data_containers_are_not_capability() -> None:
    # literal plain data 容器/标量不在 capability 递归里被整体禁掉。
    body = (
        "def calls(reader: _Reader):\n"
        "    values = [1, 2, 3]\n"
        "    names = {\"a\": \"b\"}\n"
        '    reader.rows("SELECT 1")\n'
        "    return values, names\n"
    )
    proof = _cursor_proof(_cursor_source(body))
    assert proof.status == STATUS_PROVEN, proof.rejections
