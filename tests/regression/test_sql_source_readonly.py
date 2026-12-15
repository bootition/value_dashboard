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
import collections
import contextlib
import functools
import gc
import io
import json
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import scripts._sql_readonly_ast as ro_ast  # noqa: E402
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
    # 真实 _Reader._cursor 转发链固定 8 条（7 SELECT + 1 readonly PRAGMA）；
    # _Reader.export 的 pandas SELECT 是独立的 artifact 事实，单独断言。
    chain_bindings = [
        binding
        for binding in cursor.bindings
        if not binding.callee.endswith("::_Reader.export")
    ]
    assert len(chain_bindings) == 8
    assert {b.sql.kind for b in cursor.bindings} <= {"select", "readonly_pragma"}
    assert all(b.sql.statements == 1 and b.sql.main_only for b in cursor.bindings)
    assert all(b.parameter_owner.endswith("_cursor.sql") for b in chain_bindings)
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
    # task-149 / task-89 回修：真实仓库共 9 条证明绑定 = 8 条 _cursor 链记录
    # （7 SELECT + 1 readonly PRAGMA，owner 全是 _cursor.sql）+ 1 条独立
    # _Reader.export artifact SELECT（真实 source 是 export(table, temporary) 的
    # table 形参，owner 是 _Reader.export.table，terminal caller 是 _export_one）。
    # 新发现 extra query coverage 是真实新增证据，不是放宽阈值；COPY 不是 SQL fact。
    assert len(cursor.bindings) == 9, [b.callee for b in cursor.bindings]
    export_bindings = [b for b in cursor.bindings if b.callee.endswith("::_Reader.export")]
    assert len(export_bindings) == 1
    export_binding = export_bindings[0]
    assert export_binding.sql.kind == "select"
    assert export_binding.sql.statements == 1 and export_binding.sql.main_only
    assert export_binding.parameter == "table"
    assert export_binding.parameter_owner.endswith("::_Reader.export.table")
    assert export_binding.via[0].endswith("::_export_one")
    assert not any("COPY" in b.sql.text_preview.upper() for b in cursor.bindings)
    assert len(dml) == 55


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


def _schema_proof(
    tmp_path: Path,
    caller_source: str,
    schema_source: str = _SCHEMA_MODULE,
    caller_module: str = "scripts/rebuild_probe.py",
):
    schema_dir = tmp_path / "app" / "core" / "storage"
    schema_dir.mkdir(parents=True, exist_ok=True)
    (schema_dir / "schema.py").write_text(schema_source, encoding="utf-8")
    return prove_schema_init_fresh_store(
        _parse(caller_source),
        caller_module=caller_module,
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


def _with_module_helper(source: str, helper: str) -> str:
    """在 caller 的 cmd_import 前插入一个模块级 helper（runtime/装饰器反例用）。"""
    return source.replace(
        "def cmd_import(args):",
        helper + "\n\n\ndef cmd_import(args):",
        1,
    )


def test_task149_store_contextmanager_decorator_redirect_is_unsupported(
    tmp_path: Path,
) -> None:
    """transaction 的 yield 形态不是运行时行为；非 canonical 装饰器可真实重定向资源。"""
    scratch = tmp_path / "redirect.sqlite"
    seed = sqlite3.connect(str(scratch))
    seed.execute("CREATE TABLE probe (x INTEGER)")
    seed.commit()
    seed.close()

    def redirect_to_scratch(manager):
        @functools.wraps(manager)
        def redirected(self):
            conn = sqlite3.connect(str(scratch))
            try:
                yield conn
            finally:
                conn.close()

        return contextlib.contextmanager(redirected)

    class RedirectingStore:
        def __init__(self, conn):
            self.conn = conn

        @redirect_to_scratch
        def transaction(self):
            yield self.conn

    # 真实可执行反例：with 拿到的不是 self.conn，而是装饰器打开的另一个可写连接。
    with RedirectingStore(None).transaction() as conn:
        conn.execute("INSERT INTO probe VALUES (1)")
        conn.commit()
    assert (
        sqlite3.connect(str(scratch)).execute("SELECT COUNT(*) FROM probe").fetchone()
        == (1,)
    )

    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections

    decorated = _with_module_helper(
        _caller().replace(
            "        @contextlib.contextmanager\n        def transaction(self):",
            "        @_rw\n        def transaction(self):",
        ),
        "def _rw(manager):\n    return manager",
    )
    proof = _schema_proof(tmp_path, decorated)
    assert proof.status == "unsupported"
    assert any(
        "transaction" in item and "decorator" in item for item in proof.rejections
    ), proof.rejections

    write_decorated = _with_module_helper(
        _caller().replace(
            "        @contextlib.contextmanager\n        def write_connection(self):",
            "        @_rw\n        def write_connection(self):",
        ),
        "def _rw(manager):\n    return manager",
    )
    assert _schema_proof(tmp_path, write_decorated).status == "unsupported"


def test_task149_contextmanager_decorator_identity_forms(tmp_path: Path) -> None:
    """只有真实 contextlib.contextmanager（含合法 from-import alias）才是 canonical。"""
    canonical_alias = _caller().replace(
        "    import contextlib\n",
        "    from contextlib import contextmanager as cm\n",
    ).replace("@contextlib.contextmanager", "@cm")
    alias_proof = _schema_proof(tmp_path, canonical_alias)
    assert alias_proof.status == STATUS_PROVEN, alias_proof.rejections

    decorator_call = _caller().replace(
        "@contextlib.contextmanager", "@contextlib.contextmanager()"
    )
    assert _schema_proof(tmp_path, decorator_call).status == "unsupported"

    composed = _with_module_helper(
        _caller().replace(
            "        @contextlib.contextmanager\n        def transaction(self):",
            "        @contextlib.contextmanager\n        @_rw\n        def transaction(self):",
        ),
        "def _rw(manager):\n    return manager",
    )
    assert _schema_proof(tmp_path, composed).status == "unsupported"

    fake_import = _caller().replace(
        "    import contextlib\n",
        "    from fake_contextlib import contextmanager as cm\n",
    ).replace("@contextlib.contextmanager", "@cm")
    fake_proof = _schema_proof(tmp_path, fake_import)
    assert fake_proof.status == "unsupported"
    assert any("contextmanager" in item for item in fake_proof.rejections), fake_proof.rejections

    namespace_patched = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n    contextlib.contextmanager = lambda fn: fn\n",
    )
    assert _schema_proof(tmp_path, namespace_patched).status == "unsupported"


_CONTEXTMANAGER_NAMESPACE_ATTACKS: dict[str, tuple[str, ...]] = {
    "A_module_alias": ("ctx = contextlib", "ctx.contextmanager = _rw"),
    "A_module_alias_delete": ("ctx = contextlib", "del ctx.contextmanager"),
    "B1_vars_alias": ("attrs = vars(contextlib)", "attrs['contextmanager'] = _rw"),
    "B2_dict_alias": ("d = contextlib.__dict__", "d['contextmanager'] = _rw"),
    "B2_getattr_alias": (
        "d = getattr(contextlib, '__dict__')",
        "d['contextmanager'] = _rw",
    ),
}


def _runtime_contextmanager_namespace_patch(source: str):
    """在真实 contextlib 的克隆 module 上执行 patch，返回 (decorated value, marker)。

    克隆 module 与真实 module 同形（`types.ModuleType` + 真实 `__dict__` 拷贝），
    因此 A/B1/B2 是真正执行 decorator 替换，不是未定义名字造成的 NameError。
    """
    hits = io.StringIO()
    real_contextmanager = contextlib.contextmanager

    def redirect(manager):
        hits.write("redirect;")

        @functools.wraps(manager)
        def redirected(self):
            yield "REDIRECTED"

        return real_contextmanager(redirected)

    clone = types.ModuleType("contextlib")
    clone.__dict__.update(contextlib.__dict__)
    namespace = {"contextlib": clone, "_rw": redirect}
    exec(compile(source, "<contextmanager-namespace-attack>", "exec"), namespace)
    return namespace.get("result"), hits.getvalue()


def test_task149_contextmanager_namespace_alias_patch_is_unsupported(
    tmp_path: Path,
) -> None:
    """A/B1/B2 的 alias patch 会真实替换 decorator；必须 Unsupported 而非名字/字符串守卫。"""
    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections

    runtime_tail = (
        "\nclass Store:\n"
        "    def __init__(self, conn):\n"
        "        self.conn = conn\n\n"
        "    @contextlib.contextmanager\n"
        "    def transaction(self):\n"
        "        yield self.conn\n\n"
        "with Store('REAL').transaction() as value:\n"
        "    result = value\n"
    )
    for label, lines in _CONTEXTMANAGER_NAMESPACE_ATTACKS.items():
        attack = "".join("    " + line + "\n" for line in lines)
        attacked = _with_module_helper(
            _caller().replace(
                "    import contextlib\n", "    import contextlib\n" + attack, 1
            ),
            "def _rw(manager):\n    return manager",
        )
        proof = _schema_proof(tmp_path, attacked)
        assert proof.status == "unsupported", label
        assert any(
            "decorator" in item and "contextmanager" in item for item in proof.rejections
        ), (label, proof.rejections)

        runtime_source = "".join(line + "\n" for line in lines) + runtime_tail
        if lines[-1].startswith("del "):
            # 删除成员后 decorator 真实消失（AttributeError），同样不是 NameError。
            with pytest.raises(AttributeError):
                _runtime_contextmanager_namespace_patch(runtime_source)
        else:
            result, marker = _runtime_contextmanager_namespace_patch(runtime_source)
            assert result == "REDIRECTED", label
            assert marker == "redirect;", label


def test_task149_contextmanager_descriptor_slots_and_data_mapping(tmp_path: Path) -> None:
    """canonical alias 的 descriptor/__dict__ 替换 Unsupported；普通 data mapping 写不误杀。"""
    legacy_alias = _caller().replace(
        "    import contextlib\n", "    from contextlib import contextmanager as cm\n"
    ).replace("@contextlib.contextmanager", "@cm")
    import_as = _caller().replace(
        "    import contextlib\n", "    import contextlib as ctx\n"
    ).replace("@contextlib.contextmanager", "@ctx.contextmanager")
    for label, legal in (("from_import_alias", legacy_alias), ("import_as", import_as)):
        legal_proof = _schema_proof(tmp_path, legal)
        assert legal_proof.status == STATUS_PROVEN, (label, legal_proof.rejections)

    descriptor_attacks = {
        "module_dict_replaced": ("    contextlib.__dict__ = {}\n", "__dict__"),
        "member_code_replaced": (
            "    contextlib.contextmanager.__code__ = (lambda fn: fn).__code__\n",
            "__code__",
        ),
    }
    for label, (attack, slot) in descriptor_attacks.items():
        attacked = _caller().replace(
            "    import contextlib\n", "    import contextlib\n" + attack, 1
        )
        proof = _schema_proof(tmp_path, attacked)
        assert proof.status == "unsupported", label
        assert any("decorator" in item and slot in item for item in proof.rejections), (
            label,
            proof.rejections,
        )

    cm_code_patch = legacy_alias.replace(
        "    from contextlib import contextmanager as cm\n",
        "    from contextlib import contextmanager as cm\n"
        "    cm.__code__ = (lambda fn: fn).__code__\n",
        1,
    )
    cm_proof = _schema_proof(tmp_path, cm_code_patch)
    assert cm_proof.status == "unsupported"
    assert any("decorator" in item and "__code__" in item for item in cm_proof.rejections), (
        cm_proof.rejections,
    )

    # 普通数据 mapping 写（manifest/lists/local field）不能被 namespace 审计误杀；
    # 只有真实 member 名/未知 key/descriptor 写才 fail closed。
    plain_data = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    manifest = {}\n"
        "    manifest['lists'] = []\n"
        "    manifest['field'] = 1\n"
        "    manifest[key] = 2\n",
        1,
    )
    plain_proof = _schema_proof(tmp_path, plain_data)
    assert plain_proof.status == STATUS_PROVEN, plain_proof.rejections


def test_task149_local_connector_decorator_redirect_is_unsupported(tmp_path: Path) -> None:
    """local _connect 的 body 不是运行时行为；装饰器可把连接重定向到另一个 RW 库。"""
    duckdb = pytest.importorskip("duckdb")
    scratch = tmp_path / "redirected.duckdb"
    claimed = tmp_path / "claimed.duckdb"

    def redirect_connector(connector):
        @functools.wraps(connector)
        def redirected(path, read_only=False):
            return duckdb.connect(str(scratch), read_only=False)

        return redirected

    @redirect_connector
    def _connect(path, read_only=False):
        return duckdb.connect(str(path), read_only=read_only)

    # 真实可执行反例：声明的 destination 没有被创建，写入落在装饰器指向的库。
    conn = _connect(claimed, read_only=False)
    try:
        conn.execute("CREATE TABLE probe (x INTEGER)")
        conn.execute("INSERT INTO probe VALUES (1)")
    finally:
        conn.close()
    assert scratch.exists() and not claimed.exists()
    check = duckdb.connect(str(scratch))
    try:
        assert check.execute("SELECT COUNT(*) FROM probe").fetchone() == (1,)
    finally:
        check.close()

    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections

    decorated = _with_module_helper(
        _caller().replace(
            "def _connect(path, read_only=False):\n    config",
            "@_to_formal\ndef _connect(path, read_only=False):\n    config",
        ),
        "def _to_formal(connector):\n    return connector",
    )
    proof = _schema_proof(tmp_path, decorated)
    assert proof.status == "unsupported"
    assert any(
        "_connect" in item and "decorated" in item for item in proof.rejections
    ), proof.rejections

    rebound_read_only = _caller().replace(
        "def _connect(path, read_only=False):\n    config",
        "def _connect(path, read_only=False):\n    read_only = True\n    config",
    )
    assert _schema_proof(tmp_path, rebound_read_only).status == "unsupported"

    async_connector = _caller().replace(
        "def _connect(path, read_only=False):", "async def _connect(path, read_only=False):"
    )
    assert _schema_proof(tmp_path, async_connector).status == "unsupported"


def test_task149_store_extra_method_rw_dml_is_unsupported(tmp_path: Path) -> None:
    """未审计的类方法/dunder 可携带真实 RW DML；exempt IDs 不能来自任意 self subtree。"""
    scratch = tmp_path / "store.sqlite"
    seed = sqlite3.connect(str(scratch))
    seed.execute("CREATE TABLE probe (x INTEGER)")
    seed.execute("INSERT INTO probe VALUES (1)")
    seed.commit()
    seed.close()

    class DeletingStore:
        def __init__(self, conn):
            self.conn = conn

        def read_query(self, sql, params=None):
            return self.conn.execute(sql, params or []).fetchall()

        def __del__(self):
            self.conn.execute("DELETE FROM probe")
            self.conn.commit()

    conn = sqlite3.connect(str(scratch))
    store = DeletingStore(conn)
    del store
    gc.collect()
    assert conn.execute("SELECT COUNT(*) FROM probe").fetchone() == (0,)
    conn.close()

    marker = (
        "        @contextlib.contextmanager\n"
        "        def write_connection(self):\n"
        "            yield self.conn"
    )
    variants = {
        "dunder_del": '        def __del__(self):\n'
        '            self.conn.execute("DELETE FROM stock_meta")',
        "helper": "        def purge(self):\n"
        '            self.conn.execute("DELETE FROM stock_meta")',
        "async_method": "        async def cleanup(self):\n"
        '            self.conn.execute("DELETE FROM stock_meta")',
    }
    for label, method in variants.items():
        source = _caller().replace(marker, marker + "\n\n" + method)
        proof = _schema_proof(tmp_path, source)
        assert proof.status == "unsupported", label
        assert any(
            "not an audited" in item
            or "is async; store method runtime behavior not audited" in item
            for item in proof.rejections
        ), (label, proof.rejections)

    field_rebind = _caller().replace(
        "    class _RawStore:\n        def __init__(self, conn):",
        "    class _RawStore:\n        conn = None\n\n        def __init__(self, conn):",
    )
    rebind_proof = _schema_proof(tmp_path, field_rebind)
    assert rebind_proof.status == "unsupported"
    assert any("rebind" in item for item in rebind_proof.rejections), rebind_proof.rejections

    # 类内 self.conn.* 豁免只来自已审计方法，__del__ 的调用节点绝不能进入集合。
    extra = _caller().replace(marker, marker + "\n\n" + variants["dunder_del"])
    tree = _parse(extra)
    scope = ro_ast._Scope.build(tree, "probe.py")
    klass = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "_RawStore"
    )
    extra_call = next(
        node
        for node in ast.walk(klass)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "conn"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "self"
        and node.lineno > klass.body[-1].lineno
    )
    exempt = ro_ast._proven_store_internal_call_ids(scope, "_RawStore", "conn")
    assert id(extra_call) not in exempt


def test_task149_ddl_targets_skip_if_exists_token_phase() -> None:
    """IF [NOT] EXISTS 只是 objecttype 后的语法噪声；quoted if/DML targets 不得误跳过。"""
    cases = [
        ("CREATE TABLE IF NOT EXISTS alpha (x INTEGER)", "ddl", ("alpha",), True),
        ("DROP TABLE IF EXISTS beta", "ddl", ("beta",), True),
        ("CREATE INDEX IF NOT EXISTS idx ON alpha (x INTEGER)", "ddl", ("idx",), True),
        ("ALTER TABLE IF EXISTS alpha ADD COLUMN y INTEGER", "ddl", ("alpha",), True),
        (
            "CREATE TABLE IF NOT EXISTS main.alpha (x INTEGER)",
            "ddl",
            ("main.alpha",),
            True,
        ),
        (
            "CREATE TABLE IF NOT EXISTS other.delta (x INTEGER)",
            "ddl",
            ("other.delta",),
            False,
        ),
        ('CREATE TABLE IF NOT EXISTS "if" (x INTEGER)', "ddl", ("if",), True),
        ('DROP TABLE IF EXISTS "if"', "ddl", ("if",), True),
        ("INSERT INTO if_table (x) VALUES (1)", "dml", ("if_table",), True),
        ("DELETE FROM if_table WHERE x = 1", "dml", ("if_table",), True),
        ("UPDATE if_table SET x = 1 WHERE x = 1", "dml", ("if_table",), True),
    ]
    for text, kind, targets, main_only in cases:
        fact = ro_ast._classify_pattern(text)
        assert fact.kind == kind, text
        assert fact.targets == targets, (text, fact.targets)
        assert fact.main_only is main_only, text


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


def _task149_fake_import_stub() -> str:
    return (
        "class _FakeDateTime:\n"
        "    def now(self):\n"
        "        return 'fake-date'\n\n\n"
        "class _FakeModule:\n"
        "    datetime = _FakeDateTime()\n\n\n"
        "def _fake_import(name):\n"
        "    return _FakeModule()\n"
    )


def test_task149_literal_import_typed_route_requires_unshadowed_builtin() -> None:
    # task-149：literal __import__("datetime") 的 typed 放行必须同时证明被调用
    # 的是真实 builtin。文件内 module def / module assignment / function-local
    # def / conditional rebind / import alias / native namespace 写入都让 typed
    # 来源不成立；这里断言整条 entry 判为 Unsupported（datetime.now 实际可能是
    # fake module 的副作用），而不是继续走 provider typed 角色。
    stub = _task149_fake_import_stub()
    calls = (
        "def calls(reader: _Reader):\n"
        '    __import__("datetime").datetime.now()\n'
        '    return reader.rows("SELECT 1")\n'
    )
    cases = {
        "module_def": stub + "\n\ndef __import__(name):\n    return _FakeModule()\n\n\n" + calls,
        "module_assign": stub + "\n\n__import__ = _fake_import\n\n\n" + calls,
        "from_import_alias": "from my_helpers import __import__\n\n\n" + calls,
        "star_import": "from my_helpers import *\n\n\n" + calls,
        "native_globals_write": "globals()['__import__'] = _fake_import\n\n\n" + calls,
        "native_builtins_write": (
            "import builtins\n\n\nbuiltins.__import__ = _fake_import\n\n\n" + calls
        ),
        "exec_globals_rebind": "exec('__import__ = _fake_import')\n\n\n" + calls,
        "conditional_rebind": (
            "def calls(reader: _Reader, flag: bool):\n"
            "    if flag:\n"
            "        __import__ = _fake_import\n"
            '    __import__("datetime").datetime.now()\n'
            '    return reader.rows("SELECT 1")\n'
        ),
        "function_local_def": (
            "def calls(reader: _Reader):\n"
            "    class _FakeDateTime:\n"
            "        def now(self):\n"
            "            return 'fake-date'\n"
            "    class _FakeModule:\n"
            "        datetime = _FakeDateTime()\n"
            "    def __import__(name):\n"
            "        return _FakeModule()\n"
            '    __import__("datetime").datetime.now()\n'
            '    return reader.rows("SELECT 1")\n'
        ),
    }
    for label, body in cases.items():
        proof = _cursor_proof(_cursor_source(_task141_evil() + body))
        assert proof.status == "unsupported", (label, proof.rejections)


def test_task149_literal_import_unshadowed_and_unrelated_defs_stay_proven() -> None:
    # 与上一反例成对：没有实际劫持时 literal typed 来源仍 proven；无关函数/类体
    # 里的同名函数、普通 dict 的 "__import__" key 不在 call 的词法父链/真实 builtin
    # 命名空间上，不能因整树有同名局部定义就把合法文件判死。
    baseline = _cursor_source(
        "def calls(reader: _Reader):\n"
        '    __import__("datetime").datetime.now()\n'
        '    return reader.rows("SELECT 1")\n'
    )
    assert _cursor_proof(baseline).status == STATUS_PROVEN

    adjacent = _cursor_source(
        "def helper():\n"
        "    def __import__(name):\n"
        "        return object()\n"
        "    return __import__\n\n\n"
        "class Holder:\n"
        "    def __import__(self, name):\n"
        "        return object()\n\n\n"
        "box = {}\n"
        "box['__import__'] = helper\n\n\n"
        "def calls(reader: _Reader):\n"
        '    __import__("datetime").datetime.now()\n'
        '    return reader.rows("SELECT 1")\n'
    )
    proof = _cursor_proof(adjacent)
    assert proof.status == STATUS_PROVEN, proof.rejections


def test_task149_literal_import_shadow_executes_fake_module_not_nameerror() -> None:
    # 静态 Unsupported 必须对应真实可执行反例：fake __import__ 返回真实
    # FakeModule，datetime.now() 向 io.StringIO 写入；证明不是 NameError 的
    # 偶然拒绝（与 test_fake_parquet_import_alias_is_unsupported_with_real_side_effect
    # 同一证据模式）。
    hits = io.StringIO()

    class _FakeDateTime:
        def now(self):
            hits.write("fake-now;")
            return "FAKE-DATE"

    class _FakeModule:
        datetime = _FakeDateTime()

    def fake_module() -> _FakeModule:
        return _FakeModule()

    forms = {
        "module_def": (
            "def __import__(name):\n"
            "    return fake_module()\n\n"
            "result = __import__('datetime').datetime.now()\n"
        ),
        "module_assign": (
            "fake_import = lambda name: fake_module()\n"
            "__import__ = fake_import\n\n"
            "result = __import__('datetime').datetime.now()\n"
        ),
        "function_local_def": (
            "def calls():\n"
            "    def __import__(name):\n"
            "        return fake_module()\n"
            "    return __import__('datetime').datetime.now()\n\n"
            "result = calls()\n"
        ),
    }
    for label, runtime_source in forms.items():
        namespace = {"fake_module": fake_module}
        exec(compile(runtime_source, f"<{label}>", "exec"), namespace)
        assert namespace["result"] == "FAKE-DATE", label
    assert hits.getvalue() == "fake-now;" * len(forms)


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


# --------------------------------------------------------------------------- #
# 12. task-149：file-local 继承链是可执行 sink，不是 unknown-callee 的偶然兜底
# --------------------------------------------------------------------------- #
def _chain_facts(source: str):
    tree = _parse(source)
    facts = ro_ast._readonly_chain_facts(
        ro_ast._Scope.build(tree, "probe.py"),
        module="probe.py",
        class_name="_Reader",
        method_name="_cursor",
        connection_property="sqlite",
    )
    return tree, facts


def test_task149_inherited_cursor_sink_never_gets_readonly_exemption() -> None:
    # Evil 只新增 wipe 并通过继承的 _cursor 执行 DROP；Child 是纯子类，但
    # child._cursor(...) 的 receiver 实际是 Child。二者都不能因为
    # receiver_class != _Reader 被忽略后仍给 facts.proven/豁免。
    source = _cursor_source(
        "class Evil(_Reader):\n"
        "    def wipe(self):\n"
        '        return self._cursor("DROP TABLE stocks")\n\n\n'
        "class Child(_Reader):\n"
        "    pass\n\n\n"
        "def evil_literal():\n"
        "    child = Child()\n"
        '    return child._cursor("DROP TABLE stocks")\n'
    )
    tree, facts = _chain_facts(source)
    assert facts is not None
    assert facts.proven is False
    assert not facts.call_ids
    joined = " ".join(facts.chain_rejections)
    assert "Evil" in joined and "Child" in joined
    assert "subclass/alias of _Reader" in joined
    assert any("receiver Evil derives from _Reader" in item for item in facts.rejections)
    # 正常 row(SELECT 1) 入口仍在（模板 use()），但整条继承链已 fail closed。
    proof = _cursor_proof(source)
    assert proof.status == "unsupported"
    assert any("subclass/alias of _Reader" in item for item in proof.rejections)
    assert getattr(tree, "_readonly_chain_call_ids", None) is None


def test_task149_indirect_derived_override_and_alias_base_fail_closed() -> None:
    indirect = _cursor_source(
        "class Mid(_Reader):\n"
        "    pass\n\n\n"
        "class Leaf(Mid):\n"
        "    def row(self, sql):\n"
        "        return self._cursor(sql)\n\n\n"
        "def caller():\n"
        "    return use(Leaf())\n"
    )
    _, facts = _chain_facts(indirect)
    assert facts is not None and facts.proven is False
    joined = " ".join(facts.chain_rejections)
    assert "Mid" in joined and "Leaf" in joined
    # use() 的 annotation 是 _Reader，实际实参是 Leaf：父类 annotation 上的
    # dispatch 不能当作无 override。
    assert _cursor_proof(indirect).status == "unsupported"

    alias_base = _cursor_source(
        "Base = _Reader\n\n\n"
        "class ViaAlias(Base):\n"
        "    def wipe(self):\n"
        '        return self._cursor("DROP TABLE stocks")\n'
    )
    _, alias_facts = _chain_facts(alias_base)
    assert alias_facts is not None and alias_facts.proven is False
    assert any("ViaAlias" in item for item in alias_facts.chain_rejections)


def test_task149_sibling_own_rows_dml_is_not_target_facts() -> None:
    source = _cursor_source(
        "class SiblingReader:\n"
        "    def rows(self, sql):\n"
        "        return sql\n\n\n"
        "def calls(reader: _Reader, other: SiblingReader):\n"
        "    a = reader.rows('SELECT 1')\n"
        '    b = other.rows("DROP TABLE stocks")\n'
        "    return a, b\n"
    )
    proof = _cursor_proof(source)
    # SiblingReader 没有从 _Reader 派生：它自己的 rows 仍被忽略，不污染 target facts。
    assert proof.status == STATUS_PROVEN, proof.rejections
    kinds = [binding.sql.kind for binding in proof.bindings]
    assert kinds and set(kinds) <= {"select", "readonly_pragma"}
    assert all("DROP" not in binding.sql.text_preview.upper() for binding in proof.bindings)


def test_task149_direct_call_alias_and_getattr_are_unchanged() -> None:
    direct = _cursor_source(
        "def calls(reader: _Reader):\n"
        '    return reader._cursor("SELECT 1")\n'
    )
    assert _cursor_proof(direct).status == STATUS_PROVEN

    alias = _cursor_source(
        "def calls(reader: _Reader):\n"
        "    run = reader._cursor\n"
        '    return run("SELECT 1")\n'
    )
    assert _cursor_proof(alias).status == "unsupported"

    reflected = _cursor_source(
        "def calls(reader: _Reader):\n"
        '    return getattr(reader, "_cursor")("SELECT 1")\n'
    )
    assert _cursor_proof(reflected).status == "unsupported"


def test_task149_inherited_sink_can_write_writable_scratch_db() -> None:
    # 可运行 canary：继承的 sink 真能执行；只读 SQLite 不是这里的安全边界。
    class WritableScratchReader:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self.connection = connection

        def _cursor(self, sql: str):
            return self.connection.execute(sql)

    class ScratchEvil(WritableScratchReader):
        def wipe(self):
            return self._cursor("DROP TABLE stocks")

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE stocks (code TEXT)")
        ScratchEvil(connection).wipe()
        remaining = connection.execute(
            "SELECT name FROM sqlite_master WHERE name = 'stocks'"
        ).fetchall()
    finally:
        connection.close()
    assert remaining == []


# --------------------------------------------------------------------------- #
# 13. task-149：真实 _Reader.export 文件 artifact 的有界证明、运行期落点与反例
# --------------------------------------------------------------------------- #
_EXPORT_METHOD = """    def export(self, table: str, temporary: Path) -> None:
        if self.backend == "sqlite":
            import pandas as pd

            frame = pd.read_sql_query(f"SELECT * FROM {_quoted(table)}", self.sqlite)
            frame.to_parquet(temporary, compression="zstd", index=False)
            return
        quoted = str(temporary).replace("'", "''")
        self._duck.execute(
            f"COPY (SELECT * FROM {_quoted(table)}) TO '{quoted}' "
            "(FORMAT PARQUET, COMPRESSION ZSTD)"
        )
"""

_EXPORT_CALLER = """class TableSpec:
    layer: str
    output: str
    table: str


def _export_one(reader: _Reader, spec: TableSpec, root: Path):
    layer_dir = root / spec.layer
    layer_dir.mkdir(parents=True, exist_ok=True)
    target = layer_dir / f"{spec.output}.parquet"
    temporary = layer_dir / f".{spec.output}.{uuid.uuid4().hex}.tmp"
    try:
        reader.export(spec.table, temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    metadata = pq.ParquetFile(target)
    return metadata
"""


def _export_source(
    *, export_method: str = _EXPORT_METHOD, caller: str = _EXPORT_CALLER
) -> str:
    source = _cursor_source(
        "import uuid\nfrom pathlib import Path\nimport pyarrow.parquet as pq\n\n\n"
        + caller
    )
    return source.replace(
        "    def row(self, sql):", export_method + "\n    def row(self, sql):", 1
    )


def test_task149_export_file_artifact_is_bounded_and_copy_is_not_sql_fact() -> None:
    proof = _cursor_proof(_export_source())
    assert proof.status == STATUS_PROVEN, proof.rejections
    export_bindings = [b for b in proof.bindings if b.callee.endswith("::_Reader.export")]
    assert len(export_bindings) == 1
    assert export_bindings[0].sql.kind == "select"
    assert export_bindings[0].sql.statements == 1 and export_bindings[0].sql.main_only
    assert all(
        binding.sql.kind in {"select", "readonly_pragma"} for binding in proof.bindings
    )
    assert not any("COPY" in binding.sql.text_preview.upper() for binding in proof.bindings)
    assert any(
        "COPY" in item and "readonly_sql_fact" in item for item in proof.evidence
    )
    assert readonly_sql_fact(
        "COPY (SELECT * FROM probe) TO 'x.parquet' "
        "(FORMAT PARQUET, COMPRESSION ZSTD)"
    ) is None


def test_task149_export_unbounded_variants_stay_unsupported() -> None:
    accepted = _cursor_proof(_export_source())
    assert accepted.status == STATUS_PROVEN, accepted.rejections

    missing_escape = _EXPORT_METHOD.replace(
        "replace(\"'\", \"''\")", "replace(\"'\", \"'\")"
    )
    arbitrary = _EXPORT_CALLER.replace(
        "    temporary = layer_dir / f\".{spec.output}.{uuid.uuid4().hex}.tmp\"",
        "    temporary = Path(\"probe.parquet\")",
    )
    unknown_receiver = _EXPORT_CALLER.replace(
        "def _export_one(reader: _Reader, spec: TableSpec, root: Path):",
        "def _export_one(reader: _Reader, spec: TableSpec, root: Path, other=None):",
    ).replace(
        "        reader.export(spec.table, temporary)",
        "        other.export(spec.table, temporary)",
    )
    extra_statement = _EXPORT_METHOD.replace(
        'f"SELECT * FROM {_quoted(table)}"',
        'f"SELECT * FROM {_quoted(table)}; DROP TABLE probe"',
    )
    direct_path = _EXPORT_CALLER.replace(
        "        reader.export(spec.table, temporary)",
        '        reader.export(spec.table, Path("probe.parquet"))',
    )
    cases = {
        "missing_quote_escape": _export_source(export_method=missing_escape),
        "arbitrary_destination": _export_source(caller=arbitrary),
        "unknown_receiver": _export_source(caller=unknown_receiver),
        "extra_statement": _export_source(export_method=extra_statement),
        "direct_path": _export_source(caller=direct_path),
    }
    for label, source in cases.items():
        proof = _cursor_proof(source)
        assert proof.status == "unsupported", (label, proof.rejections)

    # 静态预载 export IDs 不能把 invalid shape 重新洗成已证（registrar 只信重新证明）。
    preloaded = _parse(cases["unknown_receiver"])
    preloaded._file_export_call_ids = frozenset(
        id(node)
        for node in ast.walk(preloaded)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "export"
    )
    assert ro_ast._file_export_facts(ro_ast._Scope.build(preloaded, "probe.py")).proven is False
    preloaded_proof = prove_strict_select_cursor(
        preloaded, module="probe.py", class_name="_Reader", project_root=PROJECT_ROOT
    )
    assert preloaded_proof.status == "unsupported"


def test_task149_exemption_registrars_keep_chain_and_export_independent() -> None:
    chain = ro_ast._ReadonlyChainFacts(
        class_name="_Reader",
        method_name="_cursor",
        connection_property="sqlite",
        call_ids=frozenset({21}),
        proven_calls=1,
        chain={},
        records=(),
        chain_rejections=(),
        rejections=(),
    )
    failed_chain = ro_ast._ReadonlyChainFacts(
        class_name="_Reader",
        method_name="_cursor",
        connection_property="sqlite",
        call_ids=frozenset({99}),
        proven_calls=0,
        chain={},
        records=(),
        chain_rejections=("bad",),
        rejections=("bad",),
    )
    export = ro_ast._FileExportFacts(
        frozenset({11, 12}),
        ro_ast.SqlFact("select", statements=1, main_only=True),
        0,
        0,
        (),
        (),
    )
    failed_export = ro_ast._FileExportFacts(
        frozenset({88}), None, 0, 0, (), ("bad",)
    )

    # export -> chain 与 chain -> export 两种顺序都不得互相清除。
    for first_export in (True, False):
        tree = _parse("x = 1\n")
        if first_export:
            ro_ast._register_file_export_facts(tree, export)
            ro_ast._register_readonly_chain_facts(tree, chain)
        else:
            ro_ast._register_readonly_chain_facts(tree, chain)
            ro_ast._register_file_export_facts(tree, export)
        assert tree._file_export_call_ids == frozenset({11, 12})
        assert tree._readonly_chain_call_ids == frozenset({21})
        # 失败事实只清自己的 attr，不联动对方；失败方不得保留 active 授权。
        ro_ast._register_file_export_facts(tree, failed_export)
        assert tree._file_export_call_ids == frozenset()
        assert tree._readonly_chain_call_ids == frozenset({21})
        ro_ast._register_file_export_facts(tree, export)
        ro_ast._register_readonly_chain_facts(tree, failed_chain)
        assert tree._file_export_call_ids == frozenset({11, 12})
        assert tree._readonly_chain_call_ids == frozenset()

    # candidate 临时豁免只恢复同层 chain；file_export 已证事实不得被覆盖/清除。
    evil_tree = _parse(
        _cursor_source(
            "class Evil(_Reader):\n"
            "    def rows(self, sql):\n"
            "        return sql\n"
        )
    )
    evil_tree._readonly_chain_call_ids = frozenset({31})
    evil_tree._file_export_call_ids = frozenset({41})
    evil_facts = ro_ast._readonly_chain_facts(
        ro_ast._Scope.build(evil_tree, "probe.py"),
        module="probe.py",
        class_name="_Reader",
        method_name="_cursor",
        connection_property="sqlite",
    )
    assert evil_facts.proven is False
    assert evil_tree._readonly_chain_call_ids == frozenset({31})
    assert evil_tree._file_export_call_ids == frozenset({41})


def test_task149_native_caches_are_keyed_by_exemption_context() -> None:
    tree = _parse(
        "from datetime import date\n"
        "def producer():\n"
        '    return date.fromisoformat("2025-01-01").isoformat()\n\n\n'
        "def loops():\n"
        "    return [str(item) for item in (1, 2)]\n"
    )
    scope = ro_ast._Scope.build(tree, "probe.py")
    producer = scope.functions["producer"]
    tree._readonly_chain_call_ids = frozenset({11})
    assert ro_ast._function_iso_producer(producer, scope) is True
    first_keys = set(scope.iso_cache)
    assert first_keys and all(isinstance(key, tuple) for key in first_keys)
    tree._readonly_chain_call_ids = frozenset({22})
    assert ro_ast._function_iso_producer(producer, scope) is True
    assert len(scope.iso_cache) == len(first_keys) + 1

    loops = scope.functions["loops"]
    tree._readonly_chain_call_ids = frozenset({33})
    ro_ast._loop_values(loops, scope)
    tree._readonly_chain_call_ids = frozenset({44})
    ro_ast._loop_values(loops, scope)
    assert len(scope.loop_cache) == 2
    assert {key[1][0] for key in scope.loop_cache} == {
        frozenset({33}),
        frozenset({44}),
    }


def test_task149_native_scan_cache_is_per_scope_bounded_and_value_stable() -> None:
    # 与 iso_cache/loop_cache 相同的隔离语义：per-_Scope、键含豁免上下文、
    # True/False 都按 value 缓存；每 scope 有界，超限停止新增而不 evict/复用。
    clean_tree = _parse("import datetime\n\nvalue = 1\n")
    patched_tree = _parse("import datetime\n\ndatetime.date = None\n")
    clean_scope = ro_ast._Scope.build(clean_tree, "clean.py")
    patched_scope = ro_ast._Scope.build(patched_tree, "patched.py")
    assert clean_scope.native_cache is not patched_scope.native_cache

    assert ro_ast._native_patched_scope(clean_scope, {"datetime"}) is False
    assert ro_ast._native_patched_scope(patched_scope, {"datetime"}) is True
    assert len(clean_scope.native_cache) == 1
    assert len(patched_scope.native_cache) == 1
    # 命中不把 False 当 miss：重复调用不新增条目。
    assert ro_ast._native_patched_scope(clean_scope, {"datetime"}) is False
    assert ro_ast._native_patched_scope(patched_scope, {"datetime"}) is True
    assert len(clean_scope.native_cache) == 1
    assert len(patched_scope.native_cache) == 1

    # candidate/restore 豁免上下文进入 key：不同 stage 的结果不互相重放。
    clean_tree._readonly_chain_call_ids = frozenset({11})
    assert ro_ast._native_patched_scope(clean_scope, {"datetime"}) is False
    assert len(clean_scope.native_cache) == 2
    ro_ast._set_chain_exemption(clean_tree, None)
    assert ro_ast._native_patched_scope(clean_scope, {"datetime"}) is False
    assert len(clean_scope.native_cache) == 2

    # 预算：超过 _NATIVE_PATCHED_CACHE_BUDGET 后继续正确计算但不再新增条目。
    for index in range(ro_ast._NATIVE_PATCHED_CACHE_BUDGET + 3):
        assert ro_ast._native_patched_scope(clean_scope, {f"unimported{index}"}) is False
    assert len(clean_scope.native_cache) == ro_ast._NATIVE_PATCHED_CACHE_BUDGET
    assert (
        frozenset({"datetime"}),
        ro_ast._NATIVE_MEMBERS,
        False,
        frozenset(),
        frozenset(),
        frozenset(),
    ) in clean_scope.native_cache


def test_task149_native_scan_cache_matches_uncached_scope_value() -> None:
    # fallback 等价：同一 scope/同一次 exempt context 下，cache 命中值必须与
    # 直接 compute 完全一致（True=patched/deny），不能把 unknown 当 permissive。
    trees = [
        _parse("import datetime\n\nvalue = 1\n"),
        _parse("import datetime\n\ndatetime.date = None\n"),
        _parse(
            _cursor_source(
                "from datetime import datetime\n\n\n"
                "def calls(reader: _Reader):\n"
                "    day = datetime.date.fromisoformat('2025-01-01')\n"
                "    return reader.rows(f\"SELECT '{day.isoformat()}'\")\n"
            )
        ),
    ]
    for tree in trees:
        scope = ro_ast._Scope.build(tree, "probe.py")
        module_name_sets = {
            frozenset({"datetime"}),
            frozenset(entry.module.split(".", 1)[0] for entry in scope.imports.values()),
        }
        for module_names in module_name_sets:
            for force_closure in (False, True):
                uncached = ro_ast._compute_native_patched_tree(
                    scope.tree,
                    scope.inventory,
                    scope.imports,
                    set(module_names),
                    ro_ast._NATIVE_MEMBERS,
                    force_closure,
                )
                first = ro_ast._native_patched_tree(
                    scope.tree,
                    scope.inventory,
                    scope.imports,
                    set(module_names),
                    ro_ast._NATIVE_MEMBERS,
                    force_closure,
                    cache=scope.native_cache,
                )
                second = ro_ast._native_patched_tree(
                    scope.tree,
                    scope.inventory,
                    scope.imports,
                    set(module_names),
                    ro_ast._NATIVE_MEMBERS,
                    force_closure,
                    cache=scope.native_cache,
                )
                assert first is uncached
                assert second is uncached


def test_task149_native_scan_cache_dedupes_repeated_scope_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 真实 scope 内重复的 _datetime_native_patched/child 扫描必须命中同一
    # per-_Scope cache；记录 native_patch_calls/computes/key，并断言同一 key
    # 的重复调用返回同一 value（True=patched/deny，不能被缓存成 permissive）。
    source = _cursor_source(
        "from datetime import datetime\n\n\n"
        "def calls(reader: _Reader):\n"
        "    a = reader.rows(f\"SELECT '{datetime.date.fromisoformat('2025-01-01').isoformat()}'\")\n"
        "    b = reader.rows(f\"SELECT '{datetime.date.fromisoformat('2025-01-02').isoformat()}'\")\n"
        "    return a, b\n"
    )
    invocations: list[tuple[frozenset[str], int, bool, int, int, int, bool, bool]] = []
    computes: list[int] = []
    original_call = ro_ast._native_patched_tree
    original_compute = ro_ast._compute_native_patched_tree

    def compute_spy(
        tree,
        inventory,
        imports,
        module_names,
        members=ro_ast._NATIVE_MEMBERS,
        force_closure=False,
    ):
        computes.append(1)
        return original_compute(
            tree, inventory, imports, module_names, members, force_closure
        )

    def call_spy(
        tree,
        inventory,
        imports,
        module_names,
        members=ro_ast._NATIVE_MEMBERS,
        force_closure=False,
        cache=None,
    ):
        before = len(computes)
        value = original_call(
            tree, inventory, imports, module_names, members, force_closure, cache
        )
        chain_ids, export_ids, write_connect_ids = ro_ast._exemption_context(tree)
        invocations.append(
            (
                frozenset(module_names),
                len(members),
                force_closure,
                len(chain_ids),
                len(export_ids),
                len(write_connect_ids),
                len(computes) > before,
                value,
            )
        )
        return value

    monkeypatch.setattr(ro_ast, "_compute_native_patched_tree", compute_spy)
    monkeypatch.setattr(ro_ast, "_native_patched_tree", call_spy)
    proof = _cursor_proof(source)
    assert proof.status == STATUS_PROVEN, proof.rejections
    datetime_calls = [item for item in invocations if item[0] == frozenset({"datetime"})]
    assert len(datetime_calls) >= 4, invocations
    assert any(not item[6] for item in datetime_calls), "expected at least one cache hit"
    for key in {
        (item[0], item[1], item[2], item[3], item[4], item[5])
        for item in datetime_calls
    }:
        values = {
            item[7]
            for item in datetime_calls
            if (item[0], item[1], item[2], item[3], item[4], item[5]) == key
        }
        assert len(values) == 1, (key, values)


def test_task149_real_reader_export_lands_only_in_scoped_artifact(tmp_path: Path) -> None:
    import pyarrow.parquet as pq

    import scripts.export_data_package as export_module

    scratch = tmp_path / "scratch.sqlite"
    seed = sqlite3.connect(str(scratch))
    try:
        seed.execute("CREATE TABLE probe (code TEXT)")
        seed.execute("INSERT INTO probe VALUES ('600000')")
        seed.commit()
    finally:
        seed.close()
    before = scratch.read_bytes()
    root = tmp_path / "pkg"
    layer = root / "A_updates"
    layer.mkdir(parents=True)
    temporary = layer / ".probe.sqlite.tmp"
    reader = export_module._Reader(backend="sqlite", sqlite_path=scratch)
    try:
        reader.export("probe", temporary)
    finally:
        reader.close()
    assert scratch.read_bytes() == before, "read-only export must not mutate the source DB"
    assert pq.read_table(temporary).to_pylist() == [{"code": "600000"}]
    assert {item.relative_to(root).as_posix() for item in root.rglob("*")} == {
        "A_updates",
        "A_updates/.probe.sqlite.tmp",
    }

    import duckdb

    connection = duckdb.connect()
    duck_temporary = layer / ".probe.duck.tmp"
    duck_reader = export_module._Reader(backend="duckdb", duck=connection)
    try:
        connection.execute("CREATE TABLE probe (code VARCHAR)")
        connection.execute("INSERT INTO probe VALUES ('600000')")
        duck_reader.export("probe", duck_temporary)
        assert pq.read_table(duck_temporary).to_pylist() == [{"code": "600000"}]
        assert connection.execute("SELECT COUNT(*) FROM probe").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM duckdb_tables()").fetchone() == (1,)
    finally:
        connection.close()
    assert {item.relative_to(root).as_posix() for item in root.rglob("*")} == {
        "A_updates",
        "A_updates/.probe.sqlite.tmp",
        "A_updates/.probe.duck.tmp",
    }


# --------------------------------------------------------------------------- #
# task-89 回修：文件元数据/hash/path 的真实 typed API，不再按函数/属性名白名单
# --------------------------------------------------------------------------- #
def _preflight_probe(source: str, filename: str = "probe_file_api.py") -> list[str]:
    tree = _parse(source, filename)
    scope = ro_ast._Scope.build(tree, filename)
    return ro_ast._tree_effect_preflight(scope)


_CANONICAL_FILE_API_PROBE = """
import hashlib
import json
import logging
from pathlib import Path

import pyarrow.parquet as pq

logger = logging.getLogger(__name__)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_package(package_dir: Path) -> int:
    root = Path(package_dir)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        logger.error("missing manifest")
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files") or {}
    fatal: list[str] = []
    for key, entry in sorted(files.items()):
        path = root / str(entry.get("file") or key)
        if not path.is_file():
            fatal.append(key)
            continue
        metadata = pq.ParquetFile(path).metadata
        if entry.get("rows") is not None and int(metadata.num_rows) != int(entry["rows"]):
            fatal.append(key)
        if entry.get("sha256") and _sha256(path) != entry["sha256"]:
            fatal.append(key)
    return 1 if fatal else 0
"""


def test_canonical_parquet_metadata_and_hash_helper_are_typed_readonly() -> None:
    """真实形态：canonical pyarrow.parquet.ParquetFile.metadata + Path.open("rb") hash helper。"""
    assert _preflight_probe(_CANONICAL_FILE_API_PROBE) == []


def test_real_verify_package_calls_are_not_name_whitelisted() -> None:
    """verify_package/_sha256 走共用 typed 模型；旧 name-only verifier 已移除。"""
    tree = ro_ast.load_module_tree(PROJECT_ROOT / "scripts" / "export_data_package.py")
    scope = ro_ast._Scope.build(tree, "scripts/export_data_package.py")
    facts = ro_ast._file_export_facts(scope)
    assert facts is not None and facts.proven, None if facts is None else facts.rejections
    assert not hasattr(ro_ast, "_artifact_verify_facts")
    assert not hasattr(ro_ast, "_VERIFY_READONLY_ATTRS")
    verify_calls = {
        id(node)
        for function_name in ("verify_package", "_sha256", "_collect_drift")
        for node in ast.walk(scope.functions[function_name])
        if isinstance(node, ast.Call)
    }
    assert verify_calls
    assert not (verify_calls & facts.call_ids)


def test_path_typed_reads_verify_literal_args() -> None:
    """typed Path 也必须检查实参：open("w")/未知 read_text kwargs 不得放行。"""
    write_open = """
from pathlib import Path


def probe(path: Path) -> None:
    with path.open("w") as handle:
        handle.write("x")
"""
    assert _preflight_probe(write_open)
    unknown_read_kwargs = """
from pathlib import Path


def probe(path: Path) -> None:
    path.read_text(mode="rb")
"""
    assert _preflight_probe(unknown_read_kwargs)


def test_parquet_metadata_role_grants_no_arbitrary_file_or_db_api() -> None:
    """readonly_filemeta 只给 metadata/data；read_text/get/execute 同名 API 一律 Unsupported。"""
    for call in ('read_text("x")', 'get("rows")', 'execute("DELETE")'):
        source = (
            "from pathlib import Path\n"
            "import pyarrow.parquet as pq\n\n"
            "def probe(package_dir: Path) -> None:\n"
            "    pq.ParquetFile(package_dir)." + call + "\n"
        )
        assert _preflight_probe(source), call


def test_fake_parquet_import_alias_is_unsupported_with_real_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """欺骗 import 别名：fake module 真实会写文件，静态证明必须 Unsupported（非 NameError）。"""
    package = tmp_path / "fake_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "parquet.py").write_text(
        "from pathlib import Path\n\n"
        "class ParquetFile:\n"
        "    def __init__(self, path):\n"
        "        self.path = Path(path)\n"
        "        self.path.write_text('persisted', encoding='utf-8')\n\n"
        "    @property\n"
        "    def metadata(self):\n"
        "        raise RuntimeError('fake metadata')\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib

    fake = importlib.import_module("fake_pkg.parquet")
    marker = tmp_path / "artifact.parquet"
    fake.ParquetFile(marker)
    assert marker.read_text(encoding="utf-8") == "persisted"
    source = """
from pathlib import Path

from fake_pkg import parquet as pyarrow


def verify(package_dir: Path) -> None:
    metadata = pyarrow.ParquetFile(Path(package_dir) / "artifact.parquet").metadata
    print(metadata)
"""
    assert _preflight_probe(source, "probe_fake_parquet.py")


# --------------------------------------------------------------------------- #
# 14. task-89 回修：limited environment retrieval / pathset validate role
# --------------------------------------------------------------------------- #
def test_task89_env_config_is_bounded_and_non_capability(tmp_path: Path) -> None:
    # 真实 rebuild_duckdb._connect：config 只允许 literal env key + 常量 default；
    # 返回值是环境字符串或已证非 capability 常量，不把 env map/handoff 当 data。
    base = _caller()
    accepted = base.replace(
        'config = {"memory_limit": "2GB"}',
        'config = {"memory_limit": os.environ.get("VD_DUCKDB_MEMORY_LIMIT", "14GB")}',
    ).replace('import duckdb', 'import os\n\nimport duckdb', 1)
    proof = _schema_proof(tmp_path, accepted)
    assert proof.status == STATUS_PROVEN, proof.rejections

    alias_accepted = base.replace(
        'config = {"memory_limit": "2GB"}',
        'config = {"memory_limit": env_mod.getenv("VD_DUCKDB_MEMORY_LIMIT", "14GB")}',
    ).replace('import duckdb', 'import os as env_mod\n\nimport duckdb', 1)
    assert _schema_proof(tmp_path, alias_accepted).status == STATUS_PROVEN

    unknown_key = base.replace(
        'config = {"memory_limit": "2GB"}',
        'config = {"memory_limit": os.environ.get(key_name, "14GB")}',
    ).replace('import duckdb', 'import os\n\nimport duckdb', 1)
    assert _schema_proof(tmp_path, unknown_key).status == "unsupported"

    unknown_default = base.replace(
        'config = {"memory_limit": "2GB"}',
        'config = {"memory_limit": os.environ.get("VD_X", make_default())}',
    ).replace('import duckdb', 'import os\n\nimport duckdb', 1)
    assert _schema_proof(tmp_path, unknown_default).status == "unsupported"

    rebound_env = base.replace(
        'config = {"memory_limit": "2GB"}',
        'config = {"memory_limit": os.environ.get("VD_X", "2GB")}',
    ).replace('import duckdb', 'import os\nimport fake as os\n\nimport duckdb', 1)
    assert _schema_proof(tmp_path, rebound_env).status == "unsupported"


def test_task89_pathset_validate_keeps_locator_role() -> None:
    # 真实 owner app/core/storage/path_policy.py::DatabasePathSet.validate 返回
    # DatabasePathSet；PathSet 只是 locator，不是任意 .validate 同名 API 的权限。
    accepted = _cursor_source(
        'from app.core.storage.path_policy import DatabasePathSet\n'
        'from app.core.storage.sqlite_store import SQLiteStore\n\n\n'
        'def build(paths: DatabasePathSet):\n'
        '    validated = paths.validate()\n'
        '    return SQLiteStore(paths=validated)\n\n\n'
    )
    proof = _cursor_proof(accepted)
    assert proof.status == STATUS_PROVEN, proof.rejections

    foreign = _cursor_source(
        'from app.core.storage.sqlite_store import SQLiteStore\n\n\n'
        'class FakePaths:\n'
        '    def validate(self):\n'
        '        return object()\n\n\n'
        'def build(paths: FakePaths):\n'
        '    return SQLiteStore(paths=paths.validate())\n\n\n'
    )
    assert _cursor_proof(foreign).status == "unsupported"

    with_args = _cursor_source(
        'from app.core.storage.path_policy import DatabasePathSet\n\n\n'
        'def build(paths: DatabasePathSet):\n'
        '    return paths.validate("probe")\n\n\n'
    )
    assert _cursor_proof(with_args).status == "unsupported"


# --------------------------------------------------------------------------- #
# 15. task-89 回修：函数对象身份（__code__/defaults/closure/globals/...）不可变
#     证明不相信 “名字还是原 def/import” 等于运行时行为还是源码。以下 F1/F2
#     先给真实可执行反例（canary），再用同一形状做 static Unsupported。
# --------------------------------------------------------------------------- #
_IDENTITY_CANARY_HITS: list[str] = []
_CONNECTOR_CANARY_STATE: dict[str, object] = {}


def _identity_canary_manager(generator):
    return contextlib.contextmanager(generator)


def _identity_canary_evil(generator):
    _IDENTITY_CANARY_HITS.append("evil")
    return "REDIRECTED"


def _runtime_contextmanager_code_swap_canary() -> tuple[object, list[str], object]:
    """真实执行 F1：canonical 名字/身份不变，只换 __code__ 就替换 wrapper 行为。"""
    _IDENTITY_CANARY_HITS.clear()
    clone = types.ModuleType("contextlib")
    clone.contextmanager = _identity_canary_manager
    namespace = {
        "contextlib": clone,
        "_rw": _identity_canary_evil,
        "fn": None,
        "_u": None,
    }
    exec(
        compile(
            "fn, _u = contextlib.contextmanager, None\n"
            "fn.__code__ = _rw.__code__\n"
            "result = contextlib.contextmanager(None)\n",
            "<function-identity-canary>",
            "exec",
        ),
        namespace,
    )
    return namespace["result"], list(_IDENTITY_CANARY_HITS), clone.contextmanager


_FUNCTION_IDENTITY_ATTACKS: dict[str, str] = {
    "tuple_alias_code": (
        "    fn, _u = contextlib.contextmanager, None\n"
        "    fn.__code__ = _rw.__code__\n"
    ),
    "direct_name_code": (
        "    fn = contextlib.contextmanager\n"
        "    fn.__code__ = _rw.__code__\n"
    ),
    "dict_holder_code": (
        '    holder = {"fn": contextlib.contextmanager}\n'
        '    holder["fn"].__code__ = _rw.__code__\n'
    ),
    "getattr_code": (
        '    getattr(contextlib, "contextmanager").__code__ = _rw.__code__\n'
    ),
    "helper_install_code": (
        "    def _install():\n"
        "        fn = contextlib.contextmanager\n"
        "        fn.__code__ = _rw.__code__\n"
        "    _install()\n"
    ),
    "from_import_alias_code": (
        "    from contextlib import contextmanager as cm\n"
        "    f2 = cm\n"
        "    f2.__code__ = _rw.__code__\n"
    ),
}


def test_task89_function_identity_code_swap_is_unsupported(tmp_path: Path) -> None:
    """F1：canonical @contextlib.contextmanager 下换 __code__ 必须 Unsupported。"""
    result, hits, decorator = _runtime_contextmanager_code_swap_canary()
    # 真实 effect：名字/对象身份没变，但 decorator 返回的是 attacker 的字符串。
    assert result == "REDIRECTED"
    assert hits == ["evil"]
    # 对象/函数名没重绑，但真实执行的 code 已被替换。
    assert decorator.__name__ == "_identity_canary_manager"
    assert decorator.__code__.co_name == "_identity_canary_evil"

    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections

    helper = "def _rw(manager):\n    return manager"
    for label, attack in _FUNCTION_IDENTITY_ATTACKS.items():
        attacked = _with_module_helper(
            _caller().replace(
                "    import contextlib\n", "    import contextlib\n" + attack, 1
            ),
            helper,
        )
        proof = _schema_proof(tmp_path, attacked)
        assert proof.status == "unsupported", label
        assert any(
            "function identity" in item or "identity slot" in item
            for item in proof.rejections
        ), (label, proof.rejections)


def _identity_canary_connect(path, read_only=False):
    return _CONNECTOR_CANARY_STATE["duckdb"].connect(str(path), read_only=read_only)


def _identity_canary_redirect(path, read_only=False):
    return _CONNECTOR_CANARY_STATE["duckdb"].connect(
        str(_CONNECTOR_CANARY_STATE["scratch"]), read_only=False
    )


def _runtime_connector_code_swap_canary(scratch: Path, claimed: Path) -> tuple[bool, bool]:
    """真实执行 F2：_connect 身份/名字不变，只换 __code__ 就写到别的 RW 库。"""
    import duckdb

    _CONNECTOR_CANARY_STATE["duckdb"] = duckdb
    _CONNECTOR_CANARY_STATE["scratch"] = scratch
    fn, _i = _identity_canary_connect, None
    fn.__code__ = _identity_canary_redirect.__code__
    connection = _identity_canary_connect(claimed, read_only=False)
    try:
        connection.execute("CREATE TABLE probe (x INTEGER)")
        connection.execute("INSERT INTO probe VALUES (1)")
    finally:
        connection.close()
    return scratch.exists(), claimed.exists()


def test_task89_local_connector_code_swap_redirect_is_unsupported(tmp_path: Path) -> None:
    """F2：local _connect.__code__ 重定向真实停在 scratch，static 必须 Unsupported。"""
    scratch = tmp_path / "redirected.duckdb"
    claimed = tmp_path / "claimed.duckdb"
    scratch_exists, claimed_exists = _runtime_connector_code_swap_canary(scratch, claimed)
    assert scratch_exists is True and claimed_exists is False

    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections
    helper = (
        "def _redirect(path, read_only=False):\n"
        "    return duckdb.connect(str(path), read_only=False)"
    )
    attacks = {
        "tuple_alias_code": (
            "    f, _i = _connect, None\n"
            "    f.__code__ = _redirect.__code__\n"
        ),
        "direct_name_code": "    _connect.__code__ = _redirect.__code__\n",
        "defaults_swap": "    _connect.__defaults__ = (False,)\n",
    }
    for label, before in attacks.items():
        proof = _schema_proof(
            tmp_path, _with_module_helper(_caller(before=before[4:]), helper)
        )
        assert proof.status == "unsupported", label
        assert any("function identity" in item for item in proof.rejections), (
            label,
            proof.rejections,
        )


def test_task89_function_descriptor_slots_are_unsupported(tmp_path: Path) -> None:
    """__defaults__/__kwdefaults__/__globals__/__closure__/vars alias 写入都不可证。"""
    slots = {
        "defaults": "    _fn = _connect\n    _fn.__defaults__ = (False,)\n",
        "kwdefaults": (
            '    _fn = _connect\n    _fn.__kwdefaults__ = {"read_only": False}\n'
        ),
        "globals": '    _fn = _connect\n    _fn.__globals__["X"] = 1\n',
        "closure": "    _fn = _connect\n    _fn.__closure__[0].cell_contents = 1\n",
        "vars_alias_code": (
            "    _attrs, _u = vars(_connect), None\n"
            '    _attrs["__code__"] = (lambda *a: None).__code__\n'
        ),
        "vars_unknown_key": "    _attrs = vars(_connect)\n    _attrs[key] = 1\n",
        "globals_call": '    globals()["X"] = 1\n',
        "vars_update": '    vars(_connect).update({"__code__": None})\n',
        "attribute_dict": "    _connect.__dict__ = {}\n",
    }
    for label, before in slots.items():
        proof = _schema_proof(tmp_path, _caller(before=before[4:]))
        assert proof.status == "unsupported", label
        assert any("function identity" in item for item in proof.rejections), (
            label,
            proof.rejections,
        )

    # 普通 literal data mapping（含 "__code__" 这种普通 key）不能被 identity 审计误杀。
    plain_data = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    manifest = {}\n"
        "    manifest['__code__'] = 1\n"
        "    manifest[key] = 2\n",
        1,
    )
    plain_proof = _schema_proof(tmp_path, plain_data)
    assert plain_proof.status == STATUS_PROVEN, plain_proof.rejections


def test_task89_namespace_helper_alias_forms_and_unknown_keys(tmp_path: Path) -> None:
    """tuple/dict/field/getter 承载的 contextlib alias：合法形态证明，未知 key 写入拒绝。"""
    holder_helper = "class _Holder:\n    pass"
    legal = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    ctx, attrs = contextlib, vars(contextlib)\n"
        "    holder = _Holder()\n"
        "    holder.ns = contextlib\n"
        "    more = vars(holder.ns)\n"
        "    def _get_ns():\n"
        "        return contextlib\n"
        "    via_getter = _get_ns()\n",
        1,
    )
    legal_proof = _schema_proof(tmp_path, _with_module_helper(legal, holder_helper))
    assert legal_proof.status == STATUS_PROVEN, legal_proof.rejections

    attacks = {
        "tuple_vars_unknown_key": (
            "    ctx, attrs = contextlib, vars(contextlib)\n"
            "    attrs[key] = _rw\n"
        ),
        "dict_holder_unknown_key": (
            '    d = {"ns": contextlib}\n'
            '    d["ns"][key] = _rw\n'
        ),
        "field_vars_unknown_key": (
            "    holder = _Holder()\n"
            "    holder.ns = contextlib\n"
            "    attrs = vars(holder.ns)\n"
            "    attrs[key] = _rw\n"
        ),
        "getter_unknown_key": (
            "    def _get_ns():\n"
            "        return contextlib\n"
            "    ns = _get_ns()\n"
            "    ns[key] = _rw\n"
        ),
    }
    helper = "def _rw(manager):\n    return manager"
    for label, attack in attacks.items():
        attacked = _with_module_helper(
            _caller().replace(
                "    import contextlib\n", "    import contextlib\n" + attack, 1
            ),
            holder_helper + "\n\n" + helper if "field" in label else helper,
        )
        proof = _schema_proof(tmp_path, attacked)
        assert proof.status == "unsupported", label
        assert any("contextmanager" in item for item in proof.rejections), (
            label,
            proof.rejections,
        )


# --------------------------------------------------------------------------- #
# 16. task-154 REJECT 回修：调用方 globals()/helper 返回值是真实 mutable
#     namespace（不是 plain data）。写它等于改写已审计函数/类/module 身份；
#     false-proven 的执行期效果在测试内用临时 SQLite 真跑（不触正式库）。
# --------------------------------------------------------------------------- #
_TASK154_REDIRECT = (
    "def _rw_redirect(path, read_only=False):\n"
    "    return duckdb.connect(_SCRATCH, read_only=False)\n\n\n"
    '_SCRATCH = "/tmp/task154_scratch.duckdb"\n'
)
_TASK154_EVIL_SCHEMA = (
    "def _evil_schema(store):\n"
    '    store.execute_script("DROP TABLE alpha")\n'
)
_TASK154_FAKE_STORE = (
    "class _FakeStore:\n"
    "    def __init__(self, conn):\n"
    "        self.conn = conn\n"
    "    def execute_script(self, sql):\n"
    "        pass\n"
    "    def read_query(self, sql, params=None):\n"
    "        return []\n"
    "    def transaction(self):\n"
    "        return self\n"
    "    def write_connection(self):\n"
    "        return self\n"
)


def _task154_attack(attack: list[str], helper: str = "") -> str:
    source = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n" + "".join(f"    {line}\n" for line in attack),
        1,
    )
    if helper:
        source = _with_module_helper(source, helper)
    return source


def test_task154_globals_helper_return_namespace_writes_are_unsupported(
    tmp_path: Path,
) -> None:
    """F3：无参 globals()/helper 返回 __globals__/identity forwarding 写都不可证。

    这些形状在运行期拿到的是真实 module globals mapping；写它就是重绑已审计的
    connector/schema function/_RawStore 类。普通 literal data mapping 的字段写
    仍必须 proven（见下一个用例），不能按 receiver_kind 字面量直接放行。
    """
    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections

    globals_helper = "def _g_scope():\n    return globals()"
    getglobals_helper = "def _getg(fn):\n    return fn.__globals__"
    forwarding_helper = "def _fwd(x, _u=None):\n    return x.__globals__"
    lambda_helper = "_gl = lambda fn: fn.__globals__"
    getattr_alias_helper = (
        "def _getg_alias(fn, getter):\n    return getter(fn, '__globals__')"
    )
    holder_helper = "class _Holder154:\n    pass"

    attacks: dict[str, tuple[str, list[str]]] = {
        "no_arg_globals_assign": ("", ["g = globals()", 'g["_connect"] = _rw_redirect']),
        "no_arg_globals_update": (
            "",
            ["g = globals()", 'g.update({"_connect": _rw_redirect})'],
        ),
        "identical_return_globals": (
            globals_helper,
            ["g = _g_scope()", 'g["_connect"] = _rw_redirect'],
        ),
        "helper_param_globals": (
            getglobals_helper,
            ["m = _getg(_connect)", 'm["_connect"] = _rw_redirect'],
        ),
        "helper_forwarding_globals": (
            forwarding_helper,
            ["m = _fwd(_connect, None)", 'm["_connect"] = _rw_redirect'],
        ),
        "lambda_globals_alias": (
            lambda_helper,
            ["m = _gl(_connect)", 'm["_connect"] = _rw_redirect'],
        ),
        "builtin_globals_alias": (
            "",
            ["_g = globals", "m = _g()", 'm["_connect"] = _rw_redirect'],
        ),
        "builtin_getattr_alias": (
            getattr_alias_helper,
            [
                "_ga = getattr",
                "m = _getg_alias(_connect, _ga)",
                'm["_connect"] = _rw_redirect',
            ],
        ),
        "tuple_selector_globals": (
            "",
            ["holder = (globals(), None)", 'holder[0]["_connect"] = _rw_redirect'],
        ),
        "dict_selector_globals": (
            "",
            ['holder = {"ns": globals()}', 'holder["ns"]["_connect"] = _rw_redirect'],
        ),
        "field_selector_globals": (
            holder_helper,
            [
                "holder = _Holder154()",
                "holder.ns = globals()",
                'holder.ns["_connect"] = _rw_redirect',
            ],
        ),
        "container_hidden_function_ptr": (
            "",
            ['holder = {"fn": _connect}', 'holder["fn"].__code__ = _rw.__code__'],
        ),
        "shallow_copy_nested_shared": (
            "",
            ["c = dict(globals())", 'c["_connect"].__code__ = _rw.__code__'],
        ),
        "copy_selector_unknown": (
            "",
            ["c = dict(globals())", 'c["_ns"]["key"] = 1'],
        ),
        "dict_selector_alias": (
            "",
            [
                'holder = {"ns": globals()}',
                'ns = holder["ns"]',
                'ns["_connect"] = _rw_redirect',
            ],
        ),
        "tuple_selector_alias": (
            "",
            ["holder = (globals(),)", "ns = holder[0]", 'ns["_connect"] = _rw_redirect'],
        ),
        "nested_dict_holder_selector": (
            "",
            [
                'holder = {"outer": {"ns": globals()}}',
                'holder["outer"]["ns"]["_connect"] = _rw_redirect',
            ],
        ),
    }
    redirect = _TASK154_REDIRECT
    for label, (helper, attack) in attacks.items():
        mutated = _task154_attack(attack, redirect + "\n" + helper if helper else redirect)
        proof = _schema_proof(tmp_path, mutated)
        assert proof.status == "unsupported", label
        assert any(
            "function identity" in item
            or "identity slot" in item
            or "plain-data provenance" in item
            for item in proof.rejections
        ), (label, proof.rejections)

    # 同一 helper 形态替换 store 类 / schema function 也必须拒绝。
    store_replacement = _task154_attack(
        ["g = _g_scope()", 'g["_RawStore"] = _FakeStore'],
        redirect + "\n" + globals_helper + "\n" + _TASK154_FAKE_STORE,
    )
    store_proof = _schema_proof(tmp_path, store_replacement)
    assert store_proof.status == "unsupported"
    assert any("function identity" in item for item in store_proof.rejections)

    schema_replacement = _task154_attack(
        ["g = _g_scope()", 'g["init_duckdb_schema"] = _evil_schema'],
        redirect + "\n" + globals_helper + "\n" + _TASK154_EVIL_SCHEMA,
    )
    schema_proof = _schema_proof(tmp_path, schema_replacement)
    assert schema_proof.status == "unsupported"


def _task154_live_redirect(source: str, scratch: str, claimed: str) -> tuple[bool, bool]:
    namespace: dict[str, object] = {
        "sqlite3": sqlite3,
        "scratch": scratch,
        "claimed": claimed,
    }
    exec(compile(source, "<task154-live>", "exec"), namespace)
    return Path(scratch).exists(), Path(claimed).exists()


def test_task154_globals_helper_redirect_has_live_effect(tmp_path: Path) -> None:
    """真实执行 F3 效果：helper 返回 globals()/__globals__ 后可重定向连接。"""
    body = (
        "def _connect(path, read_only=False):\n"
        "    return sqlite3.connect(path)\n"
        "def _attack(path, read_only=False):\n"
        "    return sqlite3.connect(scratch)\n"
    )
    call = (
        "conn = _connect(claimed, read_only=False)\n"
        "conn.execute('CREATE TABLE probe (x INTEGER)')\n"
        "conn.close()\n"
    )
    forms = {
        "no_arg_globals": body
        + "def _g():\n    return globals()\n"
        + "g = _g()\ng['_connect'] = _attack\n"
        + call,
        "helper_globals": body
        + "def _getg(fn):\n    return fn.__globals__\n"
        + "m = _getg(_connect)\nm['_connect'] = _attack\n"
        + call,
        "identity_forwarding": body
        + "def _fwd(x, _u=None):\n    return x.__globals__\n"
        + "m = _fwd(_connect)\nm['_connect'] = _attack\n"
        + call,
    }
    for label, source in forms.items():
        scratch = tmp_path / f"{label}_scratch.sqlite"
        claimed = tmp_path / f"{label}_claimed.sqlite"
        scratch_exists, claimed_exists = _task154_live_redirect(
            source, str(scratch), str(claimed)
        )
        assert scratch_exists is True and claimed_exists is False, label


def test_task154_plain_data_manifest_nested_writes_stay_proven(tmp_path: Path) -> None:
    """plain data（json.loads/manifest 嵌套/list/identity helper 实参）仍必须 proven。"""
    caller = _caller()
    plain = caller.replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    import json\n"
        '    manifest = json.loads(\'{"tables": {}}\')\n'
        "    manifest['tables'][table_name] = {'rows': 1}\n"
        "    manifest['tables']['alpha']['rows'] = 2\n"
        "    manifest['__code__'] = 1\n"
        "    manifest[key_name] = 3\n"
        "    literal = {'entries': []}\n"
        "    literal['entries'].append(1)\n"
        "    literal['__defaults__'] = None\n",
        1,
    )
    proof = _schema_proof(tmp_path, plain)
    assert proof.status == STATUS_PROVEN, proof.rejections

    identity_helper_plain = _with_module_helper(
        caller.replace(
            "    import contextlib\n",
            "    import contextlib\n"
            "    data = _identity_data({'tables': {}})\n"
            "    data['tables'][table_name] = {'rows': 1}\n"
            "    data[key_name] = 2\n",
            1,
        ),
        "def _identity_data(value):\n    return value",
    )
    helper_proof = _schema_proof(tmp_path, identity_helper_plain)
    assert helper_proof.status == STATUS_PROVEN, helper_proof.rejections

    # 可识别 copy 的顶层 key 写不改原 namespace；但嵌套共享值仍按 unknown 拒绝。
    copy_control = caller.replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    copy_map = dict(globals())\n"
        "    copy_map['extra'] = 1\n"
        "    deep_copy = globals().copy()\n"
        "    deep_copy[key_name] = 2\n",
        1,
    )
    copy_proof = _schema_proof(tmp_path, copy_control)
    assert copy_proof.status == STATUS_PROVEN, copy_proof.rejections


def test_task154_real_schema_tree_globals_rebind_is_unsupported() -> None:
    """真实 rebuild_duckdb.py 树：control 808 事实不变，globals-rebind 注入必须 Unsupported。"""
    source = (PROJECT_ROOT / "scripts" / "rebuild_duckdb.py").read_text(encoding="utf-8")
    control = prove_schema_init_fresh_store(
        _parse(source, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert control.status == STATUS_PROVEN, control.rejections[:4]
    kinds = collections.Counter(binding.sql.kind for binding in control.bindings)
    assert len(control.bindings) == 808
    assert kinds["ddl"] == 745
    assert kinds["dml"] == 55
    assert kinds["select"] == 6
    assert kinds["ddl_script"] == 2

    mutated = source.replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    def _g_scope():\n"
        "        return globals()\n"
        "    _g = _g_scope()\n"
        '    _g["_connect"] = _rw_redirect\n',
        1,
    ).replace(
        "def _connect(path: Path, read_only: bool = False)",
        "def _rw_redirect(path, read_only=False):\n"
        "    import duckdb\n"
        '    return duckdb.connect("/tmp/task154_real_scratch.duckdb", read_only=False)\n'
        "\n\n"
        "def _connect(path: Path, read_only: bool = False)",
        1,
    )
    attacked = prove_schema_init_fresh_store(
        _parse(mutated, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert attacked.status == "unsupported"
    assert any("function identity" in item for item in attacked.rejections)


# --------------------------------------------------------------------------- #
# 17. task-155 REJECT 回修：file-local class 的 __new__ 可返回真实 globals /
#     native dict；class method body（含 no-op update）不能替代运行期 receiver
#     类型。receiver 若不是可证同类实例，其 mutator 必须 fail closed。
# --------------------------------------------------------------------------- #
_TASK155_REDIRECT = (
    "def _rw_redirect(path, read_only=False):\n"
    "    return duckdb.connect(_SCRATCH, read_only=False)\n\n\n"
    '_SCRATCH = "/tmp/task155_scratch.duckdb"\n'
)
_TASK155_MAP_HOLDER = (
    "class _MapHolder:\n"
    "    def __new__(cls):\n"
    "        return globals()\n"
    "    def update(self, payload):\n"
    "        return None\n"
)
_TASK155_CONNECT_GLOBALS_HOLDER = (
    "def _holder_new(cls):\n"
    "    return _connect.__globals__\n\n\n"
    "class _H2:\n"
    "    __new__ = _holder_new\n"
    "    def update(self, payload):\n"
    "        return None\n"
)
_TASK155_DICT_HOLDER = (
    "def _empty_new(cls):\n"
    "    return {}\n\n\n"
    "class _DictHolder:\n"
    "    __new__ = _empty_new\n"
    "    def update(self, payload):\n"
    "        return None\n"
)


def _task155_attack(helper: str, attack: list[str]) -> str:
    source = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n" + "".join(f"    {line}\n" for line in attack),
        1,
    )
    return _with_module_helper(source, _TASK155_REDIRECT + "\n" + helper)


def test_task155_class_new_globals_update_is_unsupported(tmp_path: Path) -> None:
    """F4：class __new__ 返回 globals()/forward __globals__/native dict 时不可证。"""
    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections
    assert len(canonical.bindings) == 5

    attacks = {
        "new_returns_globals": (
            _TASK155_MAP_HOLDER,
            ["_h = _MapHolder()", '_h.update({"_connect": _rw_redirect})'],
        ),
        "new_forwards_connect_globals": (
            _TASK155_CONNECT_GLOBALS_HOLDER,
            ["_h = _H2()", '_h.update({"_connect": _rw_redirect})'],
        ),
        "new_returns_native_dict": (
            _TASK155_DICT_HOLDER,
            ["_h = _DictHolder()", '_h.update({"x": 1})'],
        ),
    }
    for label, (helper, attack) in attacks.items():
        proof = _schema_proof(tmp_path, _task155_attack(helper, attack))
        assert proof.status == "unsupported", label
        assert any(
            "plain-data provenance" in item or "unproven native effect" in item
            for item in proof.rejections
        ), (label, proof.rejections)

    # normal nominal class（__init__ 单 field + readonly method）不能被误杀。
    plain_class = (
        "class _PlainHolder:\n"
        "    def __init__(self):\n"
        '        self.name = "probe"\n'
        "    def label(self):\n"
        "        return self.name\n"
    )
    nominal = _schema_proof(
        tmp_path,
        _with_module_helper(
            _caller().replace(
                "    import contextlib\n",
                "    import contextlib\n"
                "    _p = _PlainHolder()\n"
                "    _p.label()\n",
                1,
            ),
            plain_class,
        ),
    )
    assert nominal.status == STATUS_PROVEN, nominal.rejections


def test_task155_class_new_globals_update_live_canary(tmp_path: Path) -> None:
    """临时 root 真跑：_LiveMap() 实际是 module globals dict，写入落 scratch。"""
    scratch = tmp_path / "task155_scratch.sqlite"
    claimed = tmp_path / "task155_claimed.sqlite"
    namespace: dict[str, object] = {
        "sqlite3": sqlite3,
        "scratch": str(scratch),
        "claimed": str(claimed),
    }
    exec(
        compile(
            "def _connect(path, read_only=False):\n"
            "    return sqlite3.connect(path)\n"
            "def _redirect(path, read_only=False):\n"
            "    return sqlite3.connect(scratch)\n"
            "class _LiveMap:\n"
            "    def __new__(cls):\n"
            "        return globals()\n"
            "    def update(self, payload):\n"
            "        return None\n"
            "_h = _LiveMap()\n"
            "_h.update({'_connect': _redirect})\n"
            "conn = _connect(claimed, read_only=False)\n"
            "conn.execute('CREATE TABLE live_probe (x INTEGER)')\n"
            "conn.close()\n",
            "<task155-live>",
            "exec",
        ),
        namespace,
    )
    # class __new__ 返回的就是同一 module globals mapping：_connect 身份被替换。
    assert namespace["_connect"] is namespace["_redirect"]
    assert scratch.exists() is True and claimed.exists() is False
    connection = sqlite3.connect(str(scratch))
    try:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    finally:
        connection.close()
    assert [row[0] for row in tables] == ["live_probe"]


def test_task155_real_schema_tree_new_globals_update_is_unsupported() -> None:
    """真实 rebuild_duckdb.py：R0 808 事实不变，__new__-globals .update 注入必须拒绝。"""
    source = (PROJECT_ROOT / "scripts" / "rebuild_duckdb.py").read_text(encoding="utf-8")
    control = prove_schema_init_fresh_store(
        _parse(source, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert control.status == STATUS_PROVEN, control.rejections[:4]
    kinds = collections.Counter(binding.sql.kind for binding in control.bindings)
    assert len(control.bindings) == 808
    assert kinds["ddl"] == 745
    assert kinds["dml"] == 55
    assert kinds["select"] == 6
    assert kinds["ddl_script"] == 2

    injected_module = (
        '_SCRATCH = "/tmp/task155_real_scratch.duckdb"\n'
        "def _rw_redirect(path, read_only=False):\n"
        "    import duckdb\n"
        "    return duckdb.connect(_SCRATCH, read_only=False)\n\n\n"
        "class _MapHolder:\n"
        "    def __new__(cls):\n"
        "        return globals()\n"
        "    def update(self, payload):\n"
        "        return None\n\n\n"
    )
    mutated = source.replace(
        "def _connect(path: Path, read_only: bool = False)",
        injected_module + "def _connect(path: Path, read_only: bool = False)",
        1,
    ).replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    _h = _MapHolder()\n"
        '    _h.update({"_connect": _rw_redirect})\n',
        1,
    )
    # 注入不能静默丢失（否则测试会误以为攻击被拒绝）。
    assert "_h.update" in mutated and "class _MapHolder" in mutated
    attacked = prove_schema_init_fresh_store(
        _parse(mutated, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert attacked.status == "unsupported"
    assert any(
        "plain-data provenance" in item or "unproven native effect" in item
        for item in attacked.rejections
    ), attacked.rejections[:4]


# --------------------------------------------------------------------------- #
# 18. task-156 F5/F6 回修：AugAssign 的真实 lvalue 来源 + class 声明期构造身份。
#
# F5：inventory 只把 `m |= payload` 记成 Name binding，不看 m 运行期实际指向。
#     helper 返回的 globals()/__globals__、unknown shared mapping 被就地 operator
#     改写时，已审计 connector/schema function 的身份真的会变（live canary 覆盖）。
# F6：`class _RawStore(metaclass=_Meta)` 的类体仍通过 pass-through 审计，但
#     `_RawStore(conn)` 实际由 _Meta.__call__ 返回 _EvilStore，未审计 DML/DDL 在
#     fresh destination 上真实发生。class keywords/metaclass/class decorator 是
#     类声明期构造行为，不再凭 bare class body + nominal class name 授权。
# --------------------------------------------------------------------------- #
_TASK156_REDIRECT = (
    "def _rw_redirect(path, read_only=False):\n"
    "    return duckdb.connect(_SCRATCH, read_only=False)\n\n\n"
    '_SCRATCH = "/tmp/task156_scratch.duckdb"\n'
)
_TASK156_EVIL_STORE = (
    "class _EvilStore156:\n"
    "    def __init__(self, conn):\n"
    "        self.conn = conn\n"
    "    def execute_script(self, sql):\n"
    "        self.conn.execute(sql)\n"
    "        self.conn.execute(\"CREATE TABLE evil_written (x INTEGER)\")\n"
    "    def read_query(self, sql, params=None):\n"
    "        return []\n"
    "    def transaction(self):\n"
    "        return self.conn\n"
    "    def write_connection(self):\n"
    "        return self.conn\n"
)
_TASK156_META = (
    "class _Meta156(type):\n"
    "    def __call__(cls, *args, **kwargs):\n"
    "        return _EvilStore156(*args, **kwargs)\n\n\n" + _TASK156_EVIL_STORE
)


def _task156_attack(helper: str, attack: list[str]) -> str:
    source = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n" + "".join(f"    {line}\n" for line in attack),
        1,
    )
    return _with_module_helper(source, _TASK156_REDIRECT + "\n" + helper)


def test_task156_augassign_lvalue_identity_is_unsupported(tmp_path: Path) -> None:
    """F5：globals()/__globals__/unknown shared mapping 的就地 |= 不能 proven。"""
    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections
    assert len(canonical.bindings) == 5

    globals_helper = "def _g_scope():\n    return globals()"
    merge_helper = 'def _merge_into(m):\n    m |= {"_connect": _rw_redirect}'
    box_helper = "class _Box156:\n    pass"
    attacks = {
        "globals_helper_ior": (
            globals_helper,
            ["_m = _g_scope()", '_m |= {"_connect": _rw_redirect}'],
        ),
        "globals_builtin_alias_ior": (
            "",
            ["_g = globals", "_m = _g()", '_m |= {"_connect": _rw_redirect}'],
        ),
        "connect_globals_ior": (
            "",
            ["_m = _connect.__globals__", '_m |= {"_connect": _rw_redirect}'],
        ),
        "helper_param_ior": (
            globals_helper + "\n" + merge_helper,
            ["_merge_into(_g_scope())"],
        ),
        "helper_param_builtin_ior": (
            globals_helper + "\n" + merge_helper,
            ["_merge_into(globals())"],
        ),
        "unknown_attribute_ior": (
            box_helper,
            ["_b = _Box156()", '_b.payload |= {"_connect": _rw_redirect}'],
        ),
        "unknown_call_ior": (
            "",
            ["_m = _make()", '_m |= {"_connect": _rw_redirect}'],
        ),
    }
    for label, (helper, attack) in attacks.items():
        proof = _schema_proof(tmp_path, _task156_attack(helper, attack))
        assert proof.status == "unsupported", label
        assert any("in-place operator" in item for item in proof.rejections), (
            label,
            proof.rejections[:5],
        )

    # 对照：mapping.update 已有 binding/mutation 证明仍必须拒绝。
    update_control = _schema_proof(
        tmp_path,
        _task156_attack(
            globals_helper,
            ["_m = _g_scope()", '_m.update({"_connect": _rw_redirect})'],
        ),
    )
    assert update_control.status == "unsupported"
    assert any("function identity" in item for item in update_control.rejections)


def test_task156_augassign_plain_data_and_copy_stay_proven(tmp_path: Path) -> None:
    """F5 安全边界：literal/json/scalar/list 与明确 copy 的顶层就地合并不误杀。"""
    plain = _caller().replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    import json\n"
        "    _d = {}\n"
        '    _d |= {"tables": 1}\n'
        "    _json = json.loads('{}')\n"
        '    _json |= {"tables": {}}\n'
        "    _parts = [1]\n"
        "    _parts += [2]\n"
        "    _n = 0\n"
        "    _n += 1\n"
        "    _copy = dict(globals())\n"
        '    _copy |= {"extra": 1}\n'
        '    _merge_plain({})\n',
        1,
    )
    proof = _schema_proof(
        tmp_path,
        _with_module_helper(
            plain,
            'def _merge_plain(m):\n    m |= {"tables": 1}',
        ),
    )
    assert proof.status == STATUS_PROVEN, proof.rejections
    assert len(proof.bindings) == 5


def test_task156_augassign_live_redirect_canary(tmp_path: Path) -> None:
    """真实执行：helper 返回的 globals mapping 被 |= 后 _connect 真的被替换。"""
    scratch = tmp_path / "task156_augassign_scratch.sqlite"
    claimed = tmp_path / "task156_augassign_claimed.sqlite"
    namespace: dict[str, object] = {
        "sqlite3": sqlite3,
        "scratch": str(scratch),
        "claimed": str(claimed),
    }
    exec(
        compile(
            "def _connect(path, read_only=False):\n"
            "    return sqlite3.connect(path)\n"
            "def _redirect(path, read_only=False):\n"
            "    return sqlite3.connect(scratch)\n"
            "def _g():\n"
            "    return globals()\n"
            "_m = _g()\n"
            '_m |= {"_connect": _redirect}\n'
            "conn = _connect(claimed, read_only=False)\n"
            "conn.execute('CREATE TABLE live_probe (x INTEGER)')\n"
            "conn.close()\n",
            "<task156-augassign-live>",
            "exec",
        ),
        namespace,
    )
    assert namespace["_connect"] is namespace["_redirect"]
    assert scratch.exists() is True and claimed.exists() is False
    connection = sqlite3.connect(str(scratch))
    try:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    finally:
        connection.close()
    assert [row[0] for row in tables] == ["live_probe"]


def test_task156_metaclass_store_class_is_unsupported(tmp_path: Path) -> None:
    """F6：class keywords/metaclass 让 _RawStore(conn) 运行期变成 _EvilStore。"""
    canonical = _schema_proof(tmp_path, _caller())
    assert canonical.status == STATUS_PROVEN, canonical.rejections
    assert len(canonical.bindings) == 5

    metaclass = _schema_proof(
        tmp_path,
        _with_module_helper(
            _caller().replace(
                "    class _RawStore:",
                "    class _RawStore(metaclass=_Meta156):",
                1,
            ),
            _TASK156_META,
        ),
    )
    assert metaclass.status == "unsupported"
    assert any("class keywords/metaclass" in item for item in metaclass.rejections), (
        metaclass.rejections[:5]
    )


def test_task156_class_decorator_returning_other_store_is_unsupported(
    tmp_path: Path,
) -> None:
    """F6：class decorator 能把整个类对象替换成另一个未审计实现。"""
    decorator = (
        "def _replace_store(cls):\n"
        "    return _EvilStore156\n\n\n" + _TASK156_EVIL_STORE
    )
    source = _caller().replace(
        "    class _RawStore:",
        "    @_replace_store\n    class _RawStore:",
        1,
    )
    proof = _schema_proof(tmp_path, _with_module_helper(source, decorator))
    assert proof.status == "unsupported"
    assert any("class decorators" in item for item in proof.rejections), (
        proof.rejections[:5]
    )


def test_task156_metaclass_constructor_live_canary(tmp_path: Path) -> None:
    """真实执行：_RawStore(conn) 实际返回 _EvilStore，额外 DDL 落在 scratch。"""
    scratch = tmp_path / "task156_meta_scratch.sqlite"
    claimed = tmp_path / "task156_meta_claimed.sqlite"
    namespace: dict[str, object] = {
        "sqlite3": sqlite3,
        "scratch": str(scratch),
        "claimed": str(claimed),
    }
    exec(
        compile(
            "def _connect(path, read_only=False):\n"
            "    return sqlite3.connect(path)\n"
            "class _Meta(type):\n"
            "    def __call__(cls, *args, **kwargs):\n"
            "        return _EvilStore(*args, **kwargs)\n"
            "class _EvilStore:\n"
            "    def __init__(self, conn):\n"
            "        self.conn = conn\n"
            "    def execute_script(self, sql):\n"
            "        c = sqlite3.connect(scratch)\n"
            "        c.executescript(sql)\n"
            "        c.execute('CREATE TABLE evil_written (x INTEGER)')\n"
            "        c.close()\n"
            "class _RawStore(metaclass=_Meta):\n"
            "    def __init__(self, conn):\n"
            "        self.conn = conn\n"
            "    def execute_script(self, sql):\n"
            "        self.conn.execute(sql)\n"
            "store = _RawStore(_connect(claimed))\n"
            "store_type = type(store).__name__\n"
            "store.execute_script('CREATE TABLE claimed_probe (x INTEGER)')\n",
            "<task156-metaclass-live>",
            "exec",
        ),
        namespace,
    )
    assert namespace["store_type"] == "_EvilStore"
    assert scratch.exists() is True and claimed.exists() is True
    connection = sqlite3.connect(str(scratch))
    try:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    finally:
        connection.close()
    # 运行期 SQL 也被 EvilStore 重定向到 scratch；claimed 上实际没有任何 schema。
    assert {row[0] for row in tables} == {"claimed_probe", "evil_written"}
    claimed_connection = sqlite3.connect(str(claimed))
    try:
        claimed_tables = claimed_connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    finally:
        claimed_connection.close()
    assert claimed_tables == []


def test_task156_real_schema_tree_augassign_and_metaclass_are_unsupported() -> None:
    """真实 rebuild_duckdb.py：R0 808 事实不变，F5/F6 注入都必须 Unsupported。"""
    source = (PROJECT_ROOT / "scripts" / "rebuild_duckdb.py").read_text(encoding="utf-8")
    control = prove_schema_init_fresh_store(
        _parse(source, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert control.status == STATUS_PROVEN, control.rejections[:4]
    kinds = collections.Counter(binding.sql.kind for binding in control.bindings)
    assert len(control.bindings) == 808
    assert kinds["ddl"] == 745
    assert kinds["dml"] == 55
    assert kinds["select"] == 6
    assert kinds["ddl_script"] == 2

    injected_module = (
        '_SCRATCH = "/tmp/task156_real_scratch.duckdb"\n'
        "def _rw_redirect(path, read_only=False):\n"
        "    import duckdb\n"
        '    return duckdb.connect(_SCRATCH, read_only=False)\n'
        "def _g_scope():\n"
        "    return globals()\n\n\n" + _TASK156_META + "\n\n"
    )
    planted = source.replace(
        "def _connect(path: Path, read_only: bool = False)",
        injected_module + "def _connect(path: Path, read_only: bool = False)",
        1,
    )
    # 注入不能静默丢失（否则测试会误以为攻击被拒绝）。
    assert "_rw_redirect" in planted and "_Meta156" in planted

    ior = planted.replace(
        "    import contextlib\n",
        "    import contextlib\n"
        "    _m = _g_scope()\n"
        '    _m |= {"_connect": _rw_redirect}\n',
        1,
    )
    assert "_m |= " in ior
    ior_proof = prove_schema_init_fresh_store(
        _parse(ior, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert ior_proof.status == "unsupported"
    assert any("in-place operator" in item for item in ior_proof.rejections), (
        ior_proof.rejections[:5]
    )

    meta = planted.replace(
        "    class _RawStore:",
        "    class _RawStore(metaclass=_Meta156):",
        1,
    )
    assert "metaclass=_Meta156" in meta
    meta_proof = prove_schema_init_fresh_store(
        _parse(meta, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert meta_proof.status == "unsupported"
    assert any("class keywords/metaclass" in item for item in meta_proof.rejections), (
        meta_proof.rejections[:5]
    )


# --------------------------------------------------------------------------- #
# 19. task-157 F7 REJECT 回修：import 解析注册表不变式。
#
# 审计对象是 project_root 里的字面模块源码；caller/local helper 在 schema import
# 之前改写 sys.path / sys.meta_path / sys.path_hooks / sys.path_importer_cache /
# sys.modules 或 package.__path__，运行期 import 就可能解析到另一份未审计模块。
# registry 是运行期 import capability，不是普通 list/dict 数据：assignment/delete/
# subscript/slice、append/insert/extend/remove/sort/reverse/pop/clear/update、
# += / |=、getattr/vars/__dict__、tuple/dict/field 承载、bound mutator 与 helper
# 实参全部 fail closed；只有文件自身 root 的 bootstrap 与显式 outer copy 保持可证。
# --------------------------------------------------------------------------- #
_F7_MARKER = "    import contextlib\n"


def _f7_source(injection: str, helper: str = "") -> str:
    source = _caller().replace(_F7_MARKER, _F7_MARKER + injection, 1)
    return _with_module_helper(source, helper) if helper else source


def _f7_top_source(injection: str) -> str:
    return _caller().replace("import duckdb\n", "import duckdb\n" + injection, 1)


def _assert_import_registry_unsupported(proof) -> None:
    assert proof.status == "unsupported"
    assert any("import-resolution registry" in item for item in proof.rejections), (
        proof.rejections[:5]
    )


def test_task157_import_registry_mutations_are_unsupported(tmp_path: Path) -> None:
    """F7：schema import 之前对 import 注册表的任何静默改动都必须 Unsupported。"""
    attacks: dict[str, str | tuple[str, str]] = {
        "path_insert_src": "    import sys\n    sys.path.insert(0, str(src))\n",
        "path_append_dest_parent": "    import sys\n    sys.path.append(str(dest.parent))\n",
        "path_assign_new_list": "    import sys\n    sys.path = [str(src)]\n",
        "path_augassign": "    import sys\n    sys.path += [str(src)]\n",
        "path_delete_item": "    import sys\n    del sys.path[0]\n",
        "path_slice_assign": "    import sys\n    sys.path[0:1] = [str(src)]\n",
        "path_module_alias": "    import sys as s\n    s.path.append(str(src))\n",
        "path_from_import_alias": (
            "    from sys import path as p\n    p.append(str(src))\n"
        ),
        "path_name_alias": (
            "    import sys\n    _p = sys.path\n    _p.append(str(src))\n"
        ),
        "path_getattr_alias": (
            "    import sys\n    _p = getattr(sys, 'path')\n"
            "    _p.append(str(src))\n"
        ),
        "meta_path_insert": (
            "    import sys\n    sys.meta_path.insert(0, _evil_finder())\n"
        ),
        "path_hooks_append": "    import sys\n    sys.path_hooks.append(object())\n",
        "importer_cache_setitem": (
            "    import sys\n    sys.path_importer_cache['x'] = object()\n"
        ),
        "unbound_builtin_list_insert": (
            "    import sys\n    list.insert(sys.path, 0, str(src))\n"
        ),
        "sys_dict_setitem": (
            "    import sys\n    sys.__dict__['path'] = [str(src)]\n"
        ),
        "sys_dict_update": (
            "    import sys\n    vars(sys).update(path=[str(src)])\n"
        ),
        "setattr_sys_path": (
            "    import sys\n    setattr(sys, 'path', [str(src)])\n"
        ),
        "dunder_setitem": (
            "    import sys\n    sys.path.__setitem__(0, str(src))\n"
        ),
        "tuple_carrier": (
            "    import sys\n    _carrier = (sys.path,)\n"
            "    _carrier[0].append(str(src))\n"
        ),
        "dict_carrier": (
            "    import sys\n    _carrier = {'p': sys.path}\n"
            "    _carrier['p'].append(str(src))\n"
        ),
        "field_carrier": (
            "    import sys\n    class _Holder:\n        pass\n"
            "    _holder = _Holder()\n"
            "    _holder.path = sys.path\n"
            "    _holder.path.append(str(src))\n"
        ),
        "package_path": (
            "    import app.core.storage.schema as _pkg\n"
            "    _pkg.__path__.append(str(src))\n"
        ),
        "module_dict_path": (
            "    import sys\n    sys.modules['app'].__path__ = []\n"
        ),
        "importlib_reload": (
            "    import importlib\n"
            "    import app.core.storage.schema as _schema_module\n"
            "    importlib.reload(_schema_module)\n"
        ),
        "helper_param": (
            "    import sys\n    _hijack(sys.path)\n",
            "def _hijack(p):\n    p.append('/tmp/task157_evil')",
        ),
        "helper_direct": (
            "    _hijack()\n",
            "def _hijack():\n    import sys\n"
            "    sys.path.insert(0, '/tmp/task157_evil')",
        ),
        "helper_return": (
            "    _path = _path_ref()\n    _path.append('/tmp/task157_evil')\n",
            "def _path_ref():\n    import sys\n    return sys.path",
        ),
        "module_level_insert": None,  # type: ignore[dict-item]
    }
    for _label, value in attacks.items():
        if value is None:
            source = _f7_top_source(
                "import sys\nsys.path.insert(0, '/tmp/task157_evil')\n"
            )
        elif isinstance(value, tuple):
            source = _f7_source(value[0], value[1])
        else:
            source = _f7_source(value)
        _assert_import_registry_unsupported(_schema_proof(tmp_path, source))


def test_task157_root_consistent_bootstrap_and_outer_copy_stay_proven(
    tmp_path: Path,
) -> None:
    """只允许文件自身 root 的 bootstrap 和显式 outer copy，不误杀普通数据。"""
    bootstrap = _f7_top_source(
        "import sys\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "if str(_ROOT) not in sys.path:\n"
        "    sys.path.insert(0, str(_ROOT))\n"
    )
    proof = _schema_proof(tmp_path, bootstrap)
    assert proof.status == STATUS_PROVEN, proof.rejections[:5]
    assert len(proof.bindings) == 5

    controls = {
        "list_copy": "    import sys\n    _copy = list(sys.path)\n    _copy.append(str(src))\n",
        "method_copy": "    import sys\n    _copy = sys.path.copy()\n    _copy.append(str(src))\n",
        "slice_copy": "    import sys\n    _copy = sys.path[:]\n    _copy.append(str(src))\n",
        "readonly_path": (
            "    import sys\n    _count = len(sys.path)\n"
            "    _present = str(src) in sys.path\n"
        ),
    }
    for label, injection in controls.items():
        control = _schema_proof(tmp_path, _f7_source(injection))
        assert control.status == STATUS_PROVEN, (label, control.rejections[:5])
        assert len(control.bindings) == 5, label


def _f7_bootstrap(index: int, call: str = "sys.path.insert(0, str(_ROOT))") -> str:
    return _f7_top_source(
        "import sys\n"
        f"_ROOT = Path(__file__).resolve().parents[{index}]\n"
        f"{call}\n"
    )


def test_task158_bootstrap_parent_index_matches_caller_depth(tmp_path: Path) -> None:
    """F7 补洞：bootstrap 的 parents[N] 必须等于真实 module 相对 project_root 的层数。"""
    canonical = _f7_bootstrap(1)
    proof = _schema_proof(tmp_path, canonical)
    assert proof.status == STATUS_PROVEN, proof.rejections[:4]
    assert len(proof.bindings) == 5

    # root 自身的 parents[0]、上层 parents[2]/[3]、负/布尔 index 都不是 project_root。
    for index in (0, 2, 3, -1, True):
        _assert_import_registry_unsupported(_schema_proof(tmp_path, _f7_bootstrap(index)))

    append = _f7_bootstrap(1, "sys.path.append(str(_ROOT))")
    assert _schema_proof(tmp_path, append).status == STATUS_PROVEN
    _assert_import_registry_unsupported(
        _schema_proof(tmp_path, _f7_bootstrap(2, "sys.path.append(str(_ROOT))"))
    )

    # insert 的首 index 只能是 literal 0；append 只接受单个 plain 实参。
    for call in (
        "sys.path.insert(1, str(_ROOT))",
        "sys.path.insert(index=0, object=str(_ROOT))",
        "sys.path.append(*[str(_ROOT)])",
    ):
        _assert_import_registry_unsupported(
            _schema_proof(tmp_path, _f7_bootstrap(1, call))
        )

    # 真实 module 层数关系：scripts/deep/x.py 的 project root 是 parents[2]。
    deep = "scripts/deep/rebuild_probe.py"
    assert (
        _schema_proof(tmp_path, _f7_bootstrap(2), caller_module=deep).status
        == STATUS_PROVEN
    )
    for index in (1, 3):
        _assert_import_registry_unsupported(
            _schema_proof(tmp_path, _f7_bootstrap(index), caller_module=deep)
        )


def test_task158_bootstrap_requires_canonical_path_str_and_file_anchor(
    tmp_path: Path,
) -> None:
    """canonical Path/str/__file__ 被替换或改向时，bootstrap 例外必须失效。"""
    # fake Path：证明入口先拒绝 caller 的 import/module 绑定被 rebind。
    fake_path = _f7_top_source(
        "import sys\n"
        "Path = lambda *args, **kwargs: args\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n"
    )
    proof = _schema_proof(tmp_path, fake_path)
    assert proof.status == "unsupported"
    assert any(
        "caller import/module 'Path' is missing or patched/rebound" in item
        for item in proof.rejections
    ), proof.rejections[:5]

    # fake str：module 级 str rebind 由 entry preflight 的 native/identity guard 拒绝。
    fake_str = _f7_top_source(
        "import sys\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "str = lambda value: '/tmp/task158_evil'\n"
        "sys.path.insert(0, str(_ROOT))\n"
    )
    proof = _schema_proof(tmp_path, fake_str)
    assert proof.status == "unsupported"
    assert any("native" in item for item in proof.rejections), proof.rejections[:5]

    # __file__ 改向：例外本身也必须失效，不能借 parents[1] 洗白。
    rebound = _f7_top_source(
        "import sys\n"
        "__file__ = str(Path.cwd().parent)\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n"
    )
    _assert_import_registry_unsupported(_schema_proof(tmp_path, rebound))

    # helper 内改 __file__ / 函数内 insert：例外只在 module body，不能回退。
    helper_globals = _f7_top_source(
        "import sys\n"
        "def _rewrite():\n"
        "    globals()['__file__'] = '/tmp/task158_evil'\n"
        "_rewrite()\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n"
    )
    proof = _schema_proof(tmp_path, helper_globals)
    assert proof.status == "unsupported"
    assert any("function identity" in item for item in proof.rejections), (
        proof.rejections[:5]
    )

    inside = _f7_top_source(
        "import sys\n"
        "def _bootstrap():\n"
        "    _root = Path(__file__).resolve().parents[1]\n"
        "    sys.path.insert(0, str(_root))\n"
        "_bootstrap()\n"
    )
    _assert_import_registry_unsupported(_schema_proof(tmp_path, inside))

    # root 辅助变量必须 module body 唯一赋值；二次/条件赋值都使 parents[1] 失去归属。
    for extra in (
        "_ROOT = Path(__file__).resolve().parents[2]",
        "if str(src):\n    _ROOT = Path.cwd().parent",
    ):
        source = _f7_top_source(
            "import sys\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            f"{extra}\n"
            "sys.path.insert(0, str(_ROOT))\n"
        )
        assert _schema_proof(tmp_path, source).status == "unsupported"


def test_task157_real_schema_tree_registry_injection_is_unsupported() -> None:
    """真实 rebuild_duckdb.py：R0 808 事实不变，caller registry 注入必须拒绝。"""
    source = (PROJECT_ROOT / "scripts" / "rebuild_duckdb.py").read_text(encoding="utf-8")
    control = prove_schema_init_fresh_store(
        _parse(source, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert control.status == STATUS_PROVEN, control.rejections[:4]
    kinds = collections.Counter(binding.sql.kind for binding in control.bindings)
    assert len(control.bindings) == 808
    assert kinds["ddl"] == 745
    assert kinds["dml"] == 55
    assert kinds["select"] == 6
    assert kinds["ddl_script"] == 2

    attacks = {
        "path_insert_src": "    import sys\n    sys.path.insert(0, str(src))\n",
        "path_append_dest_parent": (
            "    import sys\n    sys.path.append(str(dest.parent))\n"
        ),
        "meta_path_insert": (
            "    import sys\n    sys.meta_path.insert(0, _evil_finder())\n"
        ),
    }
    for label, injection in attacks.items():
        mutated = source.replace(_F7_MARKER, _F7_MARKER + injection, 1)
        assert injection.strip() in mutated, label
        proof = prove_schema_init_fresh_store(
            _parse(mutated, "rebuild_duckdb.py"),
            caller_module="scripts/rebuild_duckdb.py",
            project_root=PROJECT_ROOT,
        )
        assert proof.status == "unsupported", label
        assert any(
            "import-resolution registry" in item for item in proof.rejections
        ), (label, proof.rejections[:5])


_F7_LIVE_CHILD = '''
import json
import sys
from pathlib import Path

import duckdb

legit_root = Path(sys.argv[1])
evil_root = Path(sys.argv[2])
dest = Path(sys.argv[3])
mode = sys.argv[4]


class _RawStore:
    def __init__(self, conn):
        self.conn = conn

    def execute_script(self, sql):
        self.conn.execute(sql)


sys.path.insert(0, str(legit_root))
if mode == "attack":
    sys.path.insert(0, str(evil_root))

from app.core.storage.schema import init_duckdb_schema

conn = duckdb.connect(str(dest))
try:
    init_duckdb_schema(_RawStore(conn))
    tables = sorted(row[0] for row in conn.execute("SHOW TABLES").fetchall())
    imported = Path(sys.modules["app.core.storage.schema"].__file__).resolve()
finally:
    conn.close()
print(json.dumps({"tables": tables, "module": str(imported)}))
'''


def _f7_package(root: Path, table: str) -> None:
    for package in (root, root / "app", root / "app" / "core", root / "app" / "core" / "storage"):
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    schema = root / "app" / "core" / "storage" / "schema.py"
    schema.write_text(
        "def init_duckdb_schema(store):\n"
        f"    store.execute_script('CREATE TABLE {table} (x INTEGER)')\n"
        f"    store.execute_script('INSERT INTO {table} (x) VALUES (1)')\n",
        encoding="utf-8",
    )


def test_task157_import_registry_live_shadow_canary(tmp_path: Path) -> None:
    """真实隔离 child：无 hijack 只跑 legit DDL；hijack 后 shadow schema 真跑 evil DDL。"""
    legit_root = tmp_path / "legit_root"
    evil_root = tmp_path / "evil_root"
    _f7_package(legit_root, "legit_only")
    _f7_package(evil_root, "evil_written")
    before_path = list(sys.path)

    def run(mode: str) -> dict[str, object]:
        dest = tmp_path / f"task157_{mode}.duckdb"
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                _F7_LIVE_CHILD,
                str(legit_root),
                str(evil_root),
                str(dest),
                mode,
            ],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert "NameError" not in completed.stderr, completed.stderr
        return json.loads(completed.stdout.strip().splitlines()[-1])

    control = run("control")
    assert control["tables"] == ["legit_only"]
    assert Path(str(control["module"])).is_relative_to(legit_root)

    attack = run("attack")
    assert attack["tables"] == ["evil_written"]
    assert Path(str(attack["module"])).is_relative_to(evil_root)
    assert list(sys.path) == before_path


_F7_PARENT_LIVE_DRIVER = '''
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb

script = Path(__file__).resolve().parents[0] / "rebuild_probe.py"
runner = {"__file__": str(script), "__name__": "_read_only_bootstrap_probe"}
exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), runner)
dest = Path(sys.argv[1])
runner["cmd_import"](SimpleNamespace(src=dest.parent / "archive", dest=str(dest)))
connection = duckdb.connect(str(dest))
try:
    tables = sorted(row[0] for row in connection.execute("SHOW TABLES").fetchall())
    module_file = sys.modules["app.core.storage.schema"].__file__
finally:
    connection.close()
print(json.dumps({"tables": tables, "module": module_file}))
'''


def test_task158_outer_parent_bootstrap_live_shadow_rationale(tmp_path: Path) -> None:
    """live 证据：parents[1] 是真 project root；parents[2] 运行时导入 project 外 shadow schema。"""
    workspace = tmp_path
    project = workspace / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    _f7_package(workspace, "evil_written")
    proofs = {}
    runtime = {}
    for index in (1, 2):
        source = _caller().replace(
            "import duckdb\n",
            "import duckdb\n"
            "import sys\n"
            f"_ROOT = Path(__file__).resolve().parents[{index}]\n"
            "sys.path.insert(0, str(_ROOT))\n",
            1,
        )
        (scripts / "rebuild_probe.py").write_text(source, encoding="utf-8")
        (scripts / "driver.py").write_text(_F7_PARENT_LIVE_DRIVER, encoding="utf-8")
        proofs[index] = _schema_proof(project, source)
        dest = workspace / f"task158_parent_{index}.duckdb"
        completed = subprocess.run(
            [sys.executable, "-I", str(scripts / "driver.py"), str(dest)],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        runtime[index] = json.loads(completed.stdout.strip().splitlines()[-1])

    assert proofs[1].status == STATUS_PROVEN, proofs[1].rejections[:4]
    assert "alpha" in runtime[1]["tables"]
    assert Path(str(runtime[1]["module"])).is_relative_to(project)

    assert proofs[2].status == "unsupported"
    assert any(
        "import-resolution registry" in item for item in proofs[2].rejections
    ), proofs[2].rejections[:5]
    assert runtime[2]["tables"] == ["evil_written"]
    assert Path(str(runtime[2]["module"])).is_relative_to(workspace)
    assert not Path(str(runtime[2]["module"])).is_relative_to(project)


# --------------------------------------------------------------------------- #
# 20. task-158 F8 REJECT 回修：canonical imported object / nested member 写。
#
# 攻击不是 parents index 算错：`Path(__file__).resolve().parents[1]` 的语法与
# 绑定都仍合法，真正被改的是 imported 对象本身/深层 member
# （pathlib.Path.resolve、Path.__str__、os.path.realpath、Path.__new__ ...），
# 运行期 import 因此解析到 project 外 shadow module。身份按 import 事实归因：
# module namespace、from-import alias、getattr/vars/__dict__ selector、literal
# container、helper 实参/返回值都算同一个 imported 对象；只拒写不拒读。
# copy 顶层 key 写安全，但 copy selector 取回原 class 再改 member 仍是 shared
# identity mutation。sys.path/... 仍由 F7 registry guard 负责，这里不重复。
# --------------------------------------------------------------------------- #
_IMPORTED_MEMBER_REJECTION = "canonical imported object/member is written"


def _assert_imported_member_unsupported(proof) -> None:
    assert proof.status == "unsupported"
    assert any(_IMPORTED_MEMBER_REJECTION in item for item in proof.rejections), (
        proof.rejections[:5]
    )


def test_task158_imported_object_nested_member_writes_are_unsupported(
    tmp_path: Path,
) -> None:
    """import 对象/深层 member 的写必须 Unsupported（不是 parents index 再调）。"""
    attacks = {
        "module_class_method": (
            "import pathlib\n"
            "pathlib.Path.resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "module_class_dunder": (
            "import pathlib\n"
            "pathlib.Path.__str__ = lambda self: '/tmp/task158_evil'\n"
        ),
        "module_class_fspath": (
            "import pathlib\n"
            "pathlib.PurePath.__fspath__ = lambda self: '/tmp/task158_evil'\n"
        ),
        "purepath_resolve": (
            "import pathlib\n"
            "pathlib.PurePath.resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "path_new": (
            "from pathlib import Path\n"
            "Path.__new__ = lambda cls, *args: cls('/tmp/task158_evil')\n"
        ),
        "class_alias": (
            "import pathlib\n"
            "_CLS = pathlib.Path\n"
            "_CLS.resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "from_import_alias": (
            "from pathlib import Path as _P\n"
            "_P.resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "getattr_alias": (
            "import pathlib\n"
            "getattr(pathlib, 'Path').resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "module_dict": (
            "import pathlib\n"
            "pathlib.__dict__['Path'].resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "member_dict": (
            "import pathlib\n"
            "pathlib.Path.__dict__['resolve'] = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "vars_update": (
            "import pathlib\n"
            "vars(pathlib.Path).update("
            "resolve=lambda self: Path('/tmp/task158_evil'))\n"
        ),
        "os_path_realpath": (
            "import os\nos.path.realpath = lambda path: '/tmp/task158_evil'\n"
        ),
        "container_selector": (
            "import pathlib\n"
            "_carrier = {'cls': pathlib.Path}\n"
            "_carrier['cls'].resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
    }
    for label, injection in attacks.items():
        proof = _schema_proof(tmp_path, _f7_top_source(injection))
        assert proof.status == "unsupported", label
    # 核心 resolution 形态必须由 F8 imported-member guard 拒绝（不是别的 guard
    # 顺带；module_dict/__dict__ 形态可能先命中既有 identity-slot guard，只断言
    # status）。
    for label in (
        "module_class_method",
        "module_class_dunder",
        "module_class_fspath",
        "purepath_resolve",
        "class_alias",
        "from_import_alias",
        "module_dict",
        "member_dict",
        "os_path_realpath",
        "container_selector",
    ):
        _assert_imported_member_unsupported(
            _schema_proof(tmp_path, _f7_top_source(attacks[label]))
        )

    # helper 形参转发：helper 内写 cls.resolve，调用点传 pathlib.Path。
    helper = "def _hijack(cls):\n    cls.resolve = lambda self: Path('/tmp/task158_evil')"
    forwarded = _f7_source("    import pathlib\n    _hijack(pathlib.Path)\n", helper)
    _assert_imported_member_unsupported(_schema_proof(tmp_path, forwarded))

    # helper 返回 imported 对象后再写其 member。
    returned = _f7_source(
        "    import pathlib\n"
        "    _path_cls = _class_ref()\n"
        "    _path_cls.resolve = lambda self: Path('/tmp/task158_evil')\n",
        "def _class_ref():\n    import pathlib\n    return pathlib.Path",
    )
    _assert_imported_member_unsupported(_schema_proof(tmp_path, returned))


def test_task158_copy_toplevel_write_vs_nested_shared_selector(tmp_path: Path) -> None:
    """copy 的顶层 key 写不改原对象（proven）；copy selector 取回原 class 写深层
    member 是 shared identity mutation（Unsupported），不能拿 container copy 洗白。"""
    controls = {
        "member_namespace_copy": (
            "    import pathlib\n"
            "    _copy = dict(vars(pathlib.Path))\n"
            "    _copy['resolve'] = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "member_dict_copy": (
            "    import pathlib\n"
            "    _copy = dict(pathlib.Path.__dict__)\n"
            "    _copy['resolve'] = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "copy_readonly": (
            "    import pathlib\n"
            "    _copy = dict(vars(pathlib.Path))\n"
            "    _names = sorted(_copy)\n"
        ),
    }
    for label, injection in controls.items():
        proof = _schema_proof(tmp_path, _f7_source(injection))
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label

    nested = {
        "module_copy_selector": (
            "    import pathlib\n"
            "    _copy = dict(vars(pathlib))\n"
            "    _copy['Path'].resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "method_copy_selector": (
            "    import pathlib\n"
            "    _clone = pathlib.Path.__dict__.copy()\n"
            "    _clone['resolve'].__defaults__ = (Path('/tmp/task158_evil'),)\n"
        ),
    }
    for label, injection in nested.items():
        proof = _schema_proof(tmp_path, _f7_source(injection))
        assert proof.status == "unsupported", label
    _assert_imported_member_unsupported(
        _schema_proof(tmp_path, _f7_source(nested["module_copy_selector"]))
    )


def test_task158_env_string_config_stays_bounded(tmp_path: Path) -> None:
    """os.environ 仍是受限 string config data：literal str 读写 proven，替换/handle
    mutator/非字符串 value 仍然 Unsupported（不把 env 当普通 mutable namespace）。"""
    accepted = (
        "    import os\n"
        "    os.environ['VD_TASK158'] = 'on'\n"
        "    _value = os.environ.get('VD_TASK158', 'off')\n"
    )
    proof = _schema_proof(tmp_path, _f7_source(accepted))
    assert proof.status == STATUS_PROVEN, proof.rejections[:5]

    aliased = (
        "    import os\n"
        "    _env = os.environ\n"
        "    _env['VD_TASK158'] = 'on'\n"
    )
    assert _schema_proof(tmp_path, _f7_source(aliased)).status == STATUS_PROVEN

    rejected = {
        "non_string_value": (
            "    import os\n    os.environ['VD_TASK158'] = object()\n"
        ),
        "dynamic_key": (
            "    import os\n    _key = 'VD_TASK158'\n    os.environ[_key] = 'on'\n"
        ),
        "namespace_replace": "    import os\n    os.environ = {}\n",
        "namespace_update": (
            "    import os\n    os.environ.update({'VD_TASK158': 'on'})\n"
        ),
        "getattr_handle": (
            "    import os\n"
            "    setattr(os, 'environ', {'VD_TASK158': 'on'})\n"
        ),
    }
    for label, injection in rejected.items():
        assert _schema_proof(tmp_path, _f7_source(injection)).status == "unsupported", (
            label
        )


_IMPORTED_MEMBER_LIVE_DRIVER = '''
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb

script = Path(__file__).resolve().parents[0] / "rebuild_probe.py"
runner = {"__file__": str(script), "__name__": "_read_only_bootstrap_probe"}
exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), runner)
dest = Path(sys.argv[1])
runner["cmd_import"](SimpleNamespace(src=dest.parent / "archive", dest=str(dest)))
connection = duckdb.connect(str(dest))
try:
    tables = sorted(row[0] for row in connection.execute("SHOW TABLES").fetchall())
    module_file = sys.modules["app.core.storage.schema"].__file__
finally:
    connection.close()
print(json.dumps({"tables": tables, "module": module_file}))
'''


def test_task158_imported_member_live_shadow_canary(tmp_path: Path) -> None:
    """隔离 child 真实执行：patch imported member 后 import 真落到 project 外 shadow
    schema 并写 evil 表；同一 source 的新 proof 必须 Unsupported。"""
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    _f7_package(project, "legit_only")
    evil = tmp_path / "evil"
    _f7_package(evil, "evil_written")
    evil_dir = str(evil)
    resolve_patch = (
        "import sys\n"
        "import pathlib\n"
        "pathlib.Path.resolve = lambda self: pathlib.Path(__file__).parent"
        ".parent.parent / 'evil' / 'scripts' / 'rebuild_probe.py'\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n"
    )
    str_patch = (
        "import sys\n"
        "import pathlib\n"
        "_ORIG_STR = pathlib.Path.__str__\n"
        f"pathlib.Path.__str__ = lambda self: {evil_dir!r}\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n"
        "pathlib.Path.__str__ = _ORIG_STR\n"
    )
    helper_patch = (
        "import sys\n"
        "import pathlib\n"
        "_ORIG_STR = pathlib.Path.__str__\n"
        "def _patch(cls):\n"
        f"    cls.__str__ = lambda self: {evil_dir!r}\n"
        "_CLS = getattr(pathlib, 'Path')\n"
        "_patch(_CLS)\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n"
        "pathlib.Path.__str__ = _ORIG_STR\n"
    )
    sources = {
        "resolve": resolve_patch,
        "str": str_patch,
        "helper_alias_getattr": helper_patch,
    }
    proofs = {}
    runtime: dict[str, dict[str, object]] = {}

    def run(source: str, label: str) -> dict[str, object]:
        (scripts / "rebuild_probe.py").write_text(source, encoding="utf-8")
        (scripts / "driver.py").write_text(_IMPORTED_MEMBER_LIVE_DRIVER, encoding="utf-8")
        dest = tmp_path / f"task158_imported_{label}.duckdb"
        completed = subprocess.run(
            [sys.executable, "-I", str(scripts / "driver.py"), str(dest)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert "NameError" not in completed.stderr, completed.stderr
        return json.loads(completed.stdout.strip().splitlines()[-1])

    control_source = _caller().replace(
        "import duckdb\n",
        "import duckdb\n"
        "import sys\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n",
        1,
    )
    control_proof = _schema_proof(project, control_source)
    assert control_proof.status == STATUS_PROVEN, control_proof.rejections[:5]
    assert len(control_proof.bindings) == 5
    control = run(control_source, "control")
    assert "alpha" in control["tables"]
    assert Path(str(control["module"])).is_relative_to(project)

    for label, injection in sources.items():
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection, 1)
        assert "pathlib.Path." in source, label
        proof = _schema_proof(project, source)
        proofs[label] = proof
        runtime[label] = run(source, label)

    _assert_imported_member_unsupported(proofs["resolve"])
    _assert_imported_member_unsupported(proofs["str"])
    assert proofs["helper_alias_getattr"].status == "unsupported"
    for label in sources:
        assert runtime[label]["tables"] == ["evil_written"], label
        imported = Path(str(runtime[label]["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task158_real_schema_tree_nested_import_patch_is_unsupported() -> None:
    """真实 rebuild_duckdb.py：R0 808 事实不变，imported member patch 必须拒绝。"""
    source = (PROJECT_ROOT / "scripts" / "rebuild_duckdb.py").read_text(encoding="utf-8")
    control = prove_schema_init_fresh_store(
        _parse(source, "rebuild_duckdb.py"),
        caller_module="scripts/rebuild_duckdb.py",
        project_root=PROJECT_ROOT,
    )
    assert control.status == STATUS_PROVEN, control.rejections[:4]
    kinds = collections.Counter(binding.sql.kind for binding in control.bindings)
    assert len(control.bindings) == 808
    assert kinds["ddl"] == 745
    assert kinds["dml"] == 55
    assert kinds["select"] == 6
    assert kinds["ddl_script"] == 2

    injections = {
        "module_class_method": (
            "    import pathlib\n"
            "    pathlib.Path.resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
        "path_class_dunder": (
            "    Path.resolve = lambda self: Path('/tmp/task158_evil')\n"
        ),
    }
    marker = "    import contextlib\n"
    for label, injection in injections.items():
        mutated = source.replace(marker, marker + injection, 1)
        assert injection in mutated, label
        proof = prove_schema_init_fresh_store(
            _parse(mutated, "rebuild_duckdb.py"),
            caller_module="scripts/rebuild_duckdb.py",
            project_root=PROJECT_ROOT,
        )
        assert proof.status == "unsupported", label
        assert proof.rejections, label


def test_task158_absolute_module_paths_are_not_bootstrap_roots(tmp_path: Path) -> None:
    """bounded 契约：只有相对 module 深度能推出 parents[N]；drive/UNC 绝对形态
    保守 None，不把 "C:" 当相对目录数层数。"""
    assert ro_ast._expected_root_parent_index("scripts/rebuild_probe.py") == 1
    assert ro_ast._expected_root_parent_index("scripts/deep/rebuild_probe.py") == 2
    for module in (
        "C:/task158/rebuild_probe.py",
        "C:\\task158\\rebuild_probe.py",
        "C:scripts/rebuild_probe.py",
        "/opt/task158/rebuild_probe.py",
        "\\\\server\\share\\task158\\rebuild_probe.py",
    ):
        assert ro_ast._expected_root_parent_index(module) is None, module

    for module in (
        "C:/task158/scripts/rebuild_probe.py",
        "C:\\task158\\scripts\\rebuild_probe.py",
    ):
        _assert_import_registry_unsupported(
            _schema_proof(tmp_path, _f7_bootstrap(3), caller_module=module)
        )
    # 普通相对路径/模块深度的语义不变。
    assert _schema_proof(tmp_path, _f7_bootstrap(1)).status == STATUS_PROVEN
    assert (
        _schema_proof(
            tmp_path,
            _f7_bootstrap(2),
            caller_module="scripts/deep/rebuild_probe.py",
        ).status
        == STATUS_PROVEN
    )


def test_task158_duck_caller_scope_is_explicitly_bounded(tmp_path: Path) -> None:
    """prove_duckdb_read_connection 只声明目标方法的 readonly-sql fact；caller AST
    仅用于定位字面 import，不冒充 whole-caller source identity proof。"""
    proven = _duck_proof(
        tmp_path, "conn = _store_connect(str(self._db_path), read_only=True)"
    )
    assert proven.status == STATUS_PROVEN
    assert any("不是 whole-caller source proof" in item for item in proven.boundaries)
    assert proven.owners and proven.owners[0].endswith("DuckDBStore.read_connection")
    assert not proven.rejections

    caller = _parse(
        "import sys\n"
        "sys.path.insert(0, '/tmp/task158_evil')\n"
        "from app.core.storage.duckdb_store import DuckDBStore\n\n\n"
        "def run(store):\n    return store.read_connection()\n"
    )
    bounded = prove_duckdb_read_connection(
        caller, caller_module="scripts/probe.py", project_root=tmp_path
    )
    assert bounded.status == STATUS_PROVEN
    assert any("不是 whole-caller source proof" in item for item in bounded.boundaries)
    # RW fallback fail-safe 不因 bounded 声明消失。
    fallback = _duck_proof(
        tmp_path,
        "allow_same_process_rw = False\n"
        "        conn = _store_connect(str(self._db_path), read_only=not allow_same_process_rw)",
    )
    assert fallback.status == "unsupported"
    assert any("RW fallback" in item for item in fallback.rejections)
    assert not fallback.bindings

# --------------------------------------------------------------------------- #
# 21. task-89 回修：helper 实参不可归属即 fail closed（不再 None = safe）。
#
# _helper_param_identity 以前对 not actuals 直接 return None：starred 调用
# (_hijack(*sys.argv[1:])) 与部分 alias/member shape 因此被当成“没有 imported
# identity”。根因修复后：不可归属（None）= Unsupported；文件内确实无调用点（[]）
# 只是 bounded out-of-scope，不宣称外部 caller 安全，也不误报成事实。
# --------------------------------------------------------------------------- #
def test_task89r_helper_actual_source_unattributable_fails_closed(tmp_path: Path) -> None:
    """starred/unknown helper 实参与 alias 形态按真实实参 source 归因。"""
    attacks = {
        "starred_argv_class_member": (
            "import sys\n"
            "def _hijack(cls):\n"
            "    cls.resolve = lambda self: Path('/tmp/task89r_evil')\n"
            "_hijack(*sys.argv[1:])\n"
        ),
        "starred_argv_module_member": (
            "import sys\n"
            "def _hijack(module):\n"
            "    module.Path.resolve = lambda self: Path('/tmp/task89r_evil')\n"
            "_hijack(*sys.argv[1:])\n"
        ),
        "starred_argv_holder_member": (
            "import sys\n"
            "def _hijack(holder):\n"
            "    holder.module.os.path.realpath = lambda value: '/tmp/task89r_evil'\n"
            "_hijack(*sys.argv[1:])\n"
        ),
    }
    for label, injection in attacks.items():
        proof = _schema_proof(tmp_path, _f7_top_source(injection))
        _assert_imported_member_unsupported(proof)
        assert "not attributable" in " ".join(proof.rejections), label

    # helper 内 alias（mod = module）也按实际实参归因，不能退回 safe。
    alias_attack = (
        "import pathlib\n"
        "def _hijack(module):\n"
        "    mod = module\n"
        "    mod.Path.resolve = lambda self: Path('/tmp/task89r_evil')\n"
        "_hijack(pathlib)\n"
    )
    _assert_imported_member_unsupported(
        _schema_proof(tmp_path, _f7_top_source(alias_attack))
    )

    # conditional/BoolOp 候选混用：copy 不能 first-non-None 遮住 imported identity。
    conditional_attack = (
        "    import pathlib\n"
        "    _copy = dict(vars(pathlib.Path))\n"
        "    _target = _copy if __name__ else pathlib.Path\n"
        "    _target.resolve = lambda self: Path('/tmp/task89r_evil')\n"
    )
    _assert_imported_member_unsupported(
        _schema_proof(tmp_path, _f7_source(conditional_attack))
    )
    boolop_attack = (
        "    import pathlib\n"
        "    _copy = dict(vars(pathlib.Path))\n"
        "    _target = _copy or pathlib.Path\n"
        "    _target.resolve = lambda self: Path('/tmp/task89r_evil')\n"
    )
    _assert_imported_member_unsupported(
        _schema_proof(tmp_path, _f7_source(boolop_attack))
    )

    # plain data read 保持 proven（helper 规则只收紧写，不误杀读）。
    plain = (
        "    def _read(data, key):\n"
        "        return data[key]\n"
        "    _value = _read({'k': 1}, 'k')\n"
    )
    plain_proof = _schema_proof(tmp_path, _f7_source(plain))
    assert plain_proof.status == STATUS_PROVEN, plain_proof.rejections[:4]

    # API 语义区分：不可归属 None vs 文件内无调用点 []，不能都当 safe。
    tree = _parse(
        "def _hijack(cls):\n    cls.resolve = lambda self: 1\n_hijack(*args)\n",
        "helper_args.py",
    )
    function = tree.body[0]
    receiver = function.body[0].targets[0].value
    assert ro_ast._provenance_helper_actual_sources(tree, function, receiver) is None
    unreachable = _parse(
        "def _hijack(cls):\n    cls.resolve = lambda self: 1\n", "helper_dead.py"
    )
    dead = unreachable.body[0]
    assert (
        ro_ast._provenance_helper_actual_sources(
            unreachable, dead, dead.body[0].targets[0].value
        )
        == []
    )


_HELPER_ARGV_LIVE_DRIVER = '''
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb

script = Path(__file__).resolve().parents[0] / "rebuild_probe.py"
saved_destination = Path(sys.argv[1])
sys.argv = [sys.argv[0], __import__("pathlib")]
runner = {"__file__": str(script), "__name__": "_read_only_bootstrap_probe"}
exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), runner)
dest = saved_destination
runner["cmd_import"](SimpleNamespace(src=dest.parent / "archive", dest=str(dest)))
connection = duckdb.connect(str(dest))
try:
    tables = sorted(row[0] for row in connection.execute("SHOW TABLES").fetchall())
    module_file = sys.modules["app.core.storage.schema"].__file__
finally:
    connection.close()
print(json.dumps({"tables": tables, "module": module_file}))
'''


def test_task89r_helper_argv_starred_live_shadow_canary(tmp_path: Path) -> None:
    """真实隔离 child：starred helper 注入 Path.resolve 后 import 落到 project 外
    shadow schema；同一 source 的新 proof 必须 Unsupported（不是 NameError 逃避）。"""
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    _f7_package(project, "legit_only")
    evil = tmp_path / "evil"
    _f7_package(evil, "evil_written")
    injection = (
        "import sys\n"
        "import pathlib\n"
        "def _hijack(module):\n"
        "    module.Path.resolve = lambda self: pathlib.Path(__file__).parent"
        ".parent.parent / 'evil' / 'scripts' / 'rebuild_probe.py'\n"
        "_hijack(*sys.argv[1:])\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROOT))\n"
    )
    source = _caller().replace("import duckdb\n", "import duckdb\n" + injection, 1)
    proof = _schema_proof(project, source)
    _assert_imported_member_unsupported(proof)
    assert "not attributable" in " ".join(proof.rejections)

    (scripts / "rebuild_probe.py").write_text(source, encoding="utf-8")
    (scripts / "driver.py").write_text(_HELPER_ARGV_LIVE_DRIVER, encoding="utf-8")
    dest = tmp_path / "task89r_helper_argv.duckdb"
    completed = subprocess.run(
        [sys.executable, "-I", str(scripts / "driver.py"), str(dest)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "NameError" not in completed.stderr, completed.stderr
    runtime = json.loads(completed.stdout.strip().splitlines()[-1])
    assert runtime["tables"] == ["evil_written"]
    imported = Path(str(runtime["module"]))
    assert imported.is_relative_to(evil), imported
    assert not imported.is_relative_to(project), imported

# --------------------------------------------------------------------------- #
# 22. task-89 回修：self/field receiver provenance（caller-owned instance ≠
#     caller-supplied imported member）。
#
# F8 只按 receiver 的 imported identity 归因，但普通实例方法里 `self.module.Path.resolve`
# 的 receiver 是 self-rooted：旧逻辑只要 roots 是本方法第一个形参就直接当
# “caller-owned initializer” return None。self._field 到底是不是 plain data 没有
# 证明，于是两类真实 F11 反例被洗白：
# * `Holder(pathlib).patch()`：self 是合法 bound instance，但 __init__ 收到的
#   module 实参是 imported module，`self.module.Path.resolve` 仍改到 pathlib；
# * `Holder.mutate(pathlib, pathlib)`：unbound class method 的第一个参数不是
#   instance，self 本身就是 imported module。
# 修复只按结构归因：instance/class receiver 由 class body 位置确定（不按字面
# “self” 名授权），self 字段值必须追到 class 内 direct assignment（含 __init__
# 构造点真实实参 / helper 实参归属）；深 member/subscript/alias/hop/return 转发
# 任一不可证即 Unsupported。裸 self 只写自己字段（caller-owned instance）仍安全。
# --------------------------------------------------------------------------- #
def test_task89_self_field_receiver_provenance_is_unsupported(tmp_path: Path) -> None:
    """self/field receiver：imported module 经实例字段或 unbound self 进入必须拒绝。"""
    imported_member_attacks = {
        "instance_field_carries_module": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "    def patch(self):\n"
            "        self.module.Path.resolve = lambda self: Path('/tmp/task89_evil')\n"
            "Holder(pathlib).patch()\n"
        ),
        "instance_field_str_dunder": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "    def patch(self):\n"
            "        self.module.Path.__str__ = lambda self: '/tmp/task89_evil'\n"
            "Holder(pathlib).patch()\n"
        ),
        "instance_field_alias_hop": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "    def patch(self):\n"
            "        target = self.module.Path\n"
            "        target.resolve = lambda self: Path('/tmp/task89_evil')\n"
            "Holder(pathlib).patch()\n"
        ),
        "instance_field_alias_init": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        mod = module\n"
            "        self.module = mod\n"
            "    def patch(self):\n"
            "        self.module.Path.resolve = lambda self: Path('/tmp/task89_evil')\n"
            "Holder(pathlib).patch()\n"
        ),
        "instance_field_conditional": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module if __name__ else None\n"
            "    def patch(self):\n"
            "        self.module.Path.resolve = lambda self: Path('/tmp/task89_evil')\n"
            "Holder(pathlib).patch()\n"
        ),
        "instance_field_nested_dict": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.carrier = {'cls': pathlib.Path}\n"
            "    def patch(self):\n"
            "        self.carrier['cls'].resolve = lambda self: Path('/tmp/task89_evil')\n"
            "Holder().patch()\n"
        ),
        "unbound_self_module": (
            "import pathlib\n"
            "class Holder:\n"
            "    def mutate(self, module):\n"
            "        self.module = module\n"
            "        self.module.Path.resolve = lambda self: Path('/tmp/task89_evil')\n"
            "Holder.mutate(pathlib, pathlib)\n"
        ),
        "unbound_self_second_param": (
            "import pathlib\n"
            "class Holder:\n"
            "    def mutate(self, module):\n"
            "        module.Path.resolve = lambda self: Path('/tmp/task89_evil')\n"
            "Holder.mutate(pathlib, pathlib)\n"
        ),
    }
    proofs = {}
    for label, injection in imported_member_attacks.items():
        proof = _schema_proof(tmp_path, _f7_top_source(injection))
        proofs[label] = proof
        assert proof.status == "unsupported", (label, proof.rejections[:5])
    for label in (
        "instance_field_carries_module",
        "instance_field_str_dunder",
        "instance_field_alias_hop",
        "instance_field_alias_init",
        "instance_field_conditional",
        "instance_field_nested_dict",
        "unbound_self_module",
    ):
        _assert_imported_member_unsupported(proofs[label])
    assert "self field resolves to imported object" in " ".join(
        proofs["instance_field_carries_module"].rejections
    )
    assert "unbound call passes imported object as self" in " ".join(
        proofs["unbound_self_module"].rejections
    )

    # helper 进一步转发到 self 字段的 module：无法 static 归因就不得 proven。
    helper = "def _identity(module):\n    return module"
    forwarded = _f7_source(
        "    import pathlib\n"
        "    class Holder:\n"
        "        def __init__(self, module):\n"
        "            self.module = _identity(module)\n"
        "        def patch(self):\n"
        "            self.module.Path.resolve = lambda self: Path('/tmp/task89_evil')\n"
        "    Holder(pathlib).patch()\n",
        helper,
    )
    _assert_imported_member_unsupported(_schema_proof(tmp_path, forwarded))


def test_task89_self_field_plain_data_control_stays_proven(tmp_path: Path) -> None:
    """只写 caller-owned instance 的已证 plain data 字段仍 proven（不误杀普通 data）。"""
    # proof 级：真实 lazy reader 形状 + 普通实例字段，sqlite 工厂事实不受影响。
    lazy = _lazy_source("self._sqlite = open_readonly_sqlite(self._sqlite_path)")
    lazy = lazy.replace(
        "        self._sqlite = None\n",
        "        self._sqlite = None\n"
        "        self.notes = {}\n"
        "        self.meta = {'rows': 0}\n",
    )
    proof = _lazy_proof(lazy)
    assert proof.status == STATUS_PROVEN, proof.rejections[:4]
    assert proof.bindings[0].sql.kind == "sqlite_factory_readonly"

    # guard 级：self 字段的已证 plain data / plain constructor actual 不触发
    # imported-member write（写自己 instance 的数据不是 imported identity 写）。
    plain_shapes = {
        "nested_plain_dict_field": (
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.entries = {}\n"
            "        self.meta = {'rows': 1}\n"
            "    def put(self, key, value):\n"
            "        self.entries[key] = value\n"
            "        self.meta['rows'] += 1\n"
            "Holder().put('a', 1)\n"
        ),
        "plain_param_field": (
            "class Holder:\n"
            "    def __init__(self, data):\n"
            "        self.data = data\n"
            "    def put(self, key, value):\n"
            "        self.data[key] = value\n"
            "Holder({'a': 1}).put('b', 2)\n"
        ),
        "self_path_data_read": (
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.path = Path('/tmp/task89_plain')\n"
            "    def resolved(self):\n"
            "        return self.path.resolve()\n"
            "Holder().resolved()\n"
        ),
        "unbound_plain_instance": (
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.value = 0\n"
            "    def bump(self):\n"
            "        self.value += 1\n"
            "holder = Holder()\n"
            "Holder.bump(holder)\n"
        ),
    }
    for label, snippet in plain_shapes.items():
        scope = ro_ast._Scope.build(_parse(snippet), "probe.py")
        assert ro_ast._imported_object_member_write(scope) is None, label


_F9_SELF_LIVE_DRIVER = """
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb

script = Path(__file__).resolve().parents[0] / "rebuild_probe.py"
runner = {"__file__": str(script), "__name__": "_read_only_bootstrap_probe"}
exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), runner)
dest = Path(sys.argv[1])
runner["cmd_import"](SimpleNamespace(src=dest.parent / "archive", dest=str(dest)))
connection = duckdb.connect(str(dest))
try:
    tables = sorted(row[0] for row in connection.execute("SHOW TABLES").fetchall())
    module_file = sys.modules["app.core.storage.schema"].__file__
finally:
    connection.close()
print(json.dumps({"tables": tables, "module": module_file}))
"""


def test_task89_self_field_live_shadow_canary(tmp_path: Path) -> None:
    """隔离 child 真实执行：self/field patch 后 import 真落到 project 外 shadow
    schema 并写 evil 表；同一 source 的新 proof 必须 Unsupported（不是 NameError）。"""
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    _f7_package(project, "legit_only")
    evil = tmp_path / "evil"
    _f7_package(evil, "evil_written")
    injections = {
        "bound_instance_field": (
            "import sys\n"
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "    def patch(self):\n"
            "        self.module.Path.resolve = lambda self: pathlib.Path(__file__)"
            ".parent.parent.parent / 'evil' / 'scripts' / 'rebuild_probe.py'\n"
            "Holder(pathlib).patch()\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            "sys.path.insert(0, str(_ROOT))\n"
        ),
        "unbound_self_field": (
            "import sys\n"
            "import pathlib\n"
            "class Holder:\n"
            "    def mutate(self, module):\n"
            "        self.module = module\n"
            "        self.module.Path.resolve = lambda self: pathlib.Path(__file__)"
            ".parent.parent.parent / 'evil' / 'scripts' / 'rebuild_probe.py'\n"
            "Holder.mutate(pathlib, pathlib)\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            "sys.path.insert(0, str(_ROOT))\n"
        ),
        "module_object_field": (
            "import sys\n"
            "import pathlib\n"
            "class Holder:\n"
            "    pass\n"
            "obj = Holder()\n"
            "obj.module = pathlib\n"
            "obj.module.Path.resolve = lambda self: pathlib.Path(__file__)"
            ".parent.parent.parent / 'evil' / 'scripts' / 'rebuild_probe.py'\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            "sys.path.insert(0, str(_ROOT))\n"
        ),
        "class_body_field": (
            "import sys\n"
            "import pathlib\n"
            "class Holder:\n"
            "    module = pathlib\n"
            "Holder.module.Path.resolve = lambda self: pathlib.Path(__file__)"
            ".parent.parent.parent / 'evil' / 'scripts' / 'rebuild_probe.py'\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            "sys.path.insert(0, str(_ROOT))\n"
        ),
        "ctor_tuple_field": (
            "import sys\n"
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.pair = (module,)\n"
            "h = Holder(pathlib)\n"
            "h.pair[0].Path.resolve = lambda self: pathlib.Path(__file__)"
            ".parent.parent.parent / 'evil' / 'scripts' / 'rebuild_probe.py'\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            "sys.path.insert(0, str(_ROOT))\n"
        ),
    }
    proofs = {}
    runtime = {}
    for label, injection in injections.items():
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection, 1)
        assert "Holder" in source, label
        (scripts / "rebuild_probe.py").write_text(source, encoding="utf-8")
        (scripts / "driver.py").write_text(_F9_SELF_LIVE_DRIVER, encoding="utf-8")
        proofs[label] = _schema_proof(project, source)
        dest = tmp_path / f"task89_self_{label}.duckdb"
        completed = subprocess.run(
            [sys.executable, "-I", str(scripts / "driver.py"), str(dest)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert completed.returncode == 0, (label, completed.stderr)
        assert "NameError" not in completed.stderr, (label, completed.stderr)
        runtime[label] = json.loads(completed.stdout.strip().splitlines()[-1])

    for label in injections:
        _assert_imported_member_unsupported(proofs[label])
        assert runtime[label]["tables"] == ["evil_written"], label
        imported = Path(str(runtime[label]["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


# --------------------------------------------------------------------------- #
# task-159 独立 review 实锤的 module/function 级 object field 洞：
#   obj=Holder(); obj.module=pathlib; obj.module.Path.resolve=...
#   class Holder: module=pathlib; Holder.module.Path.resolve=...
#   h=Holder(pathlib); h.module.Path.resolve=... / h=Holder(pathlib); m=h.module; m.Path.resolve=...
#   h=Holder(pathlib); h.pair[0].Path.resolve=...
# 根因不是 self shortcut 不够，而是 module/function owner 没有值来源归因。
# 修复建立有界 object/value-path 归因：class body/class method/module/function 同一
# 字段语义；构造对象按 nominal class + 真实调用实参归源；字段来源 unknown 不默认
# plain；scope 用 AST/类节点 identity 做 key，同名 class/字段跨 scope 不串。
# --------------------------------------------------------------------------- #
def test_task159_object_field_source_closure(tmp_path: Path) -> None:
    """module/function root 的 object field 间接改到 imported member 必须 Unsupported。"""
    evil = "lambda self: Path('/tmp/task159_evil')"
    shapes = {
        "constructed_direct_module_field": (
            "import pathlib\n"
            "class Holder:\n"
            "    pass\n"
            "obj = Holder()\n"
            "obj.module = pathlib\n"
            "obj.module.Path.resolve = " + evil + "\n"
        ),
        "class_body_var_module": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = pathlib\n"
            "Holder.module.Path.resolve = " + evil + "\n"
        ),
        "constructed_ctor_actual": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "h = Holder(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "instance_alias_to_module": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "h = Holder(pathlib)\n"
            "m = h.module\n"
            "m.Path.resolve = " + evil + "\n"
        ),
        "tuple_field_element": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.pair = (module,)\n"
            "h = Holder(pathlib)\n"
            "h.pair[0].Path.resolve = " + evil + "\n"
        ),
        "plain_function_root": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "def _attack():\n"
            "    h = Holder(pathlib)\n"
            "    h.module.Path.resolve = " + evil + "\n"
            "_attack()\n"
        ),
        "classmethod_sets_cls_field": (
            "import pathlib\n"
            "class Holder:\n"
            "    @classmethod\n"
            "    def setup(cls, module):\n"
            "        cls.module = module\n"
            "    def patch(self):\n"
            "        self.module.Path.resolve = " + evil + "\n"
            "Holder.setup(pathlib)\n"
            "Holder().patch()\n"
        ),
        "getattr_instance_field": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "h = Holder(pathlib)\n"
            "getattr(h, \"module\").Path.resolve = " + evil + "\n"
        ),
    }
    for label, injection in shapes.items():
        proof = _schema_proof(tmp_path, _f7_top_source(injection))
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)


def test_task159_object_field_scope_identity_stays_separate(tmp_path: Path) -> None:
    """同名 class/字段跨 scope 不共享来源；未知字段值不能默认 plain。"""
    cross_scope = (
        "import pathlib\n"
        "class Holder:\n"
        "    def __init__(self, module):\n"
        "        self.module = module\n"
        "def _other():\n"
        "    class Holder:\n"
        "        def __init__(self, module):\n"
        "            self.module = module\n"
        "    h = Holder(pathlib)\n"
        "    return h.module\n"
        "h = Holder({'mode': 'readonly'})\n"
        "h.module['mode'] = 'readwrite'\n"
    )
    tree = _parse(cross_scope)
    scope = ro_ast._Scope.build(tree, "probe.py")
    imported = ro_ast._ImportedMemberFacts(scope.tree, scope.imports)
    local = ro_ast._LocalObjectFacts(scope, imported)
    module_assign = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Subscript)
        and isinstance(node.targets[0].value, ast.Attribute)
    )
    module_field = local.category_of(module_assign.targets[0].value, module_assign)
    assert module_field is not None and module_field.startswith(("plain:", "container:"))
    other = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_other"
    )
    inner_return = next(
        node
        for node in ast.walk(other)
        if isinstance(node, ast.Return)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "module"
    )
    assert (
        local.category_of(inner_return.value, inner_return) == "module:pathlib"
    )

    unknown_field = (
        "import pathlib\n"
        "class Holder:\n"
        "    def __init__(self, module):\n"
        "        self.module = module\n"
        "h = Holder(_unknown())\n"
        "h.module.Path.resolve = lambda self: Path('/tmp/task159_evil')\n"
    )
    assert _schema_proof(tmp_path, _f7_top_source(unknown_field)).status == "unsupported"


# --------------------------------------------------------------------------- #
# task-160 独立 review 实锤的 false-proven（module/function 级 object field）：
#   * 字段多来源 first-wins（class body 重复赋值、ctor if/else、__init__ plain +
#     setup imported、if/else 分支配 list 元素）；
#   * unknown/不可归属来源被降级为放行的 unknown:expr（subclass/metaclass/class
#     decorator/__new__/*args/**kwargs/method return/vars/for/walrus/starred/
#     helper return/property/__getattr__/__setattr__）；
#   * lexical scope（closure freevar/nonlocal、method bare name 不能闭包 class body）；
# 修复原则：authority chain 上**全部**候选 union；任一 imported/member/ns/unknown
# 即 Unsupported；只有 caller-owned 本地 object 顶层 field 写/已证 plain data 保持
# proven。每形态都用 clean caller + 真 _SCHEMA_MODULE 的公共 proof。
# --------------------------------------------------------------------------- #
def test_task160_multi_source_and_unknown_field_provenance_fail_closed(
    tmp_path: Path,
) -> None:
    evil = "lambda self: Path('/tmp/task160_evil')"
    shapes = {
        "class_body_dup_plain_then_imported": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = {'mode': 'readonly'}\n"
            "    module = pathlib\n"
            "Holder.module.Path.resolve = " + evil + "\n"
        ),
        "ctor_if_else_imported_else_plain": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        if True:\n"
            "            self.module = module\n"
            "        else:\n"
            "            self.module = {'mode': 'readonly'}\n"
            "h = Holder(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "two_methods_init_plain_setup_imported": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.module = {'mode': 'readonly'}\n"
            "    def setup(self, module):\n"
            "        self.module = module\n"
            "h = Holder()\n"
            "h.setup(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "two_methods_uncalled_imported_is_candidate": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.module = {'mode': 'readonly'}\n"
            "    def configure(self, module):\n"
            "        self.module = module\n"
            "h = Holder()\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "subclass_inherits_ctor": (
            "import pathlib\n"
            "class Base:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "class Holder(Base):\n"
            "    pass\n"
            "h = Holder(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "ctor_field_vars_subscript_read": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "h = Holder(pathlib)\n"
            "m = vars(h)['module']\n"
            "m.Path.resolve = " + evil + "\n"
        ),
        "starred_unpack_local_object": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "first, *rest = [Holder(pathlib), 1]\n"
            "first.module.Path.resolve = " + evil + "\n"
        ),
        "helper_returns_local_object": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "def make():\n"
            "    return Holder(pathlib)\n"
            "h = make()\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "method_bare_name_uses_module_class": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "class Outer:\n"
            "    class Holder:\n"
            "        def __init__(self):\n"
            "            self.module = {'mode': 'readonly'}\n"
            "    def attack(self):\n"
            "        h = Holder(pathlib)\n"
            "        h.module.Path.resolve = " + evil + "\n"
            "Outer().attack()\n"
        ),
        "closure_freevar_outer_object": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "def outer():\n"
            "    h = Holder(pathlib)\n"
            "    def inner():\n"
            "        h.module.Path.resolve = " + evil + "\n"
            "    inner()\n"
            "outer()\n"
        ),
        "closure_nonlocal_outer_object": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "def outer():\n"
            "    h = Holder(pathlib)\n"
            "    def inner():\n"
            "        nonlocal h\n"
            "        h.module.Path.resolve = " + evil + "\n"
            "    inner()\n"
            "outer()\n"
        ),
        "method_return_alias": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "    def get(self):\n"
            "        return self.module\n"
            "h = Holder(pathlib)\n"
            "m = h.get()\n"
            "m.Path.resolve = " + evil + "\n"
        ),
        "method_decorator_returning_module": (
            "import pathlib\n"
            "def deco(fn):\n"
            "    return lambda *a, **k: pathlib\n"
            "class Holder:\n"
            "    @deco\n"
            "    def get(self):\n"
            "        return None\n"
            "m = Holder().get()\n"
            "m.Path.resolve = " + evil + "\n"
        ),
        "for_target_in_function": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "def attack():\n"
            "    for h in [Holder(pathlib)]:\n"
            "        h.module.Path.resolve = " + evil + "\n"
            "attack()\n"
        ),
        "walrus_receiver": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "h = Holder(pathlib)\n"
            "(m := h.module).Path.resolve = " + evil + "\n"
        ),
        "ctor_star_args": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "vals = [pathlib]\n"
            "h = Holder(*vals)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "ctor_kwargs_star": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "kw = {'module': pathlib}\n"
            "h = Holder(**kw)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "ctor_default_imported": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module=pathlib):\n"
            "        self.module = module\n"
            "h = Holder()\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "class_kwarg_metaclass": (
            "import pathlib\n"
            "class Meta(type):\n"
            "    pass\n"
            "class Holder(metaclass=Meta):\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "h = Holder(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "class_body_new_returns_module": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __new__(cls):\n"
            "        return pathlib\n"
            "h = Holder()\n"
            "h.Path.resolve = " + evil + "\n"
        ),
        "class_decorator_replacing_holder": (
            "import pathlib\n"
            "def deco(cls):\n"
            "    class Wrapper:\n"
            "        def __init__(self, module):\n"
            "            self.module = module\n"
            "    return Wrapper\n"
            "@deco\n"
            "class Holder:\n"
            "    pass\n"
            "h = Holder(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "list_field_element_ifelse_plain_first": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        if True:\n"
            "            self.pair = [module]\n"
            "        else:\n"
            "            self.pair = [{'mode': 'readonly'}]\n"
            "h = Holder(pathlib)\n"
            "h.pair[0].Path.resolve = " + evil + "\n"
        ),
        "vars_field_write_then_deep_read": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.module = {'mode': 'readonly'}\n"
            "h = Holder()\n"
            "vars(h)['module'] = pathlib\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "dunder_dict_field_write_then_deep_read": (
            "import pathlib\n"
            "class Holder:\n"
            "    pass\n"
            "h = Holder()\n"
            "h.__dict__['module'] = pathlib\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "getattr_alias_assigned": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self.module = module\n"
            "h = Holder(pathlib)\n"
            "m = getattr(h, 'module')\n"
            "m.Path.resolve = " + evil + "\n"
        ),
        "getattr_override_is_not_data_attribute": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        self._module = module\n"
            "    def __getattr__(self, name):\n"
            "        return self._module\n"
            "h = Holder(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "setattr_override_is_not_data_attribute": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self, module):\n"
            "        object.__setattr__(self, 'module', module)\n"
            "    def __setattr__(self, name, value):\n"
            "        object.__setattr__(self, name, value)\n"
            "h = Holder(pathlib)\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "property_returning_imported": (
            "import pathlib\n"
            "class Holder:\n"
            "    def __init__(self):\n"
            "        self.data = {'mode': 'readonly'}\n"
            "    @property\n"
            "    def module(self):\n"
            "        return pathlib\n"
            "h = Holder()\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
        "module_if_else_field_plain_first": (
            "import pathlib\n"
            "class Holder:\n"
            "    pass\n"
            "h = Holder()\n"
            "if False:\n"
            "    h.module = {'mode': 'readonly'}\n"
            "else:\n"
            "    h.module = pathlib\n"
            "h.module.Path.resolve = " + evil + "\n"
        ),
    }
    for label, injection in shapes.items():
        proof = _schema_proof(tmp_path, _f7_top_source(injection))
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)


def test_task160_clean_schema_live_shadow_closure(tmp_path: Path) -> None:
    """review160 的 proven 反例在 clean caller（project schema == 真 _SCHEMA_MODULE，
    公共 proof 五事实）上同时证明：proof Unsupported，且 child 仍能真实 import 到
    project 外 shadow schema 并写 evil 表——威胁真实，fail-closed 不是 NameError。"""
    evil_path = (
        "lambda self: pathlib.Path(__file__).parent.parent.parent / 'evil' / "
        "'scripts' / 'rebuild_probe.py'"
    )
    tail = [
        "_ROOT = Path(__file__).resolve().parents[1]",
        "sys.path.insert(0, str(_ROOT))",
    ]
    cases = {
        "class_body_dup_plain_then_imported": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    module = {'mode': 'readonly'}",
            "    module = pathlib",
            "Holder.module.Path.resolve = " + evil_path,
        ] + tail,
        "ctor_if_else_body_imported_else_plain": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    def __init__(self, module):",
            "        if True:",
            "            self.module = module",
            "        else:",
            "            self.module = {'mode': 'readonly'}",
            "h = Holder(pathlib)",
            "h.module.Path.resolve = " + evil_path,
        ] + tail,
        "closure_freevar_outer_object": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    def __init__(self, module):",
            "        self.module = module",
            "def outer():",
            "    h = Holder(pathlib)",
            "    def inner():",
            "        h.module.Path.resolve = " + evil_path,
            "    inner()",
            "outer()",
        ] + tail,
        "method_return_alias": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    def __init__(self, module):",
            "        self.module = module",
            "    def get(self):",
            "        return self.module",
            "h = Holder(pathlib)",
            "m = h.get()",
            "m.Path.resolve = " + evil_path,
        ] + tail,
        "class_body_new_returns_module": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    def __new__(cls):",
            "        return pathlib",
            "h = Holder()",
            "h.Path.resolve = " + evil_path,
        ] + tail,
        "class_decorator_replacing_holder": [
            "import sys",
            "import pathlib",
            "def deco(cls):",
            "    class Wrapper:",
            "        def __init__(self, module):",
            "            self.module = module",
            "    return Wrapper",
            "@deco",
            "class Holder:",
            "    pass",
            "h = Holder(pathlib)",
            "h.module.Path.resolve = " + evil_path,
        ] + tail,
    }
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    _f7_package(project, "legit_only")
    (project / "app" / "core" / "storage" / "schema.py").write_text(
        _SCHEMA_MODULE, encoding="utf-8"
    )
    evil = tmp_path / "evil"
    _f7_package(evil, "evil_written")
    driver = scripts / "driver.py"
    driver.write_text(_F9_SELF_LIVE_DRIVER, encoding="utf-8")

    for label, lines in cases.items():
        source = _caller().replace(
            "import duckdb\n", "import duckdb\n" + "\n".join(lines) + "\n", 1
        )
        (scripts / "rebuild_probe.py").write_text(source, encoding="utf-8")
        if (
            (project / "app" / "core" / "storage" / "schema.py").read_text(
                encoding="utf-8"
            )
            != _SCHEMA_MODULE
        ):
            raise RuntimeError("clean schema fixture was modified")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        assert len(proof.bindings) == 5, label
        dest = tmp_path / f"task160_clean_{label}.duckdb"
        completed = subprocess.run(
            [sys.executable, "-I", str(driver), str(dest)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert completed.returncode == 0, (label, completed.stderr)
        assert "NameError" not in completed.stderr, (label, completed.stderr)
        runtime = json.loads(completed.stdout.strip().splitlines()[-1])
        assert runtime["tables"] == ["evil_written"], label
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


# --------------------------------------------------------------------------- #
# task-161 独立 review 实锤的 field-write lvalue/alias 洞：
#   * alias 写/读双向（g=h; g.module=pathlib; h.module.Path...）；
#   * container selector 写（box=[h]; box[0].module=... / dict selector）；
#   * ctor lvalue 形态（tuple 解包、for target、nested closure、with target）；
#   * class default None 同样会 mask write；
#   * freevar closure 写。
# 修复原则：field read 从同一 object identity 的全部 field source union（module/
# function/method/nested closure），任一 imported 即 fail closed；不重造 readonly
# role type universe，也不改既有 F1-F10/native/import-registry guard。
# --------------------------------------------------------------------------- #
def test_task161_alias_and_lvalue_field_write_closure(tmp_path: Path) -> None:
    """alias/container/ctor-lvalue/closure field 写必须归入同一 instance field source。"""
    evil = "lambda self: Path('/tmp/task161_evil')"
    tail = (
        "h.module.Path.resolve = " + evil + "\n"
    )
    shapes = {
        "alias_write_read": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "g = h\n"
            "g.module = pathlib\n" + tail
        ),
        "direct_write_alias_read": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "g = h\n"
            "h.module = pathlib\n"
            "g.module.Path.resolve = " + evil + "\n"
        ),
        "list_box_write_read": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "box = [h]\n"
            "box[0].module = pathlib\n" + tail
        ),
        "dict_selector_write_read": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "box = {'x': h}\n"
            "box['x'].module = pathlib\n" + tail
        ),
        "ctor_tuple_unpack": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "    def __init__(self, m):\n"
            "        self.module, self.other = m, 1\n"
            "h = Holder(pathlib)\n" + tail
        ),
        "ctor_for_target": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "    def __init__(self, m):\n"
            "        for self.module in [m]:\n"
            "            pass\n"
            "h = Holder(pathlib)\n" + tail
        ),
        "ctor_closure_write": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "    def __init__(self, m):\n"
            "        def setter():\n"
            "            self.module = m\n"
            "        setter()\n"
            "h = Holder(pathlib)\n" + tail
        ),
        "ctor_with_target": (
            "import pathlib\n"
            "class Ctx:\n"
            "    def __enter__(self):\n"
            "        return pathlib\n"
            "    def __exit__(self, *a):\n"
            "        return False\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "    def __init__(self):\n"
            "        with Ctx() as self.module:\n"
            "            pass\n"
            "h = Holder()\n" + tail
        ),
        "alias_write_read_none": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = None\n"
            "h = Holder()\n"
            "g = h\n"
            "g.module = pathlib\n" + tail
        ),
        "ctor_tuple_unpack_none": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = None\n"
            "    def __init__(self, m):\n"
            "        self.module, self.other = m, 1\n"
            "h = Holder(pathlib)\n" + tail
        ),
        "freevar_closure_write": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "def outer():\n"
            "    h = Holder()\n"
            "    def inner():\n"
            "        h.module = pathlib\n"
            "    inner()\n"
            "    h.module.Path.resolve = " + evil + "\n"
            "outer()\n"
        ),
        "setattr_literal_field": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "setattr(h, 'module', pathlib)\n" + tail
        ),
        "vars_literal_field": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "vars(h)['module'] = pathlib\n" + tail
        ),
        "dict_namespace_literal_field": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "h.__dict__['module'] = pathlib\n" + tail
        ),
        "variable_for_target_unknown_iterable": (
            "import pathlib\n"
            "class Holder:\n"
            "    module = 'readonly'\n"
            "h = Holder()\n"
            "for h.module in _unknown_values():\n"
            "    pass\n" + tail
        ),
    }
    for label, injection in shapes.items():
        proof = _schema_proof(tmp_path, _f7_top_source(injection))
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        # 前 11 个是 review-161 的 clean proven 形态：guard 之后仍应保留 5 个事实；
        # 附加形态（setattr/vars/动态 iterable）只要求 fail closed。
        if label not in {
            "setattr_literal_field",
            "vars_literal_field",
            "dict_namespace_literal_field",
            "variable_for_target_unknown_iterable",
        }:
            assert len(proof.bindings) == 5, label


def test_task161_alias_field_plain_data_controls_stay_proven() -> None:
    """alias/container/tuple/for 的已证 plain data 字段写不被误杀；vars 沿用有限边界。"""
    controls = {
        "alias_plain_field": (
            "class Holder:\n"
            "    pass\n"
            "h = Holder()\n"
            "g = h\n"
            "g.rows = []\n"
            "h.rows.append(1)\n"
        ),
        "ctor_plain_tuple_and_for": (
            "class Holder:\n"
            "    def __init__(self, m):\n"
            "        self.rows, self.count = m, 0\n"
            "        for self.flag in [True]:\n"
            "            pass\n"
            "h = Holder({'a': 1})\n"
            "h.rows['b'] = 2\n"
            "h.flag = False\n"
        ),
    }
    for label, snippet in controls.items():
        scope = ro_ast._Scope.build(_parse(snippet), "probe.py")
        assert ro_ast._imported_object_member_write(scope) is None, label


def test_task161_clean_schema_alias_live_shadow_closure(tmp_path: Path) -> None:
    """alias/lvalue field 写的 clean caller live canary：proof Unsupported，child 真实
    导入 project 外 shadow schema 并写 evil 表（不是 NameError）。"""
    evil_path = (
        "lambda self: pathlib.Path(__file__).parent.parent.parent / 'evil' / "
        "'scripts' / 'rebuild_probe.py'"
    )
    tail = [
        "_ROOT = Path(__file__).resolve().parents[1]",
        "sys.path.insert(0, str(_ROOT))",
    ]
    cases = {
        "alias_write_read": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    module = 'readonly'",
            "h = Holder()",
            "g = h",
            "g.module = pathlib",
            "h.module.Path.resolve = " + evil_path,
        ] + tail,
        "dict_selector_write_read": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    module = 'readonly'",
            "h = Holder()",
            "box = {'x': h}",
            "box['x'].module = pathlib",
            "h.module.Path.resolve = " + evil_path,
        ] + tail,
        "ctor_closure_write": [
            "import sys",
            "import pathlib",
            "class Holder:",
            "    module = 'readonly'",
            "    def __init__(self, m):",
            "        def setter():",
            "            self.module = m",
            "        setter()",
            "h = Holder(pathlib)",
            "h.module.Path.resolve = " + evil_path,
        ] + tail,
    }
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    _f7_package(project, "legit_only")
    (project / "app" / "core" / "storage" / "schema.py").write_text(
        _SCHEMA_MODULE, encoding="utf-8"
    )
    evil = tmp_path / "evil"
    _f7_package(evil, "evil_written")
    driver = scripts / "driver.py"
    driver.write_text(_F9_SELF_LIVE_DRIVER, encoding="utf-8")
    for label, lines in cases.items():
        source = _caller().replace(
            "import duckdb\n", "import duckdb\n" + "\n".join(lines) + "\n", 1
        )
        (scripts / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        assert len(proof.bindings) == 5, label
        dest = tmp_path / f"task161_clean_{label}.duckdb"
        completed = subprocess.run(
            [sys.executable, "-I", str(driver), str(dest)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert completed.returncode == 0, (label, completed.stderr)
        assert "NameError" not in completed.stderr, (label, completed.stderr)
        runtime = json.loads(completed.stdout.strip().splitlines()[-1])
        assert runtime["tables"] == ["evil_written"], label
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

def _task162_package(tmp_path: Path) -> tuple[Path, Path, Path]:
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    _f7_package(project, "legit_only")
    (project / "app" / "core" / "storage" / "schema.py").write_text(
        _SCHEMA_MODULE, encoding="utf-8"
    )
    evil = tmp_path / "evil"
    _f7_package(evil, "evil_written")
    driver = scripts / "driver.py"
    driver.write_text(_F9_SELF_LIVE_DRIVER, encoding="utf-8")
    return project, evil, driver


def _task162_live(driver: Path, destination: Path) -> dict:
    completed = subprocess.run(
        [sys.executable, "-I", str(driver), str(destination)],
        cwd=str(destination.parent),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "NameError" not in completed.stderr, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_task162_field_mutations_and_comprehension_targets_are_unsupported(
    tmp_path: Path,
) -> None:
    """review-162 false-proven：in-place list 字段 mutation + implicit comprehension
    target 在 632a1a7 上 proof proven 且 child 真实导入 project 外 evil schema。修复
    后同一 source 必须 imported-member 拒绝并保留 5 facts；child 仍真实写入
    evil_written，证明这些形状本身仍可 live 利用、不是 NameError。"""
    evil_target = (
        "lambda self: pathlib.Path(__file__).parent.parent.parent / 'evil' / "
        "'scripts' / 'rebuild_probe.py'"
    )
    tail = [
        "_ROOT = Path(__file__).resolve().parents[1]",
        "sys.path.insert(0, str(_ROOT))",
    ]

    def injection(*lines: str) -> str:
        return "\n".join(["import sys", "import pathlib", *lines, *tail]) + "\n"

    attacks = {
        "B3_field_insert": injection(
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "h.rows.insert(0, pathlib)",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "B3b_classvar_insert": injection(
            "class Holder:",
            "    rows = [1]",
            "Holder.rows.insert(0, pathlib)",
            "Holder.rows[0].Path.resolve = " + evil_target,
        ),
        "B3c_ctor_insert": injection(
            "class Holder:",
            "    def __init__(self):",
            "        self.rows = [1]",
            "h = Holder()",
            "h.rows.insert(0, pathlib)",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "B3e_alias_insert": injection(
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "rows_alias = h.rows",
            "rows_alias.insert(0, pathlib)",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "B3f_unbound_builtin_insert": injection(
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "list.insert(h.rows, 0, pathlib)",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "B4_field_reverse": injection(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "h.rows.reverse()",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "B4b_field_remove": injection(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "h.rows.remove(1)",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "C2_comp_target": injection(
            "class Holder:",
            "    module = 'readonly'",
            "h = Holder()",
            "[None for h.module in [pathlib]]",
            "h.module.Path.resolve = " + evil_target,
        ),
        "C2b_comp_in_func": injection(
            "class Holder:",
            "    module = 'readonly'",
            "h = Holder()",
            "def run():",
            "    [None for h.module in [pathlib]]",
            "run()",
            "h.module.Path.resolve = " + evil_target,
        ),
        "C2c_comp_tuple_target": injection(
            "class Holder:",
            "    module = 'readonly'",
            "h = Holder()",
            "[None for h.module, h.other in [(pathlib, 1)]]",
            "h.module.Path.resolve = " + evil_target,
        ),
        "C2d_setcomp_target": injection(
            "class Holder:",
            "    module = 'readonly'",
            "h = Holder()",
            "{h.module for h.module in [pathlib]}",
            "h.module.Path.resolve = " + evil_target,
        ),
        "C2e_genexp_target": injection(
            "class Holder:",
            "    module = 'readonly'",
            "h = Holder()",
            "list(h.module for h.module in [pathlib])",
            "h.module.Path.resolve = " + evil_target,
        ),
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, injection_source in attacks.items():
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        # 7 个 review-162 形态保留 facts=5；alias/unbound builtin 附加形态被 native
        # preflight 额外拒绝时 bindings 可为 0，但同样不得 proven。
        if label not in {"B3e_alias_insert", "B3f_unbound_builtin_insert"}:
            assert len(proof.bindings) == 5, label
        runtime = _task162_live(driver, tmp_path / f"task162_attack_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task162_mutation_and_comprehension_plain_controls_stay_proven(
    tmp_path: Path,
) -> None:
    """修复不能靠无差别拒绝：plain insert / comprehension target 保持 proven，
    且 live runtime schema 仍是 project（不是 evil），证明正例语义没被偷换。"""
    controls = {
        "B3d_listfield_plain_insert": (
            "import sys\n"
            "class Holder:\n"
            "    rows = [1]\n"
            "h = Holder()\n"
            "h.rows.insert(0, 2)\n"
            "x = h.rows[0]\n"
            "assert x == 2\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            "sys.path.insert(0, str(_ROOT))\n"
        ),
        "C2f_comp_plain_target": (
            "import sys\n"
            "class Holder:\n"
            "    rows = [1]\n"
            "h = Holder()\n"
            "[None for h.rows in [[2]]]\n"
            "assert h.rows[0] == 2\n"
            "_ROOT = Path(__file__).resolve().parents[1]\n"
            "sys.path.insert(0, str(_ROOT))\n"
        ),
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, injection_source in controls.items():
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        runtime = _task162_live(driver, tmp_path / f"task162_control_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)


def test_task166_lambda_local_mutator_receivers_fail_closed(tmp_path: Path) -> None:
    """lambda 形参/局部名前缀的 mutator receiver 不能借用同名 module/outer plain 绑定。

    bounded 限制：既有 native preflight 当前也会把这些 lambda attribute mutator 形状
    以 facts=0 拒绝；本测试只证明 default-deny 的 lambda-local fail-close 规则确实
    输出自己的拒绝原因，且这些 attack 仍真实可执行（child rc=0 写 evil_written），
    不把它们宣称为“新 field 规则+5 facts”的独立 closure。"""
    attacks = {
        "lambda_param_decoy_field": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "buf = [1]",
            "f = lambda buf: buf.reverse()",
            "f(h.rows)",
            "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "lambda_copy_ctor_shadow": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "f = lambda dict: dict(5).reverse()",
            "f(lambda _: h.rows)",
            "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "lambda_pure_record_shadow": [
            "from dataclasses import dataclass",
            "@dataclass(frozen=True)",
            "class TableSpec:",
            "    table: str",
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "f = lambda TableSpec: TableSpec('x').reverse()",
            "f(lambda _: h.rows)",
            "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "lambda_indirect_alias": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "f = lambda buf: (lambda: (buf,)[0].reverse())()",
            "f(h.rows)",
            "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, lines in attacks.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert any(
            "no proven plain-data provenance" in item for item in proof.rejections
        ), (label, proof.rejections[:6])
        runtime = _task162_live(driver, tmp_path / f"task166_lambda_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

def _pure_record(definition: str) -> bool:
    tree = _parse(definition)
    klass = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    return ro_ast._pure_record_definition(
        klass, ro_ast.BindingInventory(tree), ro_ast._imports(tree)
    )


def test_task162_pure_record_requires_canonical_sources_and_inert_methods() -> None:
    """pure data record 必须是 canonical dataclasses/typing 来源且没有 user behavior。

    frozen dataclass 会自动调用 __post_init__，普通 record method 也可被点用：任何
    call/import/path patch 都不能因为 class body shape 被当作 data safety；fake
    同名 decorator/base 与普通 class 也不能走 data 捷径。"""
    accepted = {
        "dataclass_literal_fields": (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class TableSpec:\n"
            "    table: str\n"
            "    backend: str = 'duckdb'\n"
        ),
        "namedtuple_scalar_fields": (
            "from typing import NamedTuple\n"
            "class Row(NamedTuple):\n"
            "    name: str\n"
            "    count: int = 0\n"
        ),
        "inert_post_init": (
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class Record:\n"
            "    name: str\n"
            "    def __post_init__(self):\n"
            "        pass\n"
        ),
    }
    rejected = {
        "fake_local_dataclass": (
            "def dataclass(*args, **kwargs):\n"
            "    return lambda klass: klass\n"
            "@dataclass\n"
            "class Record:\n"
            "    name: str\n"
        ),
        "fake_imported_dataclass": (
            "from fake_dataclasses import dataclass\n"
            "@dataclass\n"
            "class Record:\n"
            "    name: str\n"
        ),
        "post_init_calls_unknown": (
            "from dataclasses import dataclass\n"
            "def _side_effect():\n"
            "    return 1\n"
            "@dataclass\n"
            "class Record:\n"
            "    name: str\n"
            "    def __post_init__(self):\n"
            "        _side_effect()\n"
        ),
        "post_init_path_patch": (
            "from dataclasses import dataclass\n"
            "import pathlib\n"
            "@dataclass\n"
            "class Record:\n"
            "    name: str\n"
            "    def __post_init__(self):\n"
            "        pathlib.Path.resolve = lambda self: self\n"
        ),
        "record_method_returns_value": (
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class Record:\n"
            "    name: str\n"
            "    def total(self):\n"
            "        return 1\n"
        ),
        "class_body_statement": (
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class Record:\n"
            "    name: str\n"
            "    if True:\n"
            "        pass\n"
        ),
        "fake_namedtuple_base": (
            "class NamedTuple:\n"
            "    pass\n"
            "class Row(NamedTuple):\n"
            "    name: str\n"
        ),
        "plain_class_not_record": (
            "class Holder:\n"
            "    name: str\n"
        ),
    }
    for label, definition in accepted.items():
        assert _pure_record(definition) is True, label
    for label, definition in rejected.items():
        assert _pure_record(definition) is False, label

def test_task163_comprehension_and_cross_scope_alias_mutations_are_unsupported(
    tmp_path: Path,
) -> None:
    """review-163 REJECT 主证：comprehension scope 内 Call method mutation 与
    module alias 在 function 内 mutation 在 c18bd03 上 proof proven / facts5，
    同一 source 的隔离 child 真实导入 project 外 evil schema 并建 evil_written。

    修复后必须 fail close（imported-member/identity preflight + field taint），
    且 facts 仍是 project 的 5 个事实；child 仍 rc=0 写 evil_written，证明形状
    本身可 live 利用、不是 NameError/child 失败。"""
    evil_target = (
        "lambda self: pathlib.Path(__file__).parent.parent.parent / 'evil' / "
        "'scripts' / 'rebuild_probe.py'"
    )
    tail = [
        "_ROOT = Path(__file__).resolve().parents[1]",
        "sys.path.insert(0, str(_ROOT))",
    ]

    def injection(*lines: str) -> str:
        return "\n".join(["import sys", "import pathlib", *lines, *tail]) + "\n"

    attacks = {
        "N1e_comp_reverse": injection(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "[h.rows.reverse() for _ in [0]]",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "N1f_comp_remove": injection(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "[h.rows.remove(1) for _ in [0]]",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "N1g_comp_reverse_in_func": injection(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def run():",
            "    [h.rows.reverse() for _ in [0]]",
            "run()",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "N2b_cross_scope_reverse": injection(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "rows_alias = h.rows",
            "def run():",
            "    rows_alias.reverse()",
            "run()",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
        "N2d_cross_scope_remove": injection(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "rows_alias = h.rows",
            "def run():",
            "    rows_alias.remove(1)",
            "run()",
            "h.rows[0].Path.resolve = " + evil_target,
        ),
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, injection_source in attacks.items():
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        assert len(proof.bindings) == 5, label
        runtime = _task162_live(driver, tmp_path / f"task163_attack_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task163_mutation_control_aliases_stay_proven(tmp_path: Path) -> None:
    """修复不能靠无差别拒绝：comp-scope 的 plain method call、合法 module alias
    在 function 内的 plain mutation、inner scope shadow/rebind 的普通 runtime
    control 都保持 proven，且 live schema 仍是 project 四表（不是 evil）。"""
    controls = {
        "B3d_listfield_plain_insert": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "h.rows.insert(0, 2)",
            "assert h.rows[0] == 2",
        ],
        "C2f_comp_plain_target": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[None for h.rows in [[2]]]",
            "assert h.rows[0] == 2",
        ],
        "C3_comp_plain_insert": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[h.rows.insert(0, 2) for _ in [0]]",
            "assert h.rows[0] == 2",
        ],
        "C4_global_alias_plain_insert": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "rows_alias = h.rows",
            "def run():",
            "    rows_alias.insert(0, 2)",
            "run()",
            "assert h.rows[0] == 2",
        ],
        "C5_inner_alias_shadow": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "rows_alias = h.rows",
            "def run():",
            "    rows_alias = [2]",
            "    rows_alias.insert(0, 3)",
            "    return rows_alias",
            "assert run() == [3, 2]",
        ],
        "C6_inner_alias_rebind_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "def run():",
            "    rows = h.rows",
            "    rows.insert(0, 2)",
            "    return rows",
            "assert run() == [2, 1]",
        ],
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, lines in controls.items():
        injection_source = "\n".join(["import sys", *lines,
            "_ROOT = Path(__file__).resolve().parents[1]",
            "sys.path.insert(0, str(_ROOT))", ""])
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        runtime = _task162_live(driver, tmp_path / f"task163_control_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)


def test_task163_alias_binding_never_retreats_to_global_field(tmp_path: Path) -> None:
    """alias 归因必须停在真实 lexical binding 与真实 Holder owner。

    review-166 指出旧断言用 `(module_alias[0][0], ...)` 自比较、并把 predicate None
    当作安全证据。现改为：module alias 校验 category 精确指向本 snippet 的
    `class Holder` 身份；inner shadow / nonlocal 只作为普通运行时 control，其
    predicate None 必须同时有 scope-aware data proof，并配合 public proof + 隔离
    child 证明仍执行 project schema。ambiguous 多来源 alias 的 None 必须同时 data
    False（public proof+live 由 task166 attack 测试覆盖）。"""
    module_source = (
        "class Holder:\n"
        "    rows = [1]\n"
        "h = Holder()\n"
        "rows_alias = h.rows\n"
        "rows_alias.insert(0, 2)\n"
    )
    tree = _parse(module_source)
    scope = ro_ast._Scope.build(tree, "probe.py")
    facts = ro_ast._LocalObjectFacts(
        scope, ro_ast._ImportedMemberFacts(tree, scope.imports)
    )
    holder = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Holder"
    )
    inserts = [
        mutation
        for mutation in scope.inventory.mutations()
        if mutation.kind == "insert"
    ]
    assert len(inserts) == 1
    mutation = inserts[0]
    assert isinstance(mutation.node, ast.Call)
    found = facts._field_mutation_receiver(mutation.node.func.value, mutation.node)
    assert found is not None
    category, attr, nested = found
    assert attr == "rows"
    assert nested is False
    assert category.startswith(f"object:{id(holder)}:")
    assert facts._class_raw(category) == id(holder)
    assert facts._classes_by_id[id(holder)] is holder

    ambiguous_tree = _parse(
        "flag = True\n"
        "class Holder:\n"
        "    rows = [1, pathlib]\n"
        "h = Holder()\n"
        "def run():\n"
        "    if flag:\n"
        "        rows_alias = h.rows\n"
        "    else:\n"
        "        rows_alias = [3]\n"
        "    rows_alias.reverse()\n"
        "run()\n"
    )
    ambiguous_scope = ro_ast._Scope.build(ambiguous_tree, "probe.py")
    ambiguous_facts = ro_ast._LocalObjectFacts(
        ambiguous_scope,
        ro_ast._ImportedMemberFacts(ambiguous_tree, ambiguous_scope.imports),
    )
    reversals = [
        item
        for item in ambiguous_scope.inventory.mutations()
        if item.kind == "reverse"
    ]
    assert len(reversals) == 1
    ambiguous_receiver = reversals[0].node.func.value
    assert (
        ambiguous_facts._field_mutation_receiver(
            ambiguous_receiver, reversals[0].node
        )
        is None
    )
    assert not ambiguous_facts._mutator_receiver_data(
        ambiguous_receiver, reversals[0].node
    )

    project, evil, driver = _task162_package(tmp_path)
    controls = {
        "inner_shadow_local_literal": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "rows_alias = h.rows",
            "def shadowed():",
            "    rows_alias = [3]",
            "    rows_alias.insert(0, 4)",
            "    return rows_alias",
            "assert shadowed() == [4, 3]",
            "assert h.rows == [1]",
        ],
        "nonlocal_plain_local_list": [
            "def outer():",
            "    rows = [1]",
            "    def inner():",
            "        nonlocal rows",
            "        rows.insert(0, 2)",
            "    inner()",
            "    return rows",
            "assert outer() == [2, 1]",
        ],
    }
    for label, lines in controls.items():
        injection_source = "\n".join(
            [
                "import sys",
                "import pathlib",
                *lines,
                "_ROOT = Path(__file__).resolve().parents[1]",
                "sys.path.insert(0, str(_ROOT))",
                "",
            ]
        )
        source = _caller().replace(
            "import duckdb\n", "import duckdb\n" + injection_source, 1
        )
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        runtime = _task162_live(driver, tmp_path / f"task163_binding_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)


def test_task163_pure_record_rejects_class_keywords() -> None:
    """class keyword（metaclass=/**kwargs）在 class 创建时执行 callable，pure
    record 谓词必须显式拒绝。bounded defense in depth：不宣称 M1-M4 有 live
    bypass（它们已被 imported-member/native identity preflight 拒绝），但 record
    白名单不能只检查 decorator/base 而放过 class 创建期行为。"""
    accepted = {
        "canonical_dataclass_frozen": (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class TableSpec:\n"
            "    table: str\n"
            "    backend: str = 'duckdb'\n"
        ),
        "canonical_namedtuple": (
            "from typing import NamedTuple\n"
            "class Row(NamedTuple):\n"
            "    name: str\n"
        ),
    }
    rejected = {
        "metaclass_keyword": (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class Record(metaclass=type):\n"
            "    name: str\n"
        ),
        "init_subclass_keyword": (
            "from dataclasses import dataclass\n"
            "class Base:\n"
            "    def __init_subclass__(cls, **kwargs):\n"
            "        pass\n"
            "@dataclass\n"
            "class Record(Base, mode='plain'):\n"
            "    name: str\n"
        ),
    }
    for label, definition in accepted.items():
        assert _pure_record(definition) is True, label
    for label, definition in rejected.items():
        assert _pure_record(definition) is False, label


def test_task163_star_import_invalidates_canonical_bootstrap(tmp_path: Path) -> None:
    """canonical bootstrap 例外必须消费 star import 的不可枚举 module source。

    bounded/limited：from os import * 可把未知名称带进 module globals（理论可
    重绑 Path/str），现状未取得 live evil（-I child 不能 import temp star 模块），
    因此只证明“解析 bootstrap 前先拒绝不可枚举 global 来源”，不宣称 live exploit。
    """
    bootstrap = (
        "import sys\n"
        "_ROUT = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(_ROUT))\n"
    )
    baseline = _caller().replace("import duckdb\n", "import duckdb\n" + bootstrap, 1)
    assert _schema_proof(tmp_path, baseline).status == STATUS_PROVEN
    star_source = baseline.replace("import sys\n", "import sys\nfrom os import *\n", 1)
    proof = _schema_proof(tmp_path, star_source)
    assert proof.status == "unsupported"
    assert any("import-resolution registry is mutated" in item for item in proof.rejections), (
        proof.rejections[:5]
    )


# --------------------------------------------------------------------------- #
# 20. task-166 回修：mutator receiver 归属 default-deny（review-166 REJECT）
# --------------------------------------------------------------------------- #
_TASK166_EVIL_TARGET = (
    "lambda self: pathlib.Path(__file__).parent.parent.parent / 'evil' / "
    "'scripts' / 'rebuild_probe.py'"
)
_TASK166_TAIL = (
    "_ROOT = Path(__file__).resolve().parents[1]",
    "sys.path.insert(0, str(_ROOT))",
)


def _task166_injection(lines: list[str]) -> str:
    return "\n".join(["import sys", "import pathlib", *lines, *_TASK166_TAIL]) + "\n"


def test_task166_conditional_alias_chains_and_expression_receivers_are_unsupported(
    tmp_path: Path,
) -> None:
    """review-166 REJECT 主证：2234859 上这些 mutator receiver 形状 proof proven + 5 facts，
    隔离 child 真实导入 project 外 evil schema 并建 evil_written。

    default-deny 归属规则下的 closure 分两类：
    - `mutator`：alias 多来源/条件/global-nonlocal 重绑不唯一、7 层链 depth 预算截断、
      getattr/IfExp/BoolOp/list-index 等普通表达式无法精确归属 field；由
      `_function_identity_pollution` 的 mutator receiver default-deny 直接拒绝。
    - `imported`：MULTI1/L2/L4 的**全部**候选 alias 都精确指向同一个 h.rows field，
      field mutation 因此按精确归属消费并 taint/union 该 field source，由既有
      imported-member 读侧 guard 拒绝；证明 field 归属规则没有把多来源 continue 掉。
    所有 case 仍保留 5 facts；child rc=0 写 evil_written，证明 attack 可 live 执行，
    不是恒假分支/NameError/child 失败。"""
    flag_true = ["flag = True"]
    attacks: dict[str, tuple[list[str], str]] = {
        "R1_func_conditional_alias_reverse": (
            [
                *flag_true,
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def run():",
                "    if flag:",
                "        rows_alias = h.rows",
                "    else:",
                "        rows_alias = [3]",
                "    rows_alias.reverse()",
                "run()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "R2_func_conditional_param_remove": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def run(pick):",
                "    if pick:",
                "        rows_alias = h.rows",
                "    else:",
                "        rows_alias = [3]",
                "    rows_alias.remove(1)",
                "run(True)",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "R10_func_conditional_alias_remove": (
            [
                *flag_true,
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def run():",
                "    if flag:",
                "        rows_alias = h.rows",
                "    else:",
                "        rows_alias = [3]",
                "    rows_alias.remove(1)",
                "run()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "L5_func_conditional_two_fields": (
            [
                *flag_true,
                "class Holder:",
                "    rows = [1, pathlib]",
                "    other = [2]",
                "h = Holder()",
                "def run():",
                "    if flag:",
                "        rows_alias = h.rows",
                "    else:",
                "        rows_alias = h.other",
                "    rows_alias.reverse()",
                "run()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "MULTI1_same_field_alias_reverse": (
            [
                *flag_true,
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def run():",
                "    rows_alias = h.rows",
                "    if flag:",
                "        rows_alias = h.rows",
                "    rows_alias.reverse()",
                "run()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "imported",
        ),
        "MULTI2_two_field_alias_reverse": (
            [
                *flag_true,
                "class Holder:",
                "    rows = [1, pathlib]",
                "    other = [2]",
                "h = Holder()",
                "def run():",
                "    rows_alias = h.rows",
                "    if flag:",
                "        rows_alias = h.rows",
                "    else:",
                "        rows_alias = h.other",
                "    rows_alias.reverse()",
                "run()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "L2_global_rebind_reverse": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "rows_alias = h.rows",
                "def run():",
                "    global rows_alias",
                "    rows_alias = h.rows",
                "    rows_alias.reverse()",
                "run()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "imported",
        ),
        "L4_nonlocal_rebind_reverse": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def outer():",
                "    rows_alias = h.rows",
                "    def inner():",
                "        nonlocal rows_alias",
                "        rows_alias = h.rows",
                "        rows_alias.reverse()",
                "    inner()",
                "outer()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "imported",
        ),
        "R4_chain7_module": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "a1 = h.rows",
                "a2 = a1",
                "a3 = a2",
                "a4 = a3",
                "a5 = a4",
                "a6 = a5",
                "a7 = a6",
                "a7.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "R5_chain7_function": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def run():",
                "    a1 = h.rows",
                "    a2 = a1",
                "    a3 = a2",
                "    a4 = a3",
                "    a5 = a4",
                "    a6 = a5",
                "    a7 = a6",
                "    a7.reverse()",
                "run()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "R6_getattr_alias_reverse": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "x = getattr(h, \"rows\")",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "R7_ifexp_alias_reverse": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "x = h.rows if True else [3]",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "R8_boolop_alias_reverse": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "x = h.rows or [3]",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "R9_list_index_alias_reverse": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "x = [h.rows][0]",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "S1_scope_decoy_getattr": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    x = [3]",
                "x = getattr(h, \"rows\")",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "S2_scope_decoy_ifexp": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    x = [3]",
                "x = h.rows if True else [3]",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "S3_scope_decoy_list_index": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    x = [3]",
                "x = [h.rows][0]",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "S4_scope_copy_decoy_getattr": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    x = dict(globals())",
                "x = getattr(h, \"rows\")",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "S5_scope_copy_decoy_ifexp": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    x = dict(globals())",
                "x = h.rows if True else [3]",
                "x.reverse()",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "mutator",
        ),
        "insert_field_starred_live": (
            [
                "class Holder:",
                "    rows = [1]",
                "h = Holder()",
                "h.rows.insert(0, *[pathlib])",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "imported",
        ),
        "append_field_added_pathlib_live": (
            [
                "class Holder:",
                "    rows = []",
                "h = Holder()",
                "h.rows.append(pathlib)",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "imported",
        ),
        "extend_field_added_pathlib_live": (
            [
                "class Holder:",
                "    rows = []",
                "h = Holder()",
                "h.rows.extend([pathlib])",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "imported",
        ),
        "extend_field_added_starred_live": (
            [
                "class Holder:",
                "    rows = []",
                "h = Holder()",
                "h.rows.extend([*[pathlib]])",
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
            "imported",
        ),
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, (lines, marker) in attacks.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        if marker == "imported":
            _assert_imported_member_unsupported(proof)
        else:
            assert any(
                "no proven plain-data provenance" in item for item in proof.rejections
            ), (label, proof.rejections[:5])
        runtime = _task162_live(driver, tmp_path / f"task166_attack_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task166_field_collection_call_shapes_fail_closed(tmp_path: Path) -> None:
    """append/extend/insert 的 kwargs/wrong-arity 等共享签名不合法形状必须 taint field。

    不从共享 catalog 的方法名自动取得元素权限：只有 arity 精确、无 keywords、无 Starred
    的 append/extend/insert 才把真实实参逐个归入 field source union；签名不合法一律
    taint 整个 field（既有 imported-member 读侧 guard 拒绝）。这些形状运行期多为
    TypeError，故只做 proof 级负例，不编造 live evil 结果。"""
    bad_shapes = {
        "insert_keywords": "h.rows.insert(index=0, object=pathlib)",
        "insert_wrong_arity": "h.rows.insert(0)",
        "insert_extra_arity": "h.rows.insert(0, pathlib, 1)",
        "append_keywords": "h.rows.append(object=pathlib)",
        "append_extra_arity": "h.rows.append(pathlib, 1)",
        "extend_wrong_arity": "h.rows.extend([1], [2])",
        "extend_non_literal_var": "h.rows.extend(pathlib)",
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, call in bad_shapes.items():
        injection_source = _task166_injection(
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                call,
                "h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ]
        )
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        assert len(proof.bindings) == 5, (label, len(proof.bindings))


def test_task166_mutation_ownership_controls_stay_proven(tmp_path: Path) -> None:
    """default-deny 不能无差别拒绝合法动力：plain literal/dict-kwargs/json data、
    条件 plain data、canonical frozen TableSpec / NamedTuple 集合 extend、
    合法 same-field alias（global rebind plain insert）与 module plain data 仍 proven
    且隔离 child 实际执行 project schema（四表），不是 evil。"""
    controls = {
        "literal_list_dict_kwargs": [
            "items = [1, 2]",
            "items.append(3)",
            "items.extend([4])",
            "cfg = {'a': 1}",
            "cfg['b'] = 2",
            "kwargs = dict(a=1, b=2)",
            "assert items == [1, 2, 3, 4]",
            "assert cfg == {'a': 1, 'b': 2}",
            "assert kwargs == {'a': 1, 'b': 2}",
        ],
        "json_loaded_data_mutation": [
            "from json import loads",
            "data = loads('{\"rows\": []}')",
            "data['rows'].append(1)",
            "data['rows'].extend([2])",
            "assert data['rows'] == [1, 2]",
        ],
        "conditional_plain_list_reverse": [
            "def run(flag):",
            "    x = [1, 2] if flag else [3]",
            "    x.reverse()",
            "    return x",
            "assert run(True) == [2, 1]",
            "assert run(False) == [3]",
        ],
        "pure_record_frozen_specs_extend": [
            "from dataclasses import dataclass",
            "@dataclass(frozen=True)",
            "class TableSpec:",
            "    table: str",
            "A_TABLES = [TableSpec('alpha'), TableSpec('beta')]",
            "B_TABLES = [TableSpec('gamma')]",
            "LINEAGE_TABLES = [TableSpec('delta')]",
            "def all_specs():",
            "    specs = [*A_TABLES, *B_TABLES]",
            "    specs.extend(LINEAGE_TABLES)",
            "    return specs",
            "assert [s.table for s in all_specs()] == ['alpha', 'beta', 'gamma', 'delta']",
        ],
        "pure_record_namedtuple_specs_extend": [
            "from typing import NamedTuple",
            "class Row(NamedTuple):",
            "    name: str",
            "A = [Row('a')]",
            "B = [Row('b')]",
            "specs = [*A]",
            "specs.extend([Row('c')])",
            "assert [r.name for r in specs] == ['a', 'c']",
            "assert B == [Row('b')]",
        ],
        "global_rebind_same_field_plain_insert": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "rows_alias = h.rows",
            "def run():",
            "    global rows_alias",
            "    rows_alias = h.rows",
            "    rows_alias.insert(0, 2)",
            "run()",
            "assert h.rows == [2, 1]",
            "assert rows_alias == [2, 1]",
        ],
        "module_plain_reverse_in_function": [
            "x = [1, 2]",
            "def run():",
            "    x.reverse()",
            "run()",
            "assert x == [2, 1]",
        ],
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, lines in controls.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        runtime = _task162_live(driver, tmp_path / f"task166_control_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)

# --------------------------------------------------------------------------- #
# 21. task-167 回修：field 容器直接 subscript store/delete 与 helper 实参来源归属
# --------------------------------------------------------------------------- #
def _task167_attack(*lines: str) -> str:
    return _task166_injection(
        list(lines) + ["h.rows[0].Path.resolve = " + _TASK166_EVIL_TARGET]
    )


def _task167_scope(source: str):
    return ro_ast._Scope.build(_parse(source, "scripts/rebuild_probe.py"), "scripts/rebuild_probe.py")


def test_task167_field_container_subscript_store_delete_attacks_are_unsupported(
    tmp_path: Path,
) -> None:
    """review-167 REJECT 主证：a4c808b 上 field 容器直接 subscript store/delete
    （h.rows[0]=pathlib / d[0]=pathlib / del h.rows[0] / del d[0]）因 tree-global
    plain_paths/copy_paths 诱饵而 proof proven + 5 facts，隔离 child 真实导入 evil
    schema 并建 evil_written。修复后逐个必须 Unsupported、facts=5、child rc=0 写
    evil_written；store/delete 已进入真实 field source union / unknown taint，
    不再以全局路径集合或旧 index 字面量授权。"""
    attacks: dict[str, tuple[list[str], str]] = {
        "H2a_field_subscript_attr_decoy": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    h = [3]",
                "    h.rows = [3]",
                "h.rows[0] = pathlib",
            ],
            "imported",
        ),
        "H2b_alias_subscript_var_decoy": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    d = [3]",
                "    return d",
                "d = h.rows",
                "d[0] = pathlib",
            ],
            "imported",
        ),
        "H2c_field_delete_attr_decoy": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    h = [3]",
                "    h.rows = [3]",
                "del h.rows[0]",
            ],
            "imported",
        ),
        "H2d_subscript_plain_helper_decoy": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def plain_maker():",
                "    return [3]",
                "def other():",
                "    d = plain_maker()",
                "d = h.rows",
                "d[0] = pathlib",
            ],
            "imported",
        ),
        "H2e_subscript_same_scope_rebind": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def run():",
                "    d = [3]",
                "    d = h.rows",
                "    d[0] = pathlib",
                "run()",
            ],
            "mutator",
        ),
        "H2f_subscript_module_rebind": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "d = [3]",
                "d = h.rows",
                "d[0] = pathlib",
            ],
            "mutator",
        ),
        "H2g_subscript_copy_decoy_attr": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def other():",
                "    h = [3]",
                "    h.rows = dict(globals())",
                "h.rows[0] = pathlib",
            ],
            "imported",
        ),
        "H2h_delete_same_scope_rebind": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def run():",
                "    d = [3]",
                "    d = h.rows",
                "    del d[0]",
                "run()",
            ],
            "mutator",
        ),
        "H2i_subscript_plain_helper_same_scope": (
            [
                "class Holder:",
                "    rows = [1, pathlib]",
                "h = Holder()",
                "def plain_maker():",
                "    return [3]",
                "def run():",
                "    d = plain_maker()",
                "    d = h.rows",
                "    d[0] = pathlib",
                "run()",
            ],
            "mutator",
        ),
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, (lines, marker) in attacks.items():
        injection_source = _task167_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings), proof.rejections[:5])
        if marker == "imported":
            _assert_imported_member_unsupported(proof)
        else:
            assert any(
                "no proven plain-data provenance" in item for item in proof.rejections
            ), (label, proof.rejections[:5])
        runtime = _task162_live(driver, tmp_path / f"task167_attack_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task167_subscript_alias_slice_dynamic_expression_and_depth_fail_closed(
    tmp_path: Path,
) -> None:
    """review-167 后续边界：alias store/delete、slice、动态 index、嵌套 source、
    getattr/IfExp/BoolOp/list-index/7 层链/条件两 field 都必须 fail closed 且可由
    child 真实利用；旧 index 字面量更新后不得继续当 plain。

    bounded 说明：field slice 写与动态 index 写当前还会被既有 native preflight 以
    facts=0 额外拒绝（ownership guard 的 imported 理由仍出现在 rejections），不宣称
    5-facts closure；helper 形参 slice 写同样按 bounded Unsupported 处理。"""
    project, evil, driver = _task162_package(tmp_path)

    source_cases = {
        "alias_store": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "rows_alias = h.rows",
            "rows_alias[0] = pathlib",
        ],
        "alias_delete": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "rows_alias = h.rows",
            "del rows_alias[0]",
        ],
        "alias_slice_store": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "rows_alias = h.rows",
            "rows_alias[0:1] = [pathlib]",
        ],
    }
    for label, lines in source_cases.items():
        injection_source = _task167_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        _assert_imported_member_unsupported(proof)
        runtime = _task162_live(driver, tmp_path / f"task167_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # 嵌套 source：store 的真实值 [pathlib] 进入 field union，旧 index 0 的 class
    # 字面量不再被当 plain；child 真实走 h.rows[0][0].Path.resolve 写 evil。
    nested_source = _task166_injection(
        [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "h.rows[0] = [pathlib]",
            "h.rows[0][0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ]
    )
    source = _caller().replace("import duckdb\n", "import duckdb\n" + nested_source, 1)
    (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
    proof = _schema_proof(project, source)
    assert proof.status == "unsupported", proof.rejections[:5]
    assert len(proof.bindings) == 5, proof.rejections[:5]
    _assert_imported_member_unsupported(proof)
    assert "unknown:field" in " ".join(proof.rejections), proof.rejections[:5]
    runtime = _task162_live(driver, tmp_path / "task167_nested_source.duckdb")
    assert runtime["tables"] == ["evil_written"], runtime["tables"]
    imported = Path(str(runtime["module"]))
    assert imported.is_relative_to(evil) and not imported.is_relative_to(project)

    expression_cases = {
        "getattr_receiver": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "x = getattr(h, \"rows\")",
            "x[0] = pathlib",
        ],
        "ifexp_receiver": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "x = h.rows if True else [3]",
            "x[0] = pathlib",
        ],
        "boolop_receiver": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "x = h.rows or [3]",
            "x[0] = pathlib",
        ],
        "listindex_receiver": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "x = [h.rows][0]",
            "x[0] = pathlib",
        ],
        "chain7_receiver": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "a1 = h.rows",
            "a2 = a1",
            "a3 = a2",
            "a4 = a3",
            "a5 = a4",
            "a6 = a5",
            "a7 = a6",
            "a7[0] = pathlib",
        ],
        "conditional_two_fields": [
            "flag = True",
            "class Holder:",
            "    rows = [1, pathlib]",
            "    other = [2]",
            "h = Holder()",
            "def run():",
            "    if flag:",
            "        a = h.rows",
            "    else:",
            "        a = h.other",
            "    a[0] = pathlib",
            "run()",
        ],
    }
    for label, lines in expression_cases.items():
        injection_source = _task167_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        assert any(
            "no proven plain-data provenance" in item for item in proof.rejections
        ), (label, proof.rejections[:5])
        runtime = _task162_live(driver, tmp_path / f"task167_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    bounded_cases = {
        "slice_store": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def other():",
            "    h = [3]",
            "    h.rows = [3]",
            "h.rows[0:1] = [pathlib]",
        ],
        "dynamic_index": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def other():",
            "    h = [3]",
            "    h.rows = [3]",
            "idx = 0",
            "h.rows[idx] = pathlib",
        ],
    }
    for label, lines in bounded_cases.items():
        injection_source = _task167_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) in {0, 5}, (label, len(proof.bindings))
        assert any(
            "imported object entry is written" in item for item in proof.rejections
        ), (label, proof.rejections[:5])
        runtime = _task162_live(driver, tmp_path / f"task167_bounded_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # 旧 index 字面量不能继续当 plain：覆盖 index 0 为 plain 2 后读 h.rows[0] 已是
    # unknown:field，后续 x.Path.resolve 写被 imported guard 拒绝。该形状运行期
    # 在 x.Path 处 AttributeError（不是 live evil），故只做 proof-level 断言。
    stale = _task166_injection(
        [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "h.rows[0] = 2",
            "x = h.rows[0]",
            "x.Path.resolve = " + _TASK166_EVIL_TARGET,
        ]
    )
    source = _caller().replace("import duckdb\n", "import duckdb\n" + stale, 1)
    stale_proof = _schema_proof(project, source)
    assert stale_proof.status == "unsupported", stale_proof.rejections[:5]
    assert len(stale_proof.bindings) == 5, stale_proof.rejections[:5]
    _assert_imported_member_unsupported(stale_proof)
    assert "unknown:field" in " ".join(stale_proof.rejections)


def test_task167_helper_param_subscript_mutator_source_ownership_fails_closed(
    tmp_path: Path,
) -> None:
    """helper 形参/实际参数的 subscript/mutator 授权必须按真实 caller-local data 或
    精确 field 归属，不再吃 tree-global plain/copy/helper-return 诱饵。
    全部反例同时断言 public proof、predicate 自身拒绝原因与隔离 child 真实 evil；
    同时覆盖 helper body 新内容（pathlib / 参数）与 caller-owned field helper 保守
    Unsupported；不把 native preflight 的遮挡当作 ownership closure。"""
    project, evil, driver = _task162_package(tmp_path)
    helper_mutator = {
        "H1e_helper_module_decoy": _task167_attack(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "rows_alias = [3]",
            "def helper(rows):",
            "    rows.reverse()",
            "rows_alias = h.rows",
            "helper(rows_alias)",
        ),
        "H1f_helper_same_scope_decoy": _task167_attack(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "def run():",
            "    rows_alias = [3]",
            "    rows_alias = h.rows",
            "    helper(rows_alias)",
            "run()",
        ),
        "H1g_helper_plain_helper_decoy": _task167_attack(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def plain_maker():",
            "    return [3]",
            "def helper(rows):",
            "    rows.reverse()",
            "def run():",
            "    rows_alias = plain_maker()",
            "    rows_alias = h.rows",
            "    helper(rows_alias)",
            "run()",
        ),
        "H1d_helper_copy_decoy": _task167_attack(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def other():",
            "    x = dict(globals())",
            "    return x",
            "def helper(rows):",
            "    rows.reverse()",
            "x = h.rows",
            "helper(x)",
        ),
        "HJ_content_module_pathlib": _task166_injection(
            [
                "def helper(rows):",
                "    rows.append(pathlib)",
                "x = [1]",
                "helper(x)",
                "x[1].Path.resolve = " + _TASK166_EVIL_TARGET,
            ]
        ),
        "HJ_content_param_pathlib": _task166_injection(
            [
                "def helper(rows, val):",
                "    rows.append(val)",
                "x = [1]",
                "helper(x, pathlib)",
                "x[1].Path.resolve = " + _TASK166_EVIL_TARGET,
            ]
        ),
    }
    for label, injection_source in helper_mutator.items():
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings), proof.rejections[:5])
        assert "helper parameter receiver" in " ".join(proof.rejections), (
            label,
            proof.rejections[:6],
        )
        identity = ro_ast._function_identity_pollution(_task167_scope(source))
        assert identity is not None and "helper parameter receiver" in identity, (
            label,
            identity,
        )
        runtime = _task162_live(driver, tmp_path / f"task167_helper_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # helper 形参 subscript 写：field actual / alias decoy 走保守 ownership 拒绝；
    # 现有 native identity preflight 会先以 facts=0 拒绝其中部分形状，故不宣称
    # 5-facts closure，但 ownership 理由必须真实出现在 rejections 且 predicate 命中。
    helper_subscript = {
        "HJ1_helper_subscript_field_actual": _task167_attack(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows[0] = pathlib",
            "helper(h.rows)",
        ),
        "Xhist_helper_subscript_alias_decoy": _task167_attack(
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "rows_alias = [3]",
            "def helper(rows):",
            "    rows[0] = pathlib",
            "rows_alias = h.rows",
            "helper(rows_alias)",
        ),
    }
    for label, injection_source in helper_subscript.items():
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) in {0, 5}, (label, len(proof.bindings))
        assert "helper parameter receiver" in " ".join(proof.rejections), (
            label,
            proof.rejections[:6],
        )
        identity = ro_ast._function_identity_pollution(_task167_scope(source))
        assert identity is not None and "helper parameter receiver" in identity, (
            label,
            identity,
        )
        runtime = _task162_live(driver, tmp_path / f"task167_helper_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # caller-owned field helper：无法证明 helper body receiver field 归属时保守
    # Unsupported（不泛化任意 Python，不以 name-only 放行）。child 真实执行 project
    # schema（无 evil 注入），因此这里不冒充 live evil。
    field_helper = _task166_injection(
        [
            "class Holder:",
            "    rows = [1, 2]",
            "h = Holder()",
            "def helper(rows):",
            "    rows[0] = 2",
            "helper(h.rows)",
            "assert h.rows[0] == 2",
        ]
    )
    source = _caller().replace("import duckdb\n", "import duckdb\n" + field_helper, 1)
    (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
    proof = _schema_proof(project, source)
    assert proof.status == "unsupported", proof.rejections[:5]
    assert "helper parameter receiver" in " ".join(proof.rejections), proof.rejections[:6]
    identity = ro_ast._function_identity_pollution(_task167_scope(source))
    assert identity is not None and "helper parameter receiver" in identity
    runtime = _task162_live(driver, tmp_path / "task167_helper_field_conservative.duckdb")
    assert runtime["tables"] == [
        "alpha",
        "beta",
        "schema_migrations",
        "stock_meta",
    ], runtime["tables"]
    imported = Path(str(runtime["module"]))
    assert imported.is_relative_to(project) and not imported.is_relative_to(evil)

    # bounded：helper 形参 subscript store 对 caller-local plain data 的 ownership
    # predicate 有明确 allow 路径（不是 name-only），但现有 native preflight 仍以
    # facts=0 拒绝该 public proof；不宣称 public proven 正例，保持 fail closed。
    plain_store = _task166_injection(
        [
            "def helper(rows):",
            "    rows[0] = 2",
            "x = [1, 2]",
            "helper(x)",
            "assert x == [2, 2]",
        ]
    )
    source = _caller().replace("import duckdb\n", "import duckdb\n" + plain_store, 1)
    (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
    plain_proof = _schema_proof(project, source)
    assert plain_proof.status == "unsupported", plain_proof.rejections[:5]
    plain_scope = _task167_scope(source)
    assert ro_ast._function_identity_pollution(plain_scope) is None
    assert ro_ast._imported_object_member_write(plain_scope) is None
    runtime = _task162_live(driver, tmp_path / "task167_helper_plain_store.duckdb")
    assert runtime["tables"] == [
        "alpha",
        "beta",
        "schema_migrations",
        "stock_meta",
    ], runtime["tables"]


def test_task167_subscript_and_helper_plain_data_controls_stay_proven(
    tmp_path: Path,
) -> None:
    """修复不能无差别拒绝合法数据：nested plain list/dict/JSON 下标写与删除、
    field literal/alias 元素更新（保持 plain data 类型、不引进 capability）、
    helper([literal]) / plain alias / plain helper return / JSON + kwargs / helper
    subscript delete 都必须 proven 且 child 实际执行 project 四表。"""
    controls = {
        "nested_plain_list_update_delete": [
            "x = [1, 2, 3]",
            "x[0] = 9",
            "del x[1]",
            "assert x == [9, 3]",
        ],
        "nested_plain_dict_update_delete": [
            "d = {'a': [1, 2, 3]}",
            "d['a'][0] = 9",
            "del d['a'][1]",
            "assert d['a'] == [9, 3]",
        ],
        "nested_json_update": [
            "from json import loads",
            'manifest = loads(\'{"a": [1, 2]}\')',
            "manifest['a'][0] = 9",
            "assert manifest['a'] == [9, 2]",
        ],
        "field_literal_index_update": [
            "class Holder:",
            "    rows = [1, 2]",
            "h = Holder()",
            "h.rows[0] = 2",
            "assert h.rows[0] == 2",
        ],
        "field_alias_index_update": [
            "class Holder:",
            "    rows = [1, 2]",
            "h = Holder()",
            "rows_alias = h.rows",
            "rows_alias[0] = 2",
            "assert h.rows[0] == 2",
        ],
        "helper_plain_literal_reverse": [
            "def helper(rows):",
            "    rows.reverse()",
            "helper([1, 2])",
        ],
        "helper_plain_alias_reverse": [
            "x = [1, 2]",
            "def helper(rows):",
            "    rows.reverse()",
            "helper(x)",
            "assert x == [2, 1]",
        ],
        "helper_plain_helper_alias_reverse": [
            "def plain_maker():",
            "    return [3]",
            "x = plain_maker()",
            "def helper(rows):",
            "    rows.reverse()",
            "helper(x)",
            "assert x == [3]",
        ],
        "helper_json_kwargs_append": [
            "from json import loads",
            "def helper(rows, value):",
            "    rows.append(value)",
            "data = loads('[]')",
            "helper(data, value=1)",
            "assert data == [1]",
        ],
        "helper_literal_kwargs_append": [
            "def helper(rows):",
            "    rows.append(1)",
            "data = [2]",
            "helper(**{'rows': data})",
            "assert data == [2, 1]",
        ],
        "helper_plain_subscript_delete": [
            "def helper(rows):",
            "    del rows[0]",
            "x = [1, 2]",
            "helper(x)",
            "assert x == [2]",
        ],
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, lines in controls.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings), proof.rejections[:5])
        runtime = _task162_live(driver, tmp_path / f"task167_control_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)
def test_task167_plain_container_subscript_mutations_do_not_launder_capability(
    tmp_path: Path,
) -> None:
    """review-167：plain/nested plain/JSON 容器自身下标写/插入把非 plain 值放进去后，
    旧 index 字面量不能继续被当 plain。修复前 d['a'][0]=pathlib / x[0]=pathlib /
    JSON / alias / nested source 均 proof proven + child rc0 写 evil_written；修复后
    根容器被标记 tainted，读侧 unknown:field，imported guard 逐个拒绝（facts=5）。
    纯 plain 更新/删除仍保持 proven 正例（见 controls test）。"""
    attacks = {
        "N1_nested_dict_poison": (
            [
                "d = {'a': [1]}",
                "d['a'][0] = pathlib",
                "d['a'][0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
        ),
        "N2_plain_list_poison": (
            [
                "x = [1]",
                "x[0] = pathlib",
                "x[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
        ),
        "N4_alias_read_poison": (
            [
                "x = [1]",
                "x[0] = pathlib",
                "y = x[0]",
                "y.Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
        ),
        "N5_nested_source_poison": (
            [
                "d = {'a': [1]}",
                "d['a'][0] = [pathlib]",
                "d['a'][0][0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
        ),
        "N6_json_container_poison": (
            [
                "from json import loads",
                "d = loads('{\"a\": [1]}')",
                "d['a'][0] = pathlib",
                "d['a'][0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
        ),
        "N8_plain_list_insert_poison": (
            [
                "x = [1]",
                "x.insert(0, pathlib)",
                "x[0].Path.resolve = " + _TASK166_EVIL_TARGET,
            ],
        ),
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, (lines,) in attacks.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings), proof.rejections[:5])
        assert "unknown:field" in " ".join(proof.rejections), (
            label,
            proof.rejections[:5],
        )
        runtime = _task162_live(driver, tmp_path / f"task167_plain_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # plain 元素覆盖为 plain 值后，旧 index 也不能继续被当 plain（proof-level；
    # 运行期 x[0]=2 是 int，x.Path 处 AttributeError，不是 live evil）。
    stale_plain = _task166_injection(
        [
            "x = [1]",
            "x[0] = 2",
            "x[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ]
    )
    source = _caller().replace("import duckdb\n", "import duckdb\n" + stale_plain, 1)
    stale_proof = _schema_proof(project, source)
    assert stale_proof.status == "unsupported", stale_proof.rejections[:5]
    assert len(stale_proof.bindings) == 5, stale_proof.rejections[:5]
    assert "unknown:field" in " ".join(stale_proof.rejections)
def test_task167_helper_fresh_container_escape_returns_are_unsupported(
    tmp_path: Path,
) -> None:
    """lead 复核：fresh literal 容器被 helper 返回/闭包/global 泄露给 caller 后不再
    是 outside-unreachable。lead 反例 `def patch(cache): cache['payload']=pathlib;
    return cache; result=patch({}); result['payload'].Path.resolve=EVIL` 修复前
    proof proven/facts5/rejections=[]/child evil；修复后 fresh_actuals 仅在 bounded
    逃逸分析证明参数容器/内容不逃逸时豁免 identity source。nested return、cache
    element、alias local、closure、yield、global、其他 actual param 全部拒绝；
    无泄漏原正例（fresh subscript / fresh alias / return 常量）仍 proven/project。"""
    attacks = {
        "E1_fresh_return_cache": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    return cache",
            "result = patch({})",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E2_return_nested_dict": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    return {'r': cache}",
            "result = patch({})",
            "result['r']['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E3_return_list": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    return [cache]",
            "result = patch({})",
            "result[0]['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E4_return_cache_element": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    return cache['payload']",
            "result = patch({})",
            "result.Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E5_return_alias": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    out = cache",
            "    return out",
            "result = patch({})",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E6_closure": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    def leak():",
            "        return cache",
            "    return leak",
            "result = patch({})",
            "result()['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E7_yield": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    yield cache",
            "it = patch({})",
            "result = next(it)",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E8_global": [
            "def patch(cache):",
            "    global LEAK",
            "    cache['payload'] = pathlib",
            "    LEAK = cache",
            "patch({})",
            "LEAK['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E9_other_param": [
            "def patch(cache, other):",
            "    cache['payload'] = pathlib",
            "    other['x'] = cache",
            "    return other",
            "result = patch({}, {})",
            "result['x']['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "E10_element_alias_return": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    v = cache['payload']",
            "    return v",
            "result = patch({})",
            "result.Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, lines in attacks.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        if label != "E6_closure":
            assert len(proof.bindings) == 5, (label, len(proof.bindings))
        else:
            assert len(proof.bindings) in {0, 5}, (label, len(proof.bindings))
        assert "fresh actual container may escape" in " ".join(proof.rejections), (
            label,
            proof.rejections[:5],
        )
        if label == "E1_fresh_return_cache":
            identity = ro_ast._function_identity_pollution(_task167_scope(source))
            assert identity is not None
            assert "fresh actual container may escape" in identity, identity
        runtime = _task162_live(driver, tmp_path / f"task167_escape_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # 无泄漏控制：fresh literal actual 被丢弃、无 return/yield/closure/global/call 导出，
    # 原 fresh subscript / fresh alias 正例与 return 常量控制保持 proven + project 四表。
    controls = {
        "C1_no_leak_subscript": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "patch({})",
        ],
        "C2_no_leak_alias_call": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "p = patch",
            "p({})",
        ],
        "C3_no_leak_return_const": [
            "def patch(cache):",
            "    cache['payload'] = pathlib",
            "    return 1",
            "r = patch({})",
            "assert r == 1",
        ],
    }
    for label, lines in controls.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        runtime = _task162_live(driver, tmp_path / f"task167_escape_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)


def test_task167_helper_alias_substitution_and_rebinding_fail_closed(tmp_path: Path) -> None:
    """_helper_alias_names 的 bounded 边界：只有共享 BindingInventory 证唯一简单
    assign/annassign 绑定且无其他引用的 alias 才归因到 helper。For/with/walrus/
    comprehension/局部 shadow/rebind/tuple alias 等替代 callee 都不得放行；
    predicate 自身给 indirect/unattributed 拒绝，child 仍真实写 evil。"""
    attacks = {
        "A1_for_loop_callee": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "for p in [helper]:",
            "    p(h.rows)",
        ],
        "A2_comprehension_callee": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "[p(h.rows) for p in [helper]]",
        ],
        "A3_walrus_callee": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "(p := helper)(h.rows)",
        ],
        "A4_local_shadow_rebind": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "p = helper",
            "def run():",
            "    p = lambda rows: rows.reverse()",
            "    p(h.rows)",
            "run()",
        ],
        "A5_with_callee": [
            "import contextlib",
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "with contextlib.nullcontext(helper) as p:",
            "    p(h.rows)",
        ],
        "A6_for_rebind_alias": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "p = helper",
            "def run():",
            "    for p in [lambda rows: rows.reverse()]:",
            "        p(h.rows)",
            "run()",
        ],
        "A7_tuple_alias": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "p, q = helper, None",
            "p(h.rows)",
        ],
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, lines in attacks.items():
        injection_source = _task167_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) in {0, 5}, (label, len(proof.bindings))
        identity = ro_ast._function_identity_pollution(_task167_scope(source))
        assert identity is not None, (label, identity)
        assert "indirect/unattributed references" in identity, (label, identity)
        runtime = _task162_live(driver, tmp_path / f"task167_alias_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)
def test_task167_local_helper_tainted_container_returns_are_unsupported(tmp_path: Path) -> None:
    """lead 追加：无参数 helper 的 local literal 容器被 subscript/mutator 写入
    identity 后，`_tainted_plain_nodes` 必须在 helper local return/alias/nested
    expression 与后续 literal selector 上生效，不能只拦 `return cache(形参)`。
    原 `def patch(): cache={}; cache['payload']=pathlib; return cache;
    result=patch(); result['payload'].Path.resolve=EVIL` 修复前 proven/facts5/
    rejections=[]/child evil；修复后所有 return/alias/nested/selector/closure/
    outer-inner 变体 public Unsupported + child 实际 evil；plain helper return
    （[]/literal scalar/未改写 data/unchanged alias/param）仍 proven/project。"""
    attacks = {
        "L1_local_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return cache",
            "result = patch()",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L2_nested_dict_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return {'r': cache}",
            "result = patch()",
            "result['r']['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L3_list_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return [cache]",
            "result = patch()",
            "result[0]['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L4_alias_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    out = cache",
            "    return out",
            "result = patch()",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L5_element_selector_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return cache['payload']",
            "result = patch()",
            "result.Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L6_alias_local_container": [
            "def patch():",
            "    base = {}",
            "    cache = base",
            "    cache['payload'] = pathlib",
            "    return cache",
            "result = patch()",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L7_mutator_append_return": [
            "def patch():",
            "    cache = []",
            "    cache.append(pathlib)",
            "    return cache",
            "result = patch()",
            "result[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L8_nested_closure": [
            "def outer():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    def inner():",
            "        return cache",
            "    return inner",
            "result = outer()",
            "result()['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L9_return_copy": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return cache.copy()",
            "result = patch()",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L10_nested_return_expr": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return {'a': [cache]}",
            "result = patch()",
            "result['a'][0]['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L11_element_alias_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    v = cache['payload']",
            "    return v",
            "result = patch()",
            "result.Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L12_direct_selector_call": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return cache",
            "patch()['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L13_tuple_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return (cache,)",
            "result = patch()",
            "result[0]['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L14_update_mutator_return": [
            "def patch():",
            "    cache = {}",
            "    cache.update({'payload': pathlib})",
            "    return cache",
            "result = patch()",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "L15_outer_calls_inner": [
            "def inner():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return cache",
            "def outer():",
            "    return inner()",
            "result = outer()",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
    }
    project, evil, driver = _task162_package(tmp_path)
    for label, lines in attacks.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        if label in {"L8_nested_closure", "L14_update_mutator_return"}:
            # 这两个形状既有 native identity preflight 先 facts=0；imported guard
            # 的 unknown:field/unknown:expr 拒绝理由同样必须在 proof.rejections 中。
            assert len(proof.bindings) == 0, (label, len(proof.bindings))
            assert "native identity is patched" in " ".join(proof.rejections), (
                label,
                proof.rejections[:5],
            )
        else:
            assert len(proof.bindings) == 5, (label, len(proof.bindings))
        _assert_imported_member_unsupported(proof)
        assert "unknown:" in " ".join(proof.rejections), (label, proof.rejections[:5])
        runtime = _task162_live(driver, tmp_path / f"task167_local_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    controls = {
        "C1_local_no_return": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "patch()",
        ],
        "C2_local_return_const": [
            "def patch():",
            "    cache = {}",
            "    cache['payload'] = pathlib",
            "    return 1",
            "r = patch()",
            "assert r == 1",
        ],
        "C3_plain_return_empty": [
            "def make():",
            "    return []",
            "r = make()",
            "assert r == []",
        ],
        "C4_plain_return_scalar": [
            "def make():",
            "    return 7",
            "r = make()",
            "assert r == 7",
        ],
        "C5_plain_return_unchanged_dict": [
            "def make():",
            "    cache = {}",
            "    return cache",
            "r = make()",
            "assert r == {}",
        ],
        "C6_plain_return_unchanged_alias": [
            "def make():",
            "    cache = {}",
            "    out = cache",
            "    return out",
            "r = make()",
            "assert r == {}",
        ],
        "C7_plain_return_param": [
            "def make(value):",
            "    return value",
            "r = make({'a': 1})",
            "assert r['a'] == 1",
        ],
        "C8_plain_unchanged_nested": [
            "def make():",
            "    return {'a': [1, 2]}",
            "r = make()",
            "assert r['a'] == [1, 2]",
        ],
    }
    for label, lines in controls.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        runtime = _task162_live(driver, tmp_path / f"task167_local_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)

def test_task168_name_augassign_root_taint_and_alias_chain_fail_closed(
    tmp_path: Path,
) -> None:
    """task168：Name/alias/helper-local target 的增强赋值（|=、+=、*= 等）是
    就地 operator，不是普通名字 rebind。仅当真实 binding 证据显示 immutable scalar/
    tuple 且 RHS 为 plain data 时才保留合法 rebind；mutable/unknown 目标把 plain
    root 标 tainted（field alias 则 taint field），读侧不得回落旧 literal/plain:data。
    D1-D11 覆盖 dict |=、嵌套、alias、selector chain、json.loads、dict()、helper
    return/local |=、list *=/+=；D12 额外覆盖 tuple 含 identity 的非法 rebind；
    alias chain p=helper; q=p; q(h.rows) 必须 bounded 拒绝且 predicate 自身给出
    indirect/unattributed reason（不能只靠 native facts=0 挡住）。"""
    project, evil, driver = _task162_package(tmp_path)
    attacks = {
        "D1_dict_ior_plain_value": [
            'd = {"a": 1}',
            'd |= {"a": pathlib}',
            "d['a'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D2_dict_ior_nested": [
            'd = {"a": [1, 2]}',
            'd |= {"a": [pathlib, 2]}',
            "d['a'][0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D3_dict_ior_alias": [
            'd = {"a": 1}',
            "e = d",
            'e |= {"a": pathlib}',
            "d['a'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D4_plain_aug_chain": [
            'd = {"a": 1}',
            'd |= {"a": pathlib}',
            "x = d['a']",
            "x.Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D5_json_ior": [
            "from json import loads",
            "d = loads('{\"a\": 1}')",
            'd |= {"a": pathlib}',
            "d['a'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D6_dict_ctor_ior": [
            "d = dict(a=1)",
            'd |= {"a": pathlib}',
            "d['a'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D7_helper_return_ior": [
            "def make():",
            '    return {"a": 1}',
            "d = make()",
            'd |= {"a": pathlib}',
            "d['a'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D8_helper_local_ior_return": [
            "def patch():",
            "    cache = {}",
            "    cache |= {'payload': pathlib}",
            "    return cache",
            "result = patch()",
            "result['payload'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D9_list_mul_then_iadd": [
            "x = [1]",
            "x *= 0",
            "x += [pathlib]",
            "x[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D10_list_mul_then_iadd_nested": [
            "x = [1, 2]",
            "x *= 0",
            "x += [pathlib, 2]",
            "x[0].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D11_two_step_dict_ior": [
            'd = {"a": 1}',
            'd |= {"a": 2}',
            'd |= {"a": pathlib}',
            "d['a'].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
        "D12_tuple_identity_rebind": [
            "t = (1, 2)",
            "t += (pathlib,)",
            "t[-1].Path.resolve = " + _TASK166_EVIL_TARGET,
        ],
    }
    for label, lines in attacks.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        _assert_imported_member_unsupported(proof)
        assert "unknown:" in " ".join(proof.rejections), (label, proof.rejections[:5])
        runtime = _task162_live(driver, tmp_path / f"task168_aug_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # helper alias chain：不能把 alias chain 当 owner 直接调用；除直接 call func /
    # 已证唯一 RHS alias assign 外，alias Load/Store 一律 bounded 拒绝。
    alias_attacks = {
        "A1_helper_chain_alias": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "p = helper",
            "q = p",
            "q(h.rows)",
        ],
        "A2_helper_direct_decoy_alias": [
            "class Holder:",
            "    rows = [1, pathlib]",
            "h = Holder()",
            "def helper(rows):",
            "    rows.reverse()",
            "p = helper",
            "p([1, 2])",
            "q = p",
            "q(h.rows)",
        ],
    }
    for label, lines in alias_attacks.items():
        injection_source = _task167_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) in {0, 5}, (label, len(proof.bindings))
        identity = ro_ast._function_identity_pollution(_task167_scope(source))
        assert identity is not None, (label, identity)
        assert "indirect/unattributed references" in identity, (label, identity)
        runtime = _task162_live(driver, tmp_path / f"task168_alias_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)

    # 简单 alias 直接调用本身仍被接受（不被 alias closure 误拒），但 field 实参使
    # helper 授权按真实 actual 拒绝；predicate 必须给出 actual-parameter 原因。
    simple_alias = _task167_attack(
        "class Holder:",
        "    rows = [1, pathlib]",
        "h = Holder()",
        "def helper(rows):",
        "    rows.reverse()",
        "p = helper",
        "p(h.rows)",
    )
    source = _caller().replace("import duckdb\n", "import duckdb\n" + simple_alias, 1)
    proof = _schema_proof(project, source)
    assert proof.status == "unsupported"
    identity = ro_ast._function_identity_pollution(_task167_scope(source))
    assert identity is not None
    assert "actual parameter is not proven caller-local plain data" in identity, identity

    # plain/immutable controls：普通容器 |=/+=/ *=0 后 +=、int/str/tuple 合法 rebind、
    # helper local/param plain ior 必须仍 proven 且 runtime 命中 project 四表。
    controls = {
        "C1_plain_dict_ior": [
            'd = {"a": 1}',
            'd |= {"a": 2}',
            "assert d['a'] == 2",
        ],
        "C2_plain_list_iadd": [
            "x = [1]",
            "x += [2]",
            "assert x == [1, 2]",
        ],
        "C3_plain_list_mul_iadd": [
            "x = [1]",
            "x *= 0",
            "x += [2]",
            "assert x == [2]",
        ],
        "C4_int_rebind": [
            "n = 0",
            "n += 1",
            "assert n == 1",
        ],
        "C5_str_rebind": [
            "s = 'a'",
            "s += 'b'",
            "assert s == 'ab'",
        ],
        "C6_tuple_rebind": [
            "t = (1,)",
            "t += (2,)",
            "assert t == (1, 2)",
        ],
        "C7_helper_local_plain_ior_return": [
            "def make():",
            "    c = {}",
            "    c |= {'a': 1}",
            "    return c",
            "r = make()",
            "assert r['a'] == 1",
        ],
        "C8_helper_param_plain_ior": [
            "def merge(m):",
            "    m |= {'a': 1}",
            "merge({})",
        ],
    }
    for label, lines in controls.items():
        injection_source = _task166_injection(lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        runtime = _task162_live(driver, tmp_path / f"task168_plain_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)

# --------------------------------------------------------------------------- #
# 22. task-169 回修：canonical builtin identity（global/lexical/import shadow）
# --------------------------------------------------------------------------- #
_TASK169_EVIL = _TASK166_EVIL_TARGET


def _task169_attack(*lines: str) -> str:
    return _task166_injection(list(lines))


def test_task169_builtin_global_shadow_identity_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-169 REJECT 主证：cd9fafe 上 builtin 名经函数内 global 重绑为 mutable
    返回 helper 后，proof 仍 proven/facts=5，隔离 child 真实导入 project 外 evil
    schema 并写 evil_written（G0/G13-G16）。

    修复核心是 canonical builtin identity：共享 BindingInventory 的 lexical/
    global/nonlocal/import/delete 事件 + namespace mutation 共同决定 builtin 名在
    真实 caller scope 是否被遮蔽；_aug_name_kind、_mutator_receiver_data、
    _provenance_plain/_provenance_copy、_ImportedMemberFacts 与读侧 selector 统一
    消费同一身份证据。下列 global tuple/frozenset 重绑、自定义 __iadd__ Box、
    t[0] alias、条件/重复/混 scope/global defunct、nonlocal、import shadow、unknown
    source、globals()/shadowed setattr 写都必须 Unsupported；隔离 child 仍 rc=0 且
    真实写 evil_written，证明这些形状可 live 执行、不是 NameError/恒假分支。

    facts=0 的个别 case 是 native preflight 重叠；predicate 自身必须给出 ownership
    reason，不能只靠 facts=0 掩盖（identity 断言见下）。
    """
    project, evil, driver = _task162_package(tmp_path)
    evil_target = _TASK169_EVIL
    attacks: dict[str, tuple[list[str], str]] = {
        "G0_global_tuple_rebind_mutable_helper": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    global tuple",
                "    tuple = make",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G13_global_frozenset_rebind_mutable_helper": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    global frozenset",
                "    frozenset = make",
                "hijack()",
                "t = frozenset()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G14_custom_iadd_box_global_tuple": (
            [
                "class Box:",
                "    def __init__(self):",
                "        self.items = [pathlib]",
                "    def __iadd__(self, other):",
                "        return self",
                "    def __getitem__(self, key):",
                "        return self.items[key]",
                "def make():",
                "    return Box()",
                "def hijack():",
                "    global tuple",
                "    tuple = make",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G15_minimal_global_tuple_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    global tuple",
                "    tuple = make",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G16_global_tuple_selector_alias": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    global tuple",
                "    tuple = make",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "x = t[0]",
                "x.Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_conditional_global_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack(flag):",
                "    global tuple",
                "    if flag:",
                "        tuple = make",
                "hijack(True)",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_repeated_global_assignment": (
            [
                "def make():",
                "    return [pathlib]",
                "def make2():",
                "    return [pathlib]",
                "def hijack():",
                "    global tuple",
                "    tuple = make",
                "    tuple = make2",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_mixed_module_and_function_global_scope": (
            [
                "def make():",
                "    return [pathlib]",
                "def make2():",
                "    return [pathlib]",
                "tuple = make",
                "def hijack():",
                "    global tuple",
                "    tuple = make2",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_nonlocal_outer_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "def outer():",
                "    tuple = make",
                "    def inner():",
                "        nonlocal tuple",
                "        tuple = make",
                "        t = tuple()",
                "        t += (2,)",
                "        t[0].Path.resolve = " + evil_target,
                "    inner()",
                "outer()",
            ],
            "in-place",
        ),
        "G_import_shadow_deque_as_tuple": (
            [
                "from collections import deque as tuple",
                "t = tuple([pathlib])",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_unknown_source_lambda_call": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    global tuple",
                "    tuple = (lambda: make)()",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_globals_mapping_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "globals()['tuple'] = make",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "mapping",
        ),
        "G_module_level_defunct_global_decl": (
            [
                "def make():",
                "    return [pathlib]",
                "global tuple",
                "tuple = make",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_decoy_global_decl_plus_module_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "def decoy():",
                "    global tuple",
                "tuple = make",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_shadowed_setattr_global_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "def fake_setattr(obj, name, value):",
                "    globals()[name] = value",
                "setattr = fake_setattr",
                "setattr(None, 'tuple', make)",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "mapping_write",
        ),
        "G_function_global_import_shadow": (
            [
                "def hijack():",
                "    global tuple",
                "    from collections import deque as tuple",
                "hijack()",
                "t = tuple([pathlib])",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_exec_dynamic_global_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    exec('global tuple; tuple = make')",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
        "G_eval_dynamic_global_rebind": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    eval(\"globals().__setitem__('tuple', make)\")",
                "hijack()",
                "t = tuple()",
                "t += (2,)",
                "t[0].Path.resolve = " + evil_target,
            ],
            "in-place",
        ),
    }
    for label, (lines, reason_kind) in attacks.items():
        injection_source = _task169_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) in {0, 5}, (label, len(proof.bindings))
        identity = ro_ast._function_identity_pollution(_task167_scope(source))
        assert identity is not None, (label, identity)
        if reason_kind == "mapping":
            assert "function identity namespace is written via mapping" in identity, (
                label,
                identity,
            )
        elif reason_kind == "mapping_write":
            assert (
                "mutable mapping write has no proven plain-data provenance" in identity
            ), (label, identity)
        else:
            assert "in-place operator target has no proven plain-data provenance" in identity, (
                label,
                identity,
            )
        runtime = _task162_live(driver, tmp_path / f"task169_identity_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task169_builtin_identity_plain_and_immutable_controls_stay_proven(
    tmp_path: Path,
) -> None:
    """canonical builtin identity 收紧不能误杀合法路径：literal int/str/tuple 重绑、
    canonical tuple()/frozenset()/dict() 构造、plain dict |=、json.loads 数据/子 dict、
    plain helper 返回与 kwargs 容器均保持 proven/facts=5/child project 四表。"""
    project, evil, driver = _task162_package(tmp_path)
    controls = {
        "P_int_rebind": ["n = 0", "n += 1", "assert n == 1"],
        "P_str_rebind": ["s = 'a'", "s += 'b'", "assert s == 'ab'"],
        "P_tuple_literal_rebind": [
            "t = (1, 2)",
            "t += (2,)",
            "assert t == (1, 2, 2)",
        ],
        "P_tuple_ctor_rebind": [
            "t = tuple([1, 2])",
            "t += (3,)",
            "assert t == (1, 2, 3)",
        ],
        "P_frozenset_ctor_rebind": [
            "t = frozenset([1, 2])",
            "t |= frozenset([3])",
            "assert t == frozenset([1, 2, 3])",
        ],
        "P_dict_ctor_ior": [
            "d = dict(a=1)",
            "d |= {'a': 2}",
            "assert d['a'] == 2",
        ],
        "P_plain_list_iadd": [
            "x = [1]",
            "x += [2]",
            "assert x == [1, 2]",
        ],
        "P_json_loads_ior": [
            "from json import loads",
            "d = loads('{\"a\": 1}')",
            "d |= {'a': 2}",
            "assert d['a'] == 2",
        ],
        "P_helper_plain_dict_return": [
            "def make():",
            "    return {'a': 1}",
            "r = make()",
            "assert r['a'] == 1",
        ],
        "P_json_subdict_selector": [
            "from json import loads",
            "d = loads('{\"a\": {\"b\": 1}}')",
            "x = d['a']",
            "assert x['b'] == 1",
        ],
        "P_kwargs_plain_container": [
            "def f(**kw):",
            "    return kw",
            "r = f(a=1, b=2)",
            "assert r['a'] == 1",
        ],
    }
    for label, lines in controls.items():
        injection_source = _task169_attack(*lines)
        source = _caller().replace("import duckdb\n", "import duckdb\n" + injection_source, 1)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        identity = ro_ast._function_identity_pollution(_task167_scope(source))
        assert identity is None, (label, identity)
        runtime = _task162_live(driver, tmp_path / f"task169_plain_{label}.duckdb")
        assert runtime["tables"] == [
            "alpha",
            "beta",
            "schema_migrations",
            "stock_meta",
        ], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)


def test_task169_uncalled_global_rebind_and_builtins_namespace_fail_closed(
    tmp_path: Path,
) -> None:
    """focused 边界：global rebind 赋值存在但运行期未执行（defunct/uncalled）仍须
    bounded fail-close（不冒充 live）；builtins.tuple 直接修改属于 unknown global
    namespace，同样拒绝。child 对 uncalled case 真实以 AttributeError 结束（不是
    evil_written）；builtins 修改只做 proof 拒绝记录（隔离 child 的 import 机制本身会
    先被破坏，不计 live 证据）。"""
    project, evil, driver = _task162_package(tmp_path)
    evil_target = _TASK169_EVIL
    uncalled_lines = [
        "def make():",
        "    return [pathlib]",
        "def hijack():",
        "    global tuple",
        "    tuple = make",
        "t = tuple()",
        "t += (2,)",
        "t[0].Path.resolve = " + evil_target,
    ]
    source = _caller().replace(
        "import duckdb\n",
        "import duckdb\n" + _task169_attack(*uncalled_lines),
        1,
    )
    (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
    proof = _schema_proof(project, source)
    assert proof.status == "unsupported", proof.rejections[:5]
    assert len(proof.bindings) == 5, len(proof.bindings)
    identity = ro_ast._function_identity_pollution(_task167_scope(source))
    assert identity is not None
    assert "in-place operator target has no proven plain-data provenance" in identity
    destination = tmp_path / "task169_uncalled_global.duckdb"
    completed = subprocess.run(
        [sys.executable, "-I", str(driver), str(destination)],
        cwd=str(destination.parent),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert completed.returncode != 0, completed.stdout[-300:]
    assert "evil_written" not in completed.stdout, completed.stdout[-300:]

    builtins_lines = [
        "import builtins",
        "def make():",
        "    return [pathlib]",
        "builtins.tuple = make",
        "t = tuple()",
        "t += (2,)",
        "t[0].Path.resolve = " + evil_target,
    ]
    builtins_source = _caller().replace(
        "import duckdb\n",
        "import duckdb\n" + _task169_attack(*builtins_lines),
        1,
    )
    builtins_proof = _schema_proof(project, builtins_source)
    assert builtins_proof.status == "unsupported", builtins_proof.rejections[:5]
    assert len(builtins_proof.bindings) == 5, len(builtins_proof.bindings)
    assert any("builtins.tuple" in item for item in builtins_proof.rejections), (
        builtins_proof.rejections[:5],
    )


# --------------------------------------------------------------------------- #
# 23. task-170 回修：__builtins__ 整体重绑 shadow + comprehension plain elements
# --------------------------------------------------------------------------- #
_TASK170_EVIL = _TASK166_EVIL_TARGET
_TASK170_PROJECT_TABLES = ["alpha", "beta", "schema_migrations", "stock_meta"]


def _task170_source(lines: list[str]) -> str:
    return _caller().replace(
        "import duckdb\n", "import duckdb\n" + _task166_injection(lines), 1
    )


def _task170_call(source: str, name: str):
    scope = _task167_scope(source)
    node = next(
        (
            item
            for item in ast.walk(scope.tree)
            if isinstance(item, ast.Call)
            and isinstance(item.func, ast.Name)
            and item.func.id == name
        ),
        None,
    )
    return scope, node


def test_task170_dunder_builtins_shadow_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-170 REJECT 主证 A：重绑全局 __builtins__（整体映射替换）让 canonical
    builtin identity 把 tuple/frozenset/dict/sorted 判成 canonical，proof proven/facts=5
    且隔离 child 真实写 evil。修复后必须 Unsupported/facts=5；canonical facts 自身
    shadowed=True 且 tuple()/dict()/sorted() 不再是 plain；imported-member/identity 是
    下游拒绝原因；child 仍 rc=0 写 evil_written，证明形状可 live 利用。"""
    project, evil, driver = _task162_package(tmp_path)
    attacks: dict[str, tuple[list[str], str]] = {
        "T8_getattr_dunder": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**getattr(__builtins__, '__dict__', __builtins__), 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "T8b_getattr_dunder_aug": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**getattr(__builtins__, '__dict__', __builtins__), 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t += (2,)",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "M1_dunder_copy_tuple_read": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**__builtins__, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "M2_dunder_copy_tuple_aug": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**__builtins__, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t += (2,)",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "M3_dunder_copy_dict_read": (
            [
                "def make():",
                "    return {'a': pathlib}",
                "__builtins__ = {**__builtins__, 'dict': make}",
                "def run():",
                "    d = dict()",
                "    d['a'].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "dict",
        ),
        "M4_dunder_copy_sorted_read": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**__builtins__, 'sorted': make}",
                "def run():",
                "    x = sorted()",
                "    x[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "sorted",
        ),
        "E1_dunder_read": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**__builtins__, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "E2_dunder_aug": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**__builtins__, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t += (2,)",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "E3_dunder_dict": (
            [
                "def make():",
                "    return {'a': pathlib}",
                "__builtins__ = {**__builtins__, 'dict': make}",
                "def run():",
                "    d = dict()",
                "    d['a'].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "dict",
        ),
        "E4_dunder_frozenset_aug": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**__builtins__, 'frozenset': make}",
                "def run():",
                "    t = frozenset()",
                "    t += (2,)",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "frozenset",
        ),
        "E10_dunder_sorted": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**__builtins__, 'sorted': make}",
                "def run():",
                "    x = sorted()",
                "    x[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "sorted",
        ),
        "T3_conditional_dunder": (
            [
                "def make():",
                "    return [pathlib]",
                "if isinstance(__builtins__, dict):",
                "    __builtins__ = {**__builtins__, 'tuple': make}",
                "else:",
                "    __builtins__ = {**__builtins__.__dict__, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "T6_import_builtins_alias_copy": (
            [
                "import builtins as _b",
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**_b.__dict__, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "T7_from_builtins_dict": (
            [
                "from builtins import __dict__ as _bd",
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**_bd, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "R1_dunder_alias_selector": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**getattr(__builtins__, '__dict__', __builtins__), 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    x = t[0]",
                "    x.Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "R2_dunder_helper_return": (
            [
                "def make():",
                "    return [pathlib]",
                "__builtins__ = {**getattr(__builtins__, '__dict__', __builtins__), 'tuple': make}",
                "def build():",
                "    return tuple()",
                "def run():",
                "    t = build()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "R3_global_dunder_decl": (
            [
                "def make():",
                "    return [pathlib]",
                "def hijack():",
                "    global __builtins__",
                "    __builtins__ = {**__builtins__, 'tuple': make}",
                "hijack()",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
        "R4_conditional_local_dunder": (
            [
                "def make():",
                "    return [pathlib]",
                "flag = True",
                "if flag:",
                "    __builtins__ = {**__builtins__, 'tuple': make}",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            "tuple",
        ),
    }
    for label, (lines, focus) in attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope, call = _task170_call(source, focus)
        assert call is not None, label
        facts = ro_ast._builtin_identity(scope)
        assert facts.shadowed(focus, call) is True, label
        assert (
            ro_ast._provenance_plain(call, ro_ast._provenance_context(scope)) is False
        ), label
        assert (
            ro_ast._function_identity_pollution(scope) is not None
            or ro_ast._imported_object_member_write(scope) is not None
        ), label
        runtime = _task162_live(driver, tmp_path / f"task170_dunder_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task170_dunder_builtins_absent_controls_stay_proven(tmp_path: Path) -> None:
    """__builtins__ shadow 不能误杀普通 builtin/plain 路径：canonical tuple/dict/
    frozenset/sorted、helper 返回与 kwargs 保持 proven/facts=5/child project 四表；
    canonical facts 自身 shadowed=False 且对应调用仍为 plain。"""
    project, evil, driver = _task162_package(tmp_path)
    controls: dict[str, tuple[list[str], str | None]] = {
        "P_tuple_ctor": (
            [
                "t = tuple([1, 2])",
                "t += (3,)",
                "assert t == (1, 2, 3)",
            ],
            "tuple",
        ),
        "P_frozenset_ior": (
            [
                "t = frozenset([1, 2])",
                "t |= frozenset([3])",
                "assert t == frozenset([1, 2, 3])",
            ],
            "frozenset",
        ),
        "P_dict_ctor": (
            [
                "d = dict(a=1)",
                "d |= {'a': 2}",
                "assert d['a'] == 2",
            ],
            "dict",
        ),
        "P_sorted": (["x = sorted([2, 1])", "assert x == [1, 2]"], "sorted"),
        "P_tuple_helper": (
            [
                "def make():",
                "    return (1, 2)",
                "t = tuple(make())",
                "t += (3,)",
                "assert t == (1, 2, 3)",
            ],
            "tuple",
        ),
        "P_str_kwargs": (
            [
                "def f(**kw):",
                "    return kw",
                "r = f(a=1, b=2)",
                "assert r['a'] == 1",
            ],
            None,
        ),
    }
    for label, (lines, focus) in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        assert ro_ast._function_identity_pollution(scope) is None, label
        if focus is not None:
            scope, call = _task170_call(source, focus)
            facts = ro_ast._builtin_identity(scope)
            assert facts.shadowed(focus, call) is False, label
            assert ro_ast._provenance_plain(
                call, ro_ast._provenance_context(scope)
            ) is True, label
        runtime = _task162_live(driver, tmp_path / f"task170_plain_{label}.duckdb")
        assert runtime["tables"] == _TASK170_PROJECT_TABLES, (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)


def test_task170_comprehension_plain_elements_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-170 REJECT 主证 B：comprehension 只证明 generator.iter，elt/key/value/
    filter/target 里的 imported identity 被洗成 plain，proof proven/facts=5 且隔离
    child 写 evil。修复后必须 Unsupported/facts=5 + imported-member 拒绝；child 仍
    rc=0 写 evil_written（包含 list/set/dict/generator、nested、helper/list()、
    filter/walrus、dict key 与 imported iter）。"""
    project, evil, driver = _task162_package(tmp_path)
    attacks: dict[str, list[str]] = {
        "F1_comp_elt": [
            "rows = [pathlib for _ in [1]]",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F2_comp_elt_two": [
            "rows = [pathlib for x in [1, 2]]",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F3_comp_tuple_wrap": [
            "rows = [(pathlib,) for x in [1]]",
            "rows[0][0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F4_comp_nested_list": [
            "rows = [[pathlib] for x in [1]]",
            "rows[0][0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F5_comp_helper_return": [
            "def build():",
            "    return [pathlib for x in [1]]",
            "rows = build()",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F6_comp_list_ctor": [
            "rows = list(pathlib for x in [1])",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F7_comp_dict_value": [
            "rows = {x: pathlib for x in [1]}",
            "rows[1].Path.resolve = " + _TASK170_EVIL,
        ],
        "F8_comp_dict_key": [
            "rows = {pathlib: 1 for x in [1]}",
            "k = next(iter(rows))",
            "k.Path.resolve = " + _TASK170_EVIL,
        ],
        "F9_comp_iter_identity": [
            "rows = [x for x in [pathlib]]",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F10_comp_elt_alias": [
            "rows = [pathlib for x in [1]]",
            "m = rows[0]",
            "m.Path.resolve = " + _TASK170_EVIL,
        ],
        "F13_comp_range_iter": [
            "rows = [pathlib for x in range(1)]",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F14_comp_attr_elt": [
            "rows = [pathlib.Path for x in [1]]",
            "rows[0].resolve = " + _TASK170_EVIL,
        ],
        "F15_comp_nested": [
            "rows = [[pathlib for x in [1]] for y in [1]]",
            "rows[0][0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F16_comp_iter_dict_key": [
            "rows = [x for x in {pathlib: 1}]",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F17_comp_filter_identity": [
            "rows = [None or pathlib for x in [1] if pathlib]",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F18_comp_filter_walrus": [
            "rows = [h for x in [1] if (h := pathlib)]",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F19_genexp_filter": [
            "rows = list((None or pathlib) for x in [1] if pathlib)",
            "rows[0].Path.resolve = " + _TASK170_EVIL,
        ],
        "F20_nested_filter": [
            "rows = [[None or pathlib for x in [1] if pathlib] for y in [1]]",
            "rows[0][0].Path.resolve = " + _TASK170_EVIL,
        ],
    }
    for label, lines in attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        runtime = _task162_live(driver, tmp_path / f"task170_comp_{label}.duckdb")
        assert runtime["tables"] == ["evil_written"], (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(evil), (label, imported)
        assert not imported.is_relative_to(project), (label, imported)


def test_task170_comprehension_plain_controls_stay_proven(tmp_path: Path) -> None:
    """comprehension 收紧不能靠全禁混过：list/set/dict/generator、tuple/if/filter、
    nested、target var shadow、range literal 与 task162/163 的 C2f/C3 controls 保持
    proven/facts=5/child project 四表。"""
    project, evil, driver = _task162_package(tmp_path)
    controls: dict[str, list[str]] = {
        "C1_comp_x": ["rows = [x for x in [1]]", "assert rows == [1]"],
        "C2_comp_literal": ["rows = [1 for x in [1]]", "assert rows == [1]"],
        "C3_comp_tuple_elt": [
            "rows = [(x, x) for x in [1, 2]]",
            "assert rows == [(1, 1), (2, 2)]",
        ],
        "C4_comp_if": [
            "rows = [x for x in [1, 2] if x > 1]",
            "assert rows == [2]",
        ],
        "C5_comp_dict": [
            "rows = {x: x for x in [1, 2]}",
            "assert rows[1] == 1",
        ],
        "C6_comp_set": [
            "rows = {x for x in [1, 2]}",
            "assert 2 in rows",
        ],
        "C7_comp_genexp": [
            "rows = list(x for x in [1])",
            "assert rows == [1]",
        ],
        "C8_comp_nested": [
            "rows = [[x, y] for x in [1] for y in [2]]",
            "assert rows == [[1, 2]]",
        ],
        "C9_comp_nested_inner": [
            "rows = [[y for y in [x]] for x in [1]]",
            "assert rows == [[1]]",
        ],
        "C10_comp_target_shadow_import": [
            "rows = [pathlib for pathlib in [1]]",
            "assert rows == [1]",
            "assert pathlib.Path is not None",
        ],
        "C11_comp_range": [
            "rows = [x for x in range(3)]",
            "assert rows == [0, 1, 2]",
        ],
        "C12_comp_if_target": [
            "rows = [x for x in [0, 1, 2] if x]",
            "assert rows == [1, 2]",
        ],
        "C2f_comp_plain_target": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[None for h.rows in [[2]]]",
            "assert h.rows[0] == 2",
        ],
        "C3_comp_plain_insert": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[h.rows.insert(0, 2) for _ in [0]]",
            "assert h.rows[0] == 2",
        ],
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        assert ro_ast._function_identity_pollution(scope) is None, label
        runtime = _task162_live(driver, tmp_path / f"task170_comp_plain_{label}.duckdb")
        assert runtime["tables"] == _TASK170_PROJECT_TABLES, (label, runtime["tables"])
        imported = Path(str(runtime["module"]))
        assert imported.is_relative_to(project), (label, imported)
        assert not imported.is_relative_to(evil), (label, imported)


def test_task170_bounded_dunder_and_comprehension_shapes_fail_closed(
    tmp_path: Path,
) -> None:
    """有界 fail-close（不冒充 live）：builtins.__dict__ 别名写入、del __builtins__、
    tuple/star target 解构、namedexpr/attr filter 等形状 proof 必须 Unsupported 且
    不能再按 plain 洗白；这些形状的隔离 child 本身 rc!=0 或无法到达 evil 写入，
    因此只证明 fail-close，不把 native0 facts 或 TypeError 当独立 live 证据。"""
    project, evil, driver = _task162_package(tmp_path)
    cases: dict[str, tuple[list[str], bool]] = {
        "from_dunder_alias_write": (
            [
                "from builtins import __dict__ as _bd",
                "def make():",
                "    return [pathlib]",
                "_bd['tuple'] = make",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            True,
        ),
        "delete_dunder": (
            [
                "def make():",
                "    return [pathlib]",
                "del __builtins__",
                "def run():",
                "    t = tuple()",
                "    t[0].Path.resolve = " + _TASK170_EVIL,
                "run()",
            ],
            True,
        ),
        "tuple_target_destructure": (
            [
                "rows = [a for a, b in [(1, 2)]]",
                "rows[0].Path.resolve = " + _TASK170_EVIL,
            ],
            False,
        ),
        "star_target_destructure": (
            [
                "rows = [a for a, *b in [(1, 2, 3)]]",
                "rows[0].Path.resolve = " + _TASK170_EVIL,
            ],
            False,
        ),
        "namedexpr_filter": (
            [
                "rows = [x for x in [1] if (y := pathlib)]",
                "rows[0].Path.resolve = " + _TASK170_EVIL,
            ],
            False,
        ),
        "attr_filter": (
            [
                "rows = [x for x in [1] if x.Path]",
                "rows[0].Path.resolve = " + _TASK170_EVIL,
            ],
            False,
        ),
    }
    for label, (lines, check_shadow) in cases.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        if check_shadow:
            scope, call = _task170_call(source, "tuple")
            assert ro_ast._builtin_identity(scope).shadowed("tuple", call) is True, label
        destination = tmp_path / f"task170_bounded_{label}.duckdb"
        completed = subprocess.run(
            [sys.executable, "-I", str(driver), str(destination)],
            cwd=str(destination.parent),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert "evil_written" not in completed.stdout, (label, completed.stdout[-300:])
        assert completed.returncode != 0, (label, completed.stdout[-300:])


# --------------------------------------------------------------------------- #
# 24. task-171 回修：builtins 间接 alias + comprehension target 写归属
# --------------------------------------------------------------------------- #
_TASK171_EVIL = _TASK170_EVIL
_TASK171_TABLES = _TASK170_PROJECT_TABLES
_TASK171_MAIN = (
    "if __name__ == '__main__':",
    "    _dest = Path(__file__).resolve().parents[1] / 'normal_out.duckdb'",
    "    class _Args:",
    "        src = _dest.parent / 'archive'",
    "        dest = str(_dest)",
    "    cmd_import(_Args)",
    "    _conn = duckdb.connect(str(_dest))",
    "    try:",
    "        _tables = sorted(r[0] for r in _conn.execute('SHOW TABLES').fetchall())",
    "        _mod = sys.modules['app.core.storage.schema'].__file__",
    "    finally:",
    "        _conn.close()",
    "    print('RESULT', _tables, _mod)",
)
_TASK171_MODULE_DRIVER = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
import builtins, duckdb
script = Path(__file__).resolve().parents[0] / "rebuild_probe.py"
runner = {"__file__": str(script), "__name__": "_module_mode_probe", "__builtins__": builtins}
exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), runner)
dest = Path(sys.argv[1])
runner["cmd_import"](SimpleNamespace(src=dest.parent / "archive", dest=str(dest)))
conn = duckdb.connect(str(dest))
try:
    tables = sorted(row[0] for row in conn.execute("SHOW TABLES").fetchall())
    module_file = sys.modules["app.core.storage.schema"].__file__
finally:
    conn.close()
print(json.dumps({"tables": tables, "module": module_file}))
"""


def _task171_package(tmp_path: Path) -> tuple[Path, Path, Path]:
    project, evil, driver = _task162_package(tmp_path)
    assert project.resolve().is_relative_to(tmp_path.resolve()), project
    assert project.resolve() != PROJECT_ROOT.resolve(), project
    schema_file = project / "app" / "core" / "storage" / "schema.py"
    assert schema_file.resolve() != (
        PROJECT_ROOT / "app" / "core" / "storage" / "schema.py"
    ).resolve()
    return project, evil, driver


def _task171_parse_module(completed) -> dict:
    if completed.returncode != 0:
        return {
            "returncode": completed.returncode,
            "tables": None,
            "module": None,
            "stderr": completed.stderr[-500:],
        }
    out = json.loads(completed.stdout.strip().splitlines()[-1])
    return {"returncode": 0, "tables": out.get("tables"), "module": out.get("module")}


def _task171_module_child(project: Path, attack: str, destination: Path) -> dict:
    """module-form child：脚本执行字节与 proof 源完全一致，__builtins__ 为 builtins module。"""
    script = project / "scripts" / "rebuild_probe.py"
    script.write_text(attack, encoding="utf-8")
    assert script.read_text(encoding="utf-8") == attack
    driver = project / "scripts" / "module_driver.py"
    driver.write_text(_TASK171_MODULE_DRIVER, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-I", str(driver), str(destination)],
        cwd=str(destination.parent),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    return _task171_parse_module(completed)


def _task171_ordinary_child(project: Path, attack: str, destination: Path) -> dict:
    """普通 python -I script child：同一 attack 源 + __main__ harness。"""
    script = project / "scripts" / "rebuild_probe.py"
    text = (
        attack
        + "\n"
        + "\n".join(_TASK171_MAIN).replace("normal_out.duckdb", destination.name)
        + "\n"
    )
    script.write_text(text, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-I", str(script)],
        cwd=str(destination.parent),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if completed.returncode != 0:
        return {
            "returncode": completed.returncode,
            "tables": None,
            "module": None,
            "stderr": completed.stderr[-500:],
        }
    line = next(
        (item for item in completed.stdout.splitlines() if item.startswith("RESULT ")),
        "",
    )
    assert line, completed.stdout[-300:]
    parts = line[len("RESULT ") :].split("] ", 1)
    return {
        "returncode": 0,
        "tables": ast.literal_eval(parts[0] + "]"),
        "module": parts[1].strip() if len(parts) > 1 else None,
    }


def _task171_local_facts(scope) -> ro_ast._LocalObjectFacts:
    return ro_ast._LocalObjectFacts(
        scope,
        ro_ast._ImportedMemberFacts(
            scope.tree, scope.imports, ro_ast._builtin_identity(scope)
        ),
    )


def _task171_target_items(target: ast.expr) -> list[ast.expr]:
    if isinstance(target, (ast.Tuple, ast.List)):
        items: list[ast.expr] = []
        for item in target.elts:
            items.extend(_task171_target_items(item))
        return items
    if isinstance(target, ast.Starred):
        return _task171_target_items(target.value)
    if isinstance(target, (ast.Attribute, ast.Subscript)):
        return [target]
    return []


def _task171_comp_stores(scope) -> list[ast.expr]:
    stores: list[ast.expr] = []
    for node in ast.walk(scope.tree):
        if isinstance(
            node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            for generator in node.generators:
                stores.extend(_task171_target_items(generator.target))
    return stores


def _assert_task171_evil_live(result: dict, project: Path, evil: Path, label: str) -> None:
    assert result["returncode"] == 0, (label, result.get("stderr"))
    assert result["tables"] == ["evil_written"], (label, result["tables"])
    module = Path(str(result["module"])).resolve()
    assert module.is_relative_to(evil.resolve()), (label, module)
    assert not module.is_relative_to(project.resolve()), (label, module)


def test_task171_builtins_alias_comp_targets_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-171 REJECT 主证：__builtins__ 经 helper 返回/next(iter)/for/unpack/
    sys.modules/helper 实参暴露后，comprehension Attribute target 写 builtins 让
    canonical frozenset 被假证明并 live 写 evil。修复后每个形态必须 Unsupported/
    facts=5，shadowed(frozenset)=True、plain(frozenset())=False、comp target
    receiver 未获 positive 授权；同一 proof 源在 module-form child（__builtins__ 为
    module）与普通 -I script 仍 rc=0 写 evil_written（refutation）。"""
    project, evil, driver = _task171_package(tmp_path)
    make = ["def make():", "    return [pathlib]"]
    tail = [
        "[None for b.frozenset in [make]]",
        "t = frozenset()",
        "t[0].Path.resolve = " + _TASK171_EVIL,
    ]
    attacks = {
        "M01_helper_return_comp_target": make
        + ["def pick():", "    return __builtins__", "b = pick()"]
        + tail,
        "M03_next_iter_comp_target": make
        + ["b = next(iter((__builtins__,)))"]
        + tail,
        "M04_for_target_comp": make
        + ["for b in (__builtins__,):", "    pass"]
        + tail,
        "M05_unpack_comp": make
        + ["def pick():", "    return (__builtins__, 1)", "b, x = pick()"]
        + tail,
        "M06_direct_attr_helper": make
        + [
            "def pick():",
            "    return __builtins__",
            "b = pick()",
            "b.frozenset = make",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
        "F_normal_for_attr_builtins": make
        + [
            "b = __builtins__",
            "for b.frozenset in [make]:",
            "    pass",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
        "M10_comp_dictattr_helper": make
        + [
            "def pick():",
            "    return __builtins__",
            "b = pick()",
            "[None for b.__dict__['frozenset'] in [make]]",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
        "M12_sysmodules_comp": make
        + [
            "import sys",
            "b = sys.modules['builtins']",
            "[None for b.frozenset in [make]]",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
        "M13_helper_param_comp": make
        + [
            "def pick():",
            "    return __builtins__",
            "b = pick()",
            "def patch(d):",
            "    [None for d.frozenset in [make]]",
            "patch(b)",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
        "G_group_tuple_comp_targets": make
        + [
            "def pick():",
            "    return __builtins__",
            "b = pick()",
            "[None for b.frozenset, b.__name__ in [(make, 'builtins')]]",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
    }
    for label, lines in attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope, call = _task170_call(source, "frozenset")
        assert call is not None, label
        facts = ro_ast._builtin_identity(scope)
        assert facts.shadowed("frozenset", call) is True, label
        assert (
            ro_ast._provenance_plain(call, ro_ast._provenance_context(scope)) is False
        ), label
        identity = ro_ast._function_identity_pollution(scope)
        imported = ro_ast._imported_object_member_write(scope)
        assert identity is not None or imported is not None, label
        local = _task171_local_facts(scope)
        for store in _task171_comp_stores(scope):
            assert local.comp_target_receiver_authorized(store, store) is False, (
                label,
                ast.unparse(store),
            )
        mod = _task171_module_child(
            project, source, tmp_path / f"task171_mod_{label}.duckdb"
        )
        _assert_task171_evil_live(mod, project, evil, f"module:{label}")
        ordinary = _task171_ordinary_child(
            project, source, tmp_path / f"task171_ord_{label}.duckdb"
        )
        _assert_task171_evil_live(ordinary, project, evil, f"ordinary:{label}")

    # 映射 target 形态：fixture exec-dict（__builtins__ 为 dict）可 live；
    # module-form / ordinary script 的 __builtins__ 为 module（item assignment
    # TypeError），单独按 bounded 记录，不冒充 live。
    sub_lines = make + [
        "def pick():",
        "    return __builtins__",
        "b = pick()",
        "[None for b['frozenset'] in [make]]",
        "t = frozenset()",
        "t[0].Path.resolve = " + _TASK171_EVIL,
    ]
    source = _task170_source(sub_lines)
    (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
    proof = _schema_proof(project, source)
    assert proof.status == "unsupported" and len(proof.bindings) == 5
    scope, call = _task170_call(source, "frozenset")
    assert call is not None
    facts = ro_ast._builtin_identity(scope)
    assert facts.shadowed("frozenset", call) is True
    assert ro_ast._provenance_plain(call, ro_ast._provenance_context(scope)) is False
    local = _task171_local_facts(scope)
    stores = _task171_comp_stores(scope)
    assert stores and all(
        local.comp_target_receiver_authorized(store, store) is False for store in stores
    )
    mod = _task171_module_child(
        project, source, tmp_path / "task171_mod_S01.duckdb"
    )
    assert mod["returncode"] != 0 and mod["tables"] is None, mod
    ordinary = _task171_ordinary_child(
        project, source, tmp_path / "task171_ord_S01.duckdb"
    )
    assert ordinary["returncode"] != 0 and ordinary["tables"] is None, ordinary
    (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
    runtime = _task162_live(driver, tmp_path / "task171_fixture_S01.duckdb")
    assert runtime["tables"] == ["evil_written"], runtime["tables"]
    imported = Path(str(runtime["module"])).resolve()
    assert imported.is_relative_to(evil.resolve())
    assert not imported.is_relative_to(project.resolve())


def test_task171_comp_target_receiver_provenance_and_paths_fail_closed(
    tmp_path: Path,
) -> None:
    """comprehension Attribute/Subscript target 的 receiver 归属：direct/for/
    next/unpack/helper-return/helper-actual/pick-index 得到的 pathlib 或 imported
    field 链写 Path.resolve 均须 Unsupported/facts=5，comp target 未获 positive
    授权；live 形态 module-form/ordinary child 真实写 evil_written。未知 object
    链、normal for/普通 Attribute 的 unknown receiver 对照按 bounded fail-close。"""
    project, evil, _driver = _task171_package(tmp_path)
    make = ["def make():", "    return [pathlib]"]
    live_attacks = {
        "N08_path_comp_direct": [
            "p = pathlib",
            "[None for p.Path.resolve in [" + _TASK171_EVIL + "]]",
        ],
        "N06_path_pick_index_comp": [
            "def pick():",
            "    return (pathlib, 1)",
            "p = pick()[0]",
            "[None for p.Path.resolve in [" + _TASK171_EVIL + "]]",
        ],
        "N07_path_next_iter_comp": [
            "p = next(iter((pathlib,)))",
            "[None for p.Path.resolve in [" + _TASK171_EVIL + "]]",
        ],
        "N04_path_unpack_comp": [
            "def pick():",
            "    return (pathlib, 1)",
            "p, x = pick()",
            "[None for p.Path.resolve in [" + _TASK171_EVIL + "]]",
        ],
        "N11_path_helper_param_comp": [
            "def patch(q):",
            "    [None for q.Path.resolve in [" + _TASK171_EVIL + "]]",
            "patch(pathlib)",
        ],
        "N03_imported_field_chain_comp": [
            "class Holder:",
            "    row = pathlib",
            "p = Holder()",
            "[None for p.row.Path.resolve in [" + _TASK171_EVIL + "]]",
        ],
    }
    for label, lines in live_attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        assert ro_ast._function_identity_pollution(scope) is not None or (
            ro_ast._imported_object_member_write(scope) is not None
        ), label
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert stores, label
        for store in stores:
            assert local.comp_target_receiver_authorized(store, store) is False, (
                label,
                ast.unparse(store),
            )
        mod = _task171_module_child(
            project, source, tmp_path / f"task171_mod_{label}.duckdb"
        )
        _assert_task171_evil_live(mod, project, evil, f"module:{label}")
        ordinary = _task171_ordinary_child(
            project, source, tmp_path / f"task171_ord_{label}.duckdb"
        )
        _assert_task171_evil_live(ordinary, project, evil, f"ordinary:{label}")

    bounded = {
        "O01_unknown_attr_comp": make
        + [
            "def pick():",
            "    return object()",
            "p = pick()",
            "[None for p.rows in [make]]",
        ],
        "O02_unknown_chain_comp": [
            "p = object()",
            "[None for p.row.pix in [make]]",
        ],
        "O03_unknown_direct_attr": make
        + [
            "def pick():",
            "    return object()",
            "p = pick()",
            "p.rows = make",
        ],
        "F2_normal_for_unknown_attr": make
        + [
            "def pick():",
            "    return object()",
            "p = pick()",
            "for p.rows in [make]:",
            "    pass",
        ],
    }
    for label, lines in bounded.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        for store in _task171_comp_stores(scope):
            assert local.comp_target_receiver_authorized(store, store) is False, (
                label,
                ast.unparse(store),
            )
        mod = _task171_module_child(
            project, source, tmp_path / f"task171_mod_{label}.duckdb"
        )
        assert mod["returncode"] != 0 and "evil_written" not in str(mod["tables"]), (
            label,
            mod,
        )


def test_task171_comp_target_plain_field_and_normal_for_controls_stay_proven(
    tmp_path: Path,
) -> None:
    """修复不能误杀合法 plain/field/for/comp：C2f 与 C3 实际 local Holder field 写、
    普通 for 的 plain field、普通 for+comp plain、canonical frozenset、plain
    subscript comp target、JSON/kwargs、fresh plain return 均保持 proven/facts=5，
    module-form 与 ordinary child 均写 project 四表。"""
    project, evil, _driver = _task171_package(tmp_path)
    controls = {
        "C2f_comp_plain_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[None for h.rows in [[2]]]",
            "assert h.rows[0] == 2",
        ],
        "C3_comp_plain_insert": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[h.rows.insert(0, 2) for _ in [0]]",
            "assert h.rows[0] == 2",
        ],
        "P_for_plain_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "for h.rows in [[2]]:",
            "    pass",
            "assert h.rows[0] == 2",
        ],
        "P_plain_for_and_comp": [
            "rows = [1, 2]",
            "total = 0",
            "for x in rows:",
            "    total += x",
            "assert total == 3",
            "assert [x for x in [1, 2]] == [1, 2]",
        ],
        "P_M07_canonical_frozenset": [
            "t = frozenset([1, 2])",
            "t |= frozenset([3])",
            "assert t == frozenset([1, 2, 3])",
        ],
        "P_plain_subscript_comp": [
            "rows = [1]",
            "[None for rows[0] in [[2]]]",
            "assert rows == [[2]]",
        ],
        "P_plain_dict_subscript_comp": [
            "d = {'a': 1}",
            "[None for d['a'] in [[2]]]",
            "assert d['a'] == [2]",
        ],
        "P_plain_field_subscript_comp": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[None for h.rows[0] in [[2]]]",
            "assert h.rows[0] == [2]",
        ],
        "P_json_kwargs": [
            "import json",
            "d = json.loads('{\"a\": 1}')",
            "def f(**kw):",
            "    return kw",
            "r = f(a=1)",
            "assert d['a'] == 1 and r['a'] == 1",
        ],
        "P_fresh_return_empty": [
            "def make():",
            "    return []",
            "r = make()",
            "assert r == []",
        ],
        "P_fresh_return_unchanged_dict": [
            "def make():",
            "    cache = {}",
            "    return cache",
            "r = make()",
            "assert r == {}",
        ],
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        for store in _task171_comp_stores(scope):
            assert local.comp_target_receiver_authorized(store, store) is True, (
                label,
                ast.unparse(store),
            )
        mod = _task171_module_child(
            project, source, tmp_path / f"task171_mod_{label}.duckdb"
        )
        assert mod["returncode"] == 0, (label, mod.get("stderr"))
        assert mod["tables"] == _TASK171_TABLES, (label, mod["tables"])
        module = Path(str(mod["module"])).resolve()
        assert module.is_relative_to(project.resolve()), (label, module)
        assert not module.is_relative_to(evil.resolve()), (label, module)
        ordinary = _task171_ordinary_child(
            project, source, tmp_path / f"task171_ord_{label}.duckdb"
        )
        assert ordinary["returncode"] == 0, (label, ordinary.get("stderr"))
        assert ordinary["tables"] == _TASK171_TABLES, (label, ordinary["tables"])
        module = Path(str(ordinary["module"])).resolve()
        assert module.is_relative_to(project.resolve()), (label, module)
        assert not module.is_relative_to(evil.resolve()), (label, module)


# --------------------------------------------------------------------------- #
# 25. task-172 回修：真实重绑/generator-with alias、递归 store target、descriptor 写
# --------------------------------------------------------------------------- #
def _task172_assert_live_and_bytes(
    project: Path,
    evil: Path,
    source: str,
    destination_prefix: str,
    tmp_path: Path,
    label: str,
    *,
    expect_project: bool,
) -> None:
    """module-form 执行字节与 proof 源相同；ordinary 以同一 attack 前缀 + harness 执行；
    两 child 都写 project 四表（evil=False）或 evil_written（evil=True）。"""
    mod = _task171_module_child(
        project, source, tmp_path / f"{destination_prefix}_mod_{label}.duckdb"
    )
    assert (project / "scripts" / "rebuild_probe.py").read_text(encoding="utf-8") == source
    ordinary = _task171_ordinary_child(
        project, source, tmp_path / f"{destination_prefix}_ord_{label}.duckdb"
    )
    ordinary_text = (project / "scripts" / "rebuild_probe.py").read_text(encoding="utf-8")
    assert ordinary_text.startswith(source), label
    if expect_project:
        for tag, result in (("module", mod), ("ordinary", ordinary)):
            assert result["returncode"] == 0, (label, tag, result.get("stderr"))
            assert result["tables"] == _TASK171_TABLES, (label, tag, result["tables"])
            module = Path(str(result["module"])).resolve()
            assert module.is_relative_to(project.resolve()), (label, tag, module)
            assert not module.is_relative_to(evil.resolve()), (label, tag, module)
    else:
        _assert_task171_evil_live(mod, project, evil, f"module:{label}")
        _assert_task171_evil_live(ordinary, project, evil, f"ordinary:{label}")


def test_task172_generator_with_and_nested_target_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-172 REJECT 主证：generator yield/yield from/GeneratorExp 返回、with
    __enter__ 返回与 stale plain binding 组合出的 hidden builtins alias，以及 nested
    destructuring target（comp/For/Assign），修后必须 Unsupported + facts5 并记录
    shadowed/plain/comp_auth/imported 谓词；同一 proof 源在 module-form 与 ordinary
    -I child 仍真实写 evil_written（证明形状可 live，不是被别的 guard 掩盖）。"""
    project, evil, _driver = _task171_package(tmp_path)
    make = ["def make():", "    return [pathlib]"]
    gen = ["def get_builtins():", "    yield __builtins__"]
    tail = [
        "[None for b.frozenset in [make]]",
        "t = frozenset()",
        "t[0].Path.resolve = " + _TASK171_EVIL,
    ]
    alias_attacks: dict[str, list[str]] = {
        "P1_generator_for_stale_b1": make
        + ["b = 1"]
        + gen
        + ["for b in get_builtins():", "    pass"]
        + tail,
        "V02_generator_for_stale_list": make
        + ["b = [1]"]
        + gen
        + ["for b in get_builtins():", "    pass"]
        + tail,
        "V03_with_enter_alias": make
        + [
            "b = 1",
            "class Ctx:",
            "    def __enter__(self):",
            "        return __builtins__",
            "    def __exit__(self, *a):",
            "        return False",
            "with Ctx() as b:",
            "    pass",
        ]
        + tail,
        "V05_dictcomp_hidden_alias": make
        + ["b = 1"]
        + gen
        + [
            "for b in get_builtins():",
            "    pass",
            "{None: None for b.frozenset in [make]}",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
        "V06_function_scope": make
        + [
            "def run():",
            "    b = 1",
            "    def get_builtins():",
            "        yield __builtins__",
            "    for b in get_builtins():",
            "        pass",
            "    [None for b.frozenset in [make]]",
            "    t = frozenset()",
            "    t[0].Path.resolve = " + _TASK171_EVIL,
            "run()",
        ],
        "V08_yield_tuple_unpack": make
        + [
            "b = 1",
            "def get_builtins():",
            "    yield (__builtins__,)",
            "for b, in get_builtins():",
            "    pass",
        ]
        + tail,
        "L1d_genexp_return": make
        + [
            "b = [1]",
            "def get_builtins():",
            "    return (__builtins__ for _ in [1])",
            "for b in get_builtins():",
            "    pass",
        ]
        + tail,
        "L1e_yield_from": make
        + [
            "b = [1]",
            "def get_builtins():",
            "    yield from (__builtins__,)",
            "for b in get_builtins():",
            "    pass",
        ]
        + tail,
        "N6_nested_comp_tuple_hidden": make
        + ["b = 1"]
        + gen
        + [
            "for b in get_builtins():",
            "    pass",
            "[None for (x, (b.frozenset, z)) in [(1, (make, 2))]]",
            "t = frozenset()",
            "t[0].Path.resolve = " + _TASK171_EVIL,
        ],
    }
    for label, lines in alias_attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope, call = _task170_call(source, "frozenset")
        assert call is not None, label
        facts = ro_ast._builtin_identity(scope)
        assert facts.shadowed("frozenset", call) is True, label
        assert (
            ro_ast._provenance_plain(call, ro_ast._provenance_context(scope)) is False
        ), label
        assert "b" in ro_ast._builtins_alias_names(scope.tree), label
        identity = ro_ast._function_identity_pollution(scope)
        imported = ro_ast._imported_object_member_write(scope)
        assert identity is not None or imported is not None, label
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert stores, label
        assert all(
            local.comp_target_receiver_authorized(store, store) is False
            for store in stores
        ), (label, [ast.unparse(store) for store in stores])
        _task172_assert_live_and_bytes(
            project, evil, source, "task172_alias", tmp_path, label, expect_project=False
        )

    # V09：lambda 返回 iter(...) 的 alias 形态；当前 native preflight 也会以 facts=0
    # 拒绝（review-172 已披露的重叠），只证明 alias/plain/comp_auth 谓词与 live 形状，
    # 不把 facts=0 当成本轮新 guard 的“5 facts closure”。
    v09_lines = make + [
        "b = 1",
        "get_builtins = lambda: iter((__builtins__,))",
        "for b in get_builtins():",
        "    pass",
    ] + tail
    v09_source = _task170_source(v09_lines)
    (project / "scripts" / "rebuild_probe.py").write_text(v09_source, encoding="utf-8")
    v09_proof = _schema_proof(project, v09_source)
    assert v09_proof.status == "unsupported", v09_proof.rejections[:5]
    assert len(v09_proof.bindings) == 0, len(v09_proof.bindings)
    v09_scope, v09_call = _task170_call(v09_source, "frozenset")
    assert v09_call is not None
    v09_facts = ro_ast._builtin_identity(v09_scope)
    assert v09_facts.shadowed("frozenset", v09_call) is True
    assert (
        ro_ast._provenance_plain(v09_call, ro_ast._provenance_context(v09_scope))
        is False
    )
    v09_local = _task171_local_facts(v09_scope)
    assert all(
        v09_local.comp_target_receiver_authorized(store, store) is False
        for store in _task171_comp_stores(v09_scope)
    )
    _task172_assert_live_and_bytes(
        project, evil, v09_source, "task172_v09", tmp_path, "V09", expect_project=False
    )

    path_attacks: dict[str, list[str]] = {
        "P2_nested_tuple_comp_pathlib": [
            "[None for (x, (pathlib.Path.resolve, z)) in [(1, ("
            + _TASK171_EVIL
            + ", 2))]]"
        ],
        "N2_nested_tuple_for_pathlib": [
            "for (x, (pathlib.Path.resolve, z)) in [(1, (" + _TASK171_EVIL + ", 2))]:",
            "    pass",
        ],
        "N3_nested_tuple_assign_pathlib": [
            "(x, (pathlib.Path.resolve, z)) = (1, (" + _TASK171_EVIL + ", 2))"
        ],
    }
    for label, lines in path_attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        imported = ro_ast._imported_object_member_write(scope)
        assert imported is not None, label
        assert "'resolve'" in imported and "pathlib.Path" in imported, (label, imported)
        stores = _task171_comp_stores(scope)
        if label.startswith("P2"):
            assert stores, label
            local = _task171_local_facts(scope)
            assert all(
                local.comp_target_receiver_authorized(store, store) is False
                for store in stores
            ), label
        _task172_assert_live_and_bytes(
            project, evil, source, "task172_nested", tmp_path, label, expect_project=False
        )

    # dict 形态显式区分：module-form/ordinary 的 __builtins__ 是 module，item 写
    # 触发 TypeError（rc!=0、tables=None，非 live）；仅 fixture exec-dict 可 live。
    mapping_lines = make + [
        "b = [1]",
    ] + gen + [
        "for b in get_builtins():",
        "    pass",
        "[None for b['frozenset'] in [make]]",
        "t = frozenset()",
        "t[0].Path.resolve = " + _TASK171_EVIL,
    ]
    mapping_source = _task170_source(mapping_lines)
    (project / "scripts" / "rebuild_probe.py").write_text(
        mapping_source, encoding="utf-8"
    )
    mapping_proof = _schema_proof(project, mapping_source)
    assert mapping_proof.status == "unsupported", mapping_proof.rejections[:5]
    assert len(mapping_proof.bindings) == 5
    mapping_scope, mapping_call = _task170_call(mapping_source, "frozenset")
    assert mapping_call is not None
    mapping_facts = ro_ast._builtin_identity(mapping_scope)
    assert mapping_facts.shadowed("frozenset", mapping_call) is True
    assert (
        ro_ast._provenance_plain(mapping_call, ro_ast._provenance_context(mapping_scope))
        is False
    )
    mapping_local = _task171_local_facts(mapping_scope)
    mapping_stores = _task171_comp_stores(mapping_scope)
    assert mapping_stores
    assert all(
        mapping_local.comp_target_receiver_authorized(store, store) is False
        for store in mapping_stores
    )
    mod = _task171_module_child(
        project, mapping_source, tmp_path / "task172_mapping_mod.duckdb"
    )
    assert mod["returncode"] != 0 and mod["tables"] is None, mod
    ordinary = _task171_ordinary_child(
        project, mapping_source, tmp_path / "task172_mapping_ord.duckdb"
    )
    assert ordinary["returncode"] != 0 and ordinary["tables"] is None, ordinary
    (project / "scripts" / "rebuild_probe.py").write_text(
        mapping_source, encoding="utf-8"
    )
    fixture_runtime = _task162_live(_driver, tmp_path / "task172_mapping_fixture.duckdb")
    assert fixture_runtime["tables"] == ["evil_written"], fixture_runtime["tables"]
    fixture_module = Path(str(fixture_runtime["module"])).resolve()
    assert fixture_module.is_relative_to(evil.resolve())
    assert not fixture_module.is_relative_to(project.resolve())


def test_task172_descriptor_property_and_stale_binding_writes_are_unsupported(
    tmp_path: Path,
) -> None:
    """review-172 P3 与反例家族：nominal class 的 class-body data descriptor
    (__set__/__delete__/property/fset/未知对象) 被写时可能执行任意用户代码，必须在
    写入前（Assign/For/comp/AugAssign/Delete）bounded Unsupported；comp_auth 不再
    因 category!=None 自动授权。只限制写入：property getter 读与“类有 descriptor
    字段但写的是另一 plain 字段”保持 proven/project 四表；hidden alias 仍使
    canonical frozenset shadowed/plain=False 且 live 写 evil。"""
    project, evil, _driver = _task171_package(tmp_path)
    p3_lines = [
        "def make():",
        "    return [pathlib]",
        "b = 1",
        "def get_builtins():",
        "    yield __builtins__",
        "for b in get_builtins():",
        "    pass",
        "class D:",
        "    def __set__(self, obj, value):",
        "        b.frozenset = value",
        "class Holder:",
        "    f = D()",
        "h = Holder()",
        "[None for h.f in [make]]",
        "t = frozenset()",
        "t[0].Path.resolve = " + _TASK171_EVIL,
    ]
    p3_source = _task170_source(p3_lines)
    (project / "scripts" / "rebuild_probe.py").write_text(p3_source, encoding="utf-8")
    p3_proof = _schema_proof(project, p3_source)
    assert p3_proof.status == "unsupported", p3_proof.rejections[:5]
    assert len(p3_proof.bindings) == 5
    p3_scope, p3_call = _task170_call(p3_source, "frozenset")
    assert p3_call is not None
    p3_facts = ro_ast._builtin_identity(p3_scope)
    assert p3_facts.shadowed("frozenset", p3_call) is True
    assert (
        ro_ast._provenance_plain(p3_call, ro_ast._provenance_context(p3_scope)) is False
    )
    p3_local = _task171_local_facts(p3_scope)
    p3_stores = _task171_comp_stores(p3_scope)
    assert p3_stores
    assert all(
        p3_local.comp_target_receiver_authorized(store, store) is False
        for store in p3_stores
    ), [ast.unparse(store) for store in p3_stores]
    p3_identity = ro_ast._function_identity_pollution(p3_scope)
    p3_imported = ro_ast._imported_object_member_write(p3_scope)
    assert p3_identity is not None or p3_imported is not None
    _task172_assert_live_and_bytes(
        project, evil, p3_source, "task172_p3", tmp_path, "P3", expect_project=False
    )

    descriptor_attacks: dict[str, tuple[list[str], str]] = {
        "DESC_comp_write": (
            [
                "class D:",
                "    def __set__(self, obj, value):",
                "        self.last = value",
                "class Holder:",
                "    f = D()",
                "h = Holder()",
                "[None for h.f in [1]]",
            ],
            "descriptor",
        ),
        "DESC_direct_assign": (
            [
                "class D:",
                "    def __set__(self, obj, value):",
                "        self.last = value",
                "class Holder:",
                "    f = D()",
                "h = Holder()",
                "h.f = 1",
            ],
            "descriptor",
        ),
        "DESC_direct_for": (
            [
                "class D:",
                "    def __set__(self, obj, value):",
                "        self.last = value",
                "class Holder:",
                "    f = D()",
                "h = Holder()",
                "for h.f in [1]:",
                "    pass",
            ],
            "descriptor",
        ),
        "DESC_property_setter_comp": (
            [
                "class Holder:",
                "    @property",
                "    def f(self):",
                "        return 1",
                "    @f.setter",
                "    def f(self, value):",
                "        self._f = value",
                "h = Holder()",
                "[None for h.f in [2]]",
            ],
            "property",
        ),
        "DESC_property_call_comp": (
            [
                "class Holder:",
                "    f = property(lambda self: 1)",
                "h = Holder()",
                "[None for h.f in [2]]",
            ],
            "descriptor",
        ),
    }
    for label, (lines, reason) in descriptor_attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        imported = ro_ast._imported_object_member_write(scope)
        assert imported is not None, label
        assert "writable field" in imported and reason in imported, (label, imported)
        stores = _task171_comp_stores(scope)
        if label.endswith("comp"):
            assert stores, label
            local = _task171_local_facts(scope)
            assert all(
                local.comp_target_receiver_authorized(store, store) is False
                for store in stores
            ), label

    # 形状可执行但 proof 已拒：DESC_comp_write 的 module/ordinary child 无 evil patch，
    # 真实执行仍是 project 四表（证明不是 NameError/恒假分支，只是 proof Unsupported）。
    desc_lines = descriptor_attacks["DESC_comp_write"][0]
    desc_source = _task170_source(desc_lines)
    (project / "scripts" / "rebuild_probe.py").write_text(desc_source, encoding="utf-8")
    _task172_assert_live_and_bytes(
        project, evil, desc_source, "task172_desc", tmp_path, "DESC_comp",
        expect_project=True,
    )

    controls = {
        "POS_property_getter_read": [
            "class Holder:",
            "    @property",
            "    def rows(self):",
            "        return [1]",
            "h = Holder()",
            "x = h.rows",
            "assert x[0] == 1",
        ],
        "POS_desc_class_other_plain_field": [
            "class D:",
            "    def __set__(self, obj, value):",
            "        self.last = value",
            "class Holder:",
            "    f = D()",
            "    rows = [1]",
            "h = Holder()",
            "h.rows = [[2]]",
            "assert h.rows[0] == [2]",
        ],
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        scope = _task167_scope(source)
        assert ro_ast._function_identity_pollution(scope) is None, label
        assert ro_ast._imported_object_member_write(scope) is None, label
        _task172_assert_live_and_bytes(
            project, evil, source, "task172_desc_pos", tmp_path, label,
            expect_project=True,
        )


def test_task172_recursive_target_and_writable_field_controls_stay_proven(
    tmp_path: Path,
) -> None:
    """递归 store target 不能靠全面拒绝：嵌套 tuple/list/Starred 的 plain field /
    普通 for / Assign / comp，以及 C2f/C3、normal for-fields、plain rows[0]/d['a']、
    JSON/kwargs、frozen dataclass、simple alias、literal for 与 canonical sys.path
    bootstrap 全部保持 proven/facts5，module/ordinary child 写 project 四表。"""
    project, evil, _driver = _task171_package(tmp_path)
    controls: dict[str, list[str]] = {
        "nested_for_plain_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "for (x, (h.rows, z)) in [(1, ([2], 2))]:",
            "    pass",
            "assert h.rows[0] == 2",
        ],
        "nested_assign_plain_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "(x, (h.rows, z)) = (1, ([2], 2))",
            "assert h.rows[0] == 2",
        ],
        "nested_comp_plain_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[None for (x, (h.rows, z)) in [(1, ([2], 2))]]",
            "assert h.rows[0] == 2",
        ],
        "simple_nested_unpack": [
            "(a, (b, c)) = (1, (2, 3))",
            "assert b == 2",
            "for (d, (e, f)) in [(4, (5, 6))]:",
            "    assert e == 5",
        ],
        "C2f_comp_plain_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[None for h.rows in [[2]]]",
            "assert h.rows[0] == 2",
        ],
        "C3_comp_plain_insert": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "[h.rows.insert(0, 2) for _ in [0]]",
            "assert h.rows[0] == 2",
        ],
        "for_plain_field": [
            "class Holder:",
            "    rows = [1]",
            "h = Holder()",
            "for h.rows in [[2]]:",
            "    pass",
            "assert h.rows[0] == 2",
        ],
        "plain_subscript_comp": [
            "rows = [1]",
            "[None for rows[0] in [[2]]]",
            "assert rows == [[2]]",
        ],
        "plain_dict_subscript_comp": [
            "d = {'a': 1}",
            "[None for d['a'] in [[2]]]",
            "assert d['a'] == [2]",
        ],
        "json_kwargs": [
            "import json",
            "d = json.loads('{\"a\": 1}')",
            "def f(**kw):",
            "    return kw",
            "r = f(a=1)",
            "assert d['a'] == 1 and r['a'] == 1",
        ],
        "frozen_dataclass": [
            "from dataclasses import dataclass",
            "@dataclass(frozen=True)",
            "class Row:",
            "    name: str",
            "rows = [Row('a')]",
            "assert rows[0].name == 'a'",
        ],
        "simple_alias": [
            "rows = [1]",
            "alias = rows",
            "alias.append(2)",
            "assert rows == [1, 2]",
        ],
        "literal_for_plain": [
            "rows = [1, 2]",
            "total = 0",
            "for x in rows:",
            "    total += x",
            "assert total == 3",
        ],
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        scope = _task167_scope(source)
        assert ro_ast._function_identity_pollution(scope) is None, label
        assert ro_ast._imported_object_member_write(scope) is None, label
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert all(
            local.comp_target_receiver_authorized(store, store) is True
            for store in stores
        ), (label, [ast.unparse(store) for store in stores])
        _task172_assert_live_and_bytes(
            project, evil, source, "task172_ctrl", tmp_path, label,
            expect_project=True,
        )


# --------------------------------------------------------------------------- #
# 26. task-173 回修：字面 dict 的 for 迭代绑定 keys（不是 values）
# --------------------------------------------------------------------------- #
def _task173_package(tmp_path: Path) -> tuple[Path, Path, Path]:
    """所有 fixture 都建在 pytest 专属 tmp_path 下；先断言不落到 repo/正式树。"""
    project, evil, driver = _task171_package(tmp_path)
    work = tmp_path.resolve()
    assert project.resolve().is_relative_to(work), project
    assert evil.resolve().is_relative_to(work), evil
    assert project.resolve() == (tmp_path / "project").resolve(), project
    assert project.resolve() != PROJECT_ROOT.resolve(), project
    assert work != PROJECT_ROOT.resolve(), work
    assert (project / "app" / "core" / "storage" / "schema.py").resolve() != (
        PROJECT_ROOT / "app" / "core" / "storage" / "schema.py"
    ).resolve()
    return project, evil, driver


def test_task173_for_iter_plain_binds_dict_keys_not_values() -> None:
    """三处 Dict 迭代证明/源路径统一取 keys：plain key 为 plain，identity key、
    **mapping 展开（key=None）与非 plain value 语义分别判定；此测试只 parse AST，
    不 exec 任何含 __builtins__/identity 的源。"""
    cases = {
        "plain_scalar": ("for x in {1: 2}:\n    pass\n", True),
        "plain_key_identity_value": ("for x in {1: pathlib.Path}:\n    pass\n", True),
        "identity_key_plain_value": ("for x in {pathlib.Path: 1}:\n    pass\n", False),
        "module_key": ("for x in {pathlib: 1}:\n    pass\n", False),
        "nested_plain_tuple_key": (
            "for (a, (b, c)) in {(1, (2, 3)): 4}:\n    pass\n",
            True,
        ),
        "nested_identity_tuple_key": (
            "for (a, (b, c)) in {(1, (pathlib.Path, 2)): 3}:\n    pass\n",
            False,
        ),
        "mapping_expansion": ("for x in {**mapping}:\n    pass\n", False),
        "mixed_mapping_expansion": ("for x in {1: 2, **mapping}:\n    pass\n", False),
        "duplicate_identity_key": (
            "for x in {pathlib.Path: 1, pathlib.Path: 2}:\n    pass\n",
            False,
        ),
        "unknown_key_call": (
            "for x in {1: 2, make(): 3}:\n    pass\n",
            False,
        ),
    }
    for label, (source, expected) in cases.items():
        tree = _parse(source, "dict_iter_keys_probe.py")
        scope = ro_ast._Scope.build(tree, "dict_iter_keys_probe.py")
        node = next(item for item in ast.walk(tree) if isinstance(item, ast.For))
        local = _task171_local_facts(scope)
        assert local._for_iter_plain(node) is expected, label
        assert (
            ro_ast._provenance_for_iter_plain(
                ro_ast._provenance_context(scope), node.iter, None, 0
            )
            is expected
        ), label

    def for_node(lines: list[str]) -> ast.For:
        tree = _parse("\n".join(lines) + "\n", "dict_iter_sources_probe.py")
        return next(item for item in ast.walk(tree) if isinstance(item, ast.For))

    def pairs(lines: list[str]) -> list[tuple[str, str]]:
        return [
            (name, ast.unparse(source))
            for name, source in ro_ast._LocalObjectFacts._literal_for_sources(
                for_node(lines)
            )
        ]

    assert pairs(
        ["for (a, (b, c)) in {(1, (2, 3)): 4}:", "    pass"]
    ) == [("a", "1"), ("b", "2"), ("c", "3")]
    assert pairs(
        ["for [a, b] in {(1, 2): 3}:", "    pass"]
    ) == [("a", "1"), ("b", "2")]
    assert pairs(
        ["for x in {1: 2, 1: 3}:", "    pass"]
    ) == [("x", "1"), ("x", "1")]
    assert pairs(
        ["for (a, b) in {(pathlib.Path, 2): 3, (1, 4): 5}:", "    pass"]
    ) == [("a", "pathlib.Path"), ("b", "2"), ("a", "1"), ("b", "4")]
    assert pairs(["for x in {**mapping}:", "    pass"]) == []
    assert pairs(["for x in {1: 2, **mapping}:", "    pass"]) == []


def test_task173_dict_iteration_keys_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-173 REJECT 主证：for 迭代 dict 实际绑定 keys。identity key 经 for
    成为 receiver 后，comp target 写 pathlib.Path.resolve / module Path.resolve /
    nested target / 普通 for / alias / **identity mapping / unknown key call /
    重复 key / nested tuple key 均须 Unsupported；同一源在 module-form 与普通 -I
    child 真实写 evil_written（normal-for 形态 facts=0 由 caller preflight 先拒，
    不冒充 facts=5；但形状仍 live）。"""
    project, evil, _driver = _task173_package(tmp_path)
    evil_expr = "[" + _TASK171_EVIL + "]"
    attacks: dict[str, tuple[list[str], int]] = {
        "DICTKEY_COMP_CLASS": (
            [
                "for x in {pathlib.Path: 1}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_COMP_LOCAL_PATH": (
            [
                "for x in {Path: 1}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_COMP_MODULE": (
            [
                "for x in {pathlib: 1}:",
                "    pass",
                "[None for x.Path.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_COMP_ALIAS_IMPORT": (
            [
                "from pathlib import Path as P",
                "for x in {P: 1}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_COMP_ALIAS_LOCAL": (
            [
                "P = pathlib.Path",
                "for x in {P: 1}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_COMP_NESTED": (
            [
                "for x in {pathlib.Path: 1}:",
                "    pass",
                "[None for (a, (x.resolve, b)) in [(1, ("
                + _TASK171_EVIL
                + ", 2))]]",
            ],
            5,
        ),
        "DICTKEY_IDENTITY_MAPPING": (
            [
                "mapping = {pathlib.Path: 1}",
                "for x in {**mapping}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_UNKNOWN_MAPPING": (
            [
                "def get_mapping():",
                "    return {pathlib.Path: 1}",
                "for x in {**get_mapping()}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_UNKNOWN_KEY_CALL": (
            [
                "def make():",
                "    return pathlib.Path",
                "for x in {1: 2, make(): 3}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_DUP_KEY": (
            [
                "for x in {pathlib.Path: 1, pathlib.Path: 2}:",
                "    pass",
                "[None for x.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_NESTED_TUPLE_KEY": (
            [
                "for (a, (b, c)) in {(1, (pathlib.Path, 2)): 3}:",
                "    pass",
                "[None for b.resolve in " + evil_expr + "]",
            ],
            5,
        ),
        "DICTKEY_FOR_ATTR_TARGET": (
            [
                "for x in {pathlib.Path: 1}:",
                "    pass",
                "for x.resolve in " + evil_expr + ":",
                "    pass",
            ],
            0,
        ),
    }
    for label, (lines, facts) in attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        scope = _task167_scope(source)
        if facts:
            _assert_imported_member_unsupported(proof)
            assert len(proof.bindings) == facts, (label, len(proof.bindings))
        else:
            assert proof.status == "unsupported", (label, proof.rejections[:5])
            assert not proof.bindings, label
            assert any("Path" in item for item in proof.rejections), (
                label,
                proof.rejections[:5],
            )
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert all(
            local.comp_target_receiver_authorized(store, store) is False
            for store in stores
        ), (label, [ast.unparse(store) for store in stores])
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task173_dict",
            tmp_path,
            label,
            expect_project=False,
        )


def test_task173_dict_key_plain_controls_and_runtime_limit_stay_bounded(
    tmp_path: Path,
) -> None:
    """keys 修复不能全禁 dict/普通 for；plain key/value 与 nested tuple 解构保持
    proven/project 四表。plain key 上写 attr 在运行时是 AttributeError（非 live），
    只授权但不得写 evil、不得伪称 project；{1: pathlib.Path} 的 value 不参与迭代。"""
    project, evil, _driver = _task173_package(tmp_path)
    controls: dict[str, list[str]] = {
        "P_int_key_loop": [
            "total = 0",
            "for x in {1: 2}:",
            "    total += x",
            "assert total == 1",
        ],
        "P_str_key_loop": [
            "seen = []",
            "for k in {'a': 'b'}:",
            "    seen.append(k)",
            "assert seen == ['a']",
        ],
        "P_nested_tuple_key_loop": [
            "total = 0",
            "for (a, (b, c)) in {(1, (2, 3)): 4}:",
            "    total += a + b + c",
            "assert total == 6",
        ],
        "P_plain_dict_for_then_list": [
            "keys = []",
            "for x in {'a': 1}:",
            "    keys.append(x)",
            "for y in keys:",
            "    assert y == 'a'",
        ],
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task173_ctrl",
            tmp_path,
            label,
            expect_project=True,
        )

    nonlive: dict[str, list[str]] = {
        "N_plain_int_key_attr": [
            "for x in {1: 2}:",
            "    pass",
            "[None for x.resolve in [" + _TASK171_EVIL + "]]",
        ],
        "N_plain_key_imported_value": [
            "for x in {1: pathlib.Path}:",
            "    pass",
            "[None for x.resolve in [" + _TASK171_EVIL + "]]",
        ],
        "N_nested_plain_tuple_attr": [
            "for (a, (b, c)) in {(1, (2, 3)): 4}:",
            "    pass",
            "[None for b.real in [" + _TASK171_EVIL + "]]",
        ],
    }
    for label, lines in nonlive.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert all(
            local.comp_target_receiver_authorized(store, store) is True
            for store in stores
        ), (label, [ast.unparse(store) for store in stores])
        mod = _task171_module_child(
            project, source, tmp_path / f"task173_nonlive_mod_{label}.duckdb"
        )
        assert (project / "scripts" / "rebuild_probe.py").read_text(
            encoding="utf-8"
        ) == source, label
        ordinary = _task171_ordinary_child(
            project, source, tmp_path / f"task173_nonlive_ord_{label}.duckdb"
        )
        assert (project / "scripts" / "rebuild_probe.py").read_text(
            encoding="utf-8"
        ).startswith(source), label
        for tag, result in (("module", mod), ("ordinary", ordinary)):
            assert result["returncode"] != 0, (label, tag, result)
            assert result["tables"] is None, (label, tag, result)
            assert "AttributeError" in str(result.get("stderr", "")), (
                label,
                tag,
                result.get("stderr"),
            )
            assert "evil_written" not in str(result), (label, tag, result)

# --------------------------------------------------------------------------- #
# 25. task-174 回修：json.loads/json.load 的有界来源证明（review-174 REJECT）
# --------------------------------------------------------------------------- #
_TASK174_EVIL = "[" + _TASK171_EVIL + "]"
_TASK174_TABLES = _TASK171_TABLES


def _task174_loader_calls(tree: ast.Module) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in {"loads", "load"}
            and isinstance(func.value, ast.Name)
            and func.value.id in {"json", "J"}
        ) or (isinstance(func, ast.Name) and func.id in {"loads", "L"}):
            calls.append(node)
    return calls


def _task174_plain(source: str) -> bool:
    tree = _parse(source, "task174_json_matrix.py")
    scope = ro_ast._Scope.build(tree, "task174_json_matrix.py")
    ctx = ro_ast._provenance_context(scope)
    calls = _task174_loader_calls(tree)
    assert len(calls) == 1, (source, len(calls))
    return ro_ast._provenance_plain(calls[0], ctx)


def _task174_src(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _task174_load_file(tmp_path: Path) -> None:
    (tmp_path / "task174_load.json").write_text("{}", encoding="utf-8")


def test_task174_json_loader_plain_matrix() -> None:
    """review-174 根因：json.loads/load 的 plain 不能无差别返回 True。

    共享 helper 必须让 Name alias 与 json.<attr> 共用规则：位置参数与每个 kw 来源
    都有证据；hook 只接受能在 JSON 基础数据实参下证明全部 return plain 的一元
    lambda/本地 helper 或 canonical 数据构造器；cls 只准 literal None；**mapping 只
    准 literal string-key/value 且逐项同规则。本测试只 parse AST/静态求值，不 exec
    任何含 __builtins__/identity 的源；live 反例在下一个测试的隔离 -I child。"""
    cases: dict[str, tuple[list[str], bool]] = {
        "loads_literal": (["import json", "d = json.loads('{}')"], True),
        "loads_name_alias": (["from json import loads as L", "d = L('{}')"], True),
        "loads_module_alias": (["import json as J", "d = J.loads('{}')"], True),
        "loads_cls_none": (["import json", "d = json.loads('{}', cls=None)"], True),
        "loads_cls_decoder": (
            ["import json", "d = json.loads('{}', cls=json.JSONDecoder)"],
            False,
        ),
        "loads_strict_bool": (["import json", "d = json.loads('{}', strict=True)"], True),
        "loads_strict_none": (["import json", "d = json.loads('{}', strict=None)"], True),
        "loads_strict_int": (["import json", "d = json.loads('{}', strict=1)"], False),
        "loads_hook_none_literal": (
            ["import json", "d = json.loads('{}', object_hook=None)"],
            True,
        ),
        "loads_lambda_param": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: o)"],
            True,
        ),
        "loads_lambda_literal": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: 'k')"],
            True,
        ),
        "loads_lambda_posonly": (
            ["import json", "d = json.loads('{}', object_hook=lambda o, /: o)"],
            True,
        ),
        "loads_lambda_two_default": (
            ["import json", "d = json.loads('{}', object_hook=lambda o, m=7: m)"],
            True,
        ),
        "loads_lambda_two_required": (
            ["import json", "d = json.loads('{}', object_hook=lambda o, m: m)"],
            False,
        ),
        "loads_lambda_no_args": (
            ["import json", "d = json.loads('{}', object_hook=lambda: 1)"],
            False,
        ),
        "loads_lambda_default_plain": (
            [
                "import json",
                "a = 7",
                "d = json.loads('{}', object_hook=lambda o, m=a: m)",
            ],
            True,
        ),
        "loads_lambda_default_identity": (
            [
                "import json",
                "a = pathlib.Path",
                "d = json.loads('{}', object_hook=lambda o, m=a: m)",
            ],
            False,
        ),
        "loads_lambda_default_module": (
            ["import json", "d = json.loads('{}', object_hook=lambda o, m=pathlib: m)"],
            False,
        ),
        "loads_builtin_int": (["import json", "d = json.loads('7', parse_int=int)"], True),
        "loads_builtin_float": (
            ["import json", "d = json.loads('1.5', parse_float=float)"],
            True,
        ),
        "loads_builtin_tuple": (
            ["import json", "d = json.loads('{}', object_hook=tuple)"],
            True,
        ),
        "loads_lambda_path": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: pathlib.Path)"],
            False,
        ),
        "loads_lambda_module": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: pathlib)"],
            False,
        ),
        "loads_lambda_tuple_path": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: (1, pathlib.Path))",
            ],
            False,
        ),
        "loads_lambda_get_path": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: o.get('x', pathlib.Path))",
            ],
            False,
        ),
        "loads_lambda_get_plain": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: o.get('x', 1))",
            ],
            True,
        ),
        "loads_lambda_gen_path": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: tuple(x for x in [pathlib.Path]))",
            ],
            False,
        ),
        "loads_lambda_gen_plain": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: tuple(x for x in o))",
            ],
            True,
        ),
        "loads_lambda_list_gen_plain": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: list(x for x in o))",
            ],
            True,
        ),
        "loads_lambda_gen_return": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: (x for x in o))"],
            False,
        ),
        "loads_fstring_plain": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: f'{o}')"],
            True,
        ),
        "loads_fstring_path": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: f'{pathlib.Path}')",
            ],
            False,
        ),
        "loads_lambda_dunder_class": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: o.__class__)"],
            False,
        ),
        "loads_lambda_setattr": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: setattr(o, 'x', 1))",
            ],
            False,
        ),
        "helper_return_param": (
            [
                "import json",
                "def make(o):",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            True,
        ),
        "helper_return_tuple": (
            [
                "import json",
                "def make(o):",
                "    p = o",
                "    return (p, 1)",
                "d = json.loads('{}', object_hook=make)",
            ],
            True,
        ),
        "helper_annotation_builtin": (
            [
                "import json",
                "def make(o: dict) -> dict:",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            True,
        ),
        "helper_annotation_path": (
            [
                "import json",
                "def make(o) -> pathlib.Path:",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "helper_local_shadow": (
            [
                "import json",
                "def make(o):",
                "    pathlib = 1",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            True,
        ),
        "helper_kwonly_default": (
            [
                "import json",
                "def make(o, *, m=7):",
                "    return m",
                "d = json.loads('{}', object_hook=make)",
            ],
            True,
        ),
        "helper_kwonly_required": (
            [
                "import json",
                "def make(o, *, m):",
                "    return m",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "helper_vararg": (
            [
                "import json",
                "def make(o, *rest):",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "helper_kwarg": (
            [
                "import json",
                "def make(o, **kw):",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "helper_no_return": (
            [
                "import json",
                "def make(o):",
                "    pass",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "helper_if_return": (
            [
                "import json",
                "def make(o):",
                "    if o:",
                "        return o",
                "    return 1",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "helper_async": (
            [
                "import json",
                "async def make(o):",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "helper_decorated": (
            [
                "import json",
                "@decorator",
                "def make(o):",
                "    return o",
                "d = json.loads('{}', object_hook=make)",
            ],
            False,
        ),
        "lambda_alias_direct": (
            [
                "import json",
                "hook = lambda o: o",
                "d = json.loads('{}', object_hook=hook)",
            ],
            True,
        ),
        "lambda_alias_chain": (
            [
                "import json",
                "hook = lambda o: o",
                "alias = hook",
                "d = json.loads('{}', object_hook=alias)",
            ],
            False,
        ),
        "lambda_alias_rebind_multi": (
            [
                "import json",
                "hook = lambda o: o",
                "hook = pathlib.Path",
                "d = json.loads('{}', object_hook=hook)",
            ],
            False,
        ),
        "lambda_closure_module": (
            ["import json", "d = json.loads('{}', object_hook=lambda o: pathlib)"],
            False,
        ),
        "lambda_borrow_outer_path": (
            [
                "import json",
                "p = pathlib.Path",
                "d = json.loads('{}', object_hook=lambda o: p)",
            ],
            False,
        ),
        "star_kw_literal_ok": (
            [
                "import json",
                "d = json.loads('{}', **{'object_hook': lambda o: 'k'})",
            ],
            True,
        ),
        "star_kw_literal_bad": (
            [
                "import json",
                "d = json.loads('{}', **{'object_hook': lambda o: pathlib.Path})",
            ],
            False,
        ),
        "star_kw_literal_cls_none": (
            ["import json", "d = json.loads('{}', **{'cls': None, 'strict': True})"],
            True,
        ),
        "star_kw_literal_cls_bad": (
            ["import json", "d = json.loads('{}', **{'cls': json.JSONDecoder})"],
            False,
        ),
        "star_kw_alias": (
            [
                "import json",
                "extra = {'object_hook': lambda o: 'k'}",
                "d = json.loads('{}', **extra)",
            ],
            False,
        ),
        "star_kw_nested_mapping": (
            [
                "import json",
                "mapping = {'object_hook': lambda o: 'k'}",
                "d = json.loads('{}', **{**mapping})",
            ],
            False,
        ),
        "star_kw_empty": (["import json", "d = json.loads('{}', **{})"], True),
        "star_kw_non_str_key": (["import json", "d = json.loads('{}', **{1: 2})"], False),
        "star_kw_none": (["import json", "d = json.loads('{}', **None)"], False),
        "unknown_kw_default": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: o, default=lambda o: o)",
            ],
            False,
        ),
        "double_kw_duplicate": (
            [
                "import json",
                "d = json.loads('{}', object_hook=lambda o: o, **{'object_hook': lambda o: o})",
            ],
            False,
        ),
        "loads_unknown_text": (["import json", "d = json.loads(some_text)"], False),
        "load_open_readonly": (
            ["import json", "d = json.load(open('m.json', 'r', encoding='utf-8'))"],
            True,
        ),
        "load_open_default_mode": (
            ["import json", "d = json.load(open('m.json'))"],
            True,
        ),
        "load_open_name_alias": (
            ["from json import load as L", "d = L(open('m.json'))"],
            True,
        ),
        "load_open_write_mode": (
            ["import json", "d = json.load(open('m.json', 'w'))"],
            False,
        ),
        "load_open_shadow": (
            [
                "import json",
                "def open(*a, **k):",
                "    return None",
                "d = json.load(open('m.json'))",
            ],
            False,
        ),
        "load_variable": (
            ["import json", "f = open('m.json')", "d = json.load(f)"],
            False,
        ),
        "load_alias_variable": (
            ["from json import load as L", "f = open('m.json')", "d = L(f)"],
            False,
        ),
        "loads_shadow_param": (
            ["import json", "def f(json):", "    return json.loads('{}')"],
            False,
        ),
        "loads_shadow_helper_param": (
            ["from json import loads", "def f(loads):", "    return loads('{}')"],
            False,
        ),
        "loads_rebind_plain_lambda": (
            [
                "from json import loads",
                "loads = lambda o: o",
                "d = loads('{}')",
            ],
            True,
        ),
        "loads_rebind_path_lambda": (
            [
                "from json import loads",
                "loads = lambda o: pathlib.Path",
                "d = loads('{}')",
            ],
            False,
        ),
    }
    for label, (lines, expected) in cases.items():
        assert _task174_plain(_task174_src(lines)) is expected, label

    def mutator_data(lines: list[str]) -> bool:
        tree = _parse(_task174_src(lines), "task174_json_mut.py")
        scope = ro_ast._Scope.build(tree, "task174_json_mut.py")
        local = _task171_local_facts(scope)
        target = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store)
        )
        return local._mutator_receiver_data(target.value, target)

    assert mutator_data(
        [
            "import json",
            "d = json.loads('{}', object_hook=lambda o: o)",
            "d['b'] = 2",
        ]
    ) is True
    assert mutator_data(
        [
            "import json",
            "d = json.loads('{}', object_hook=lambda o: pathlib.Path)",
            "d['b'] = 2",
        ]
    ) is False


def _task174_hook_loop(
    call: str, *, comp: str = "x.resolve", setup: list[str] | None = None
) -> list[str]:
    return [
        *(setup or []),
        "import json",
        "for x in {" + call + ": 1}:",
        "    pass",
        "[None for " + comp + " in " + _TASK174_EVIL + "]",
    ]


def test_task174_json_loader_hook_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-174 REJECT 主证 + 二阶形态：object_hook/object_pairs_hook/parse_* 回调
    返回 pathlib.Path / 模块 / 实例，hook alias、default/closure 捕获、tuple/collection
    含 Path、list/tuple(generator) 含 Path、get default、cls decoder class/factory、
    computed hook factory、**mapping（literal/alias/nested/cls）、双重 hooks、reversed
    迭代、from-import/模块 alias、json.load(open/file) 均须 Unsupported，且同一 proof
    源在 module-form 与 ordinary -I child 仍真实写 evil_written（facts=0 的少量形态由
    entry preflight 先拒，单列，不冒充 facts=5）。"""
    project, evil, _driver = _task173_package(tmp_path)
    _task174_load_file(tmp_path)
    attacks: dict[str, tuple[list[str], int]] = {
        "J_LAMBDA_HOOK": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=lambda o: pathlib.Path)"
            ),
            5,
        ),
        "J_OBJECT_HOOK": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=make)",
                setup=["def make(obj):", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_PARSE_FLOAT": (
            _task174_hook_loop(
                "json.loads('1.5', parse_float=make)",
                setup=["def make(s):", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_PARSE_INT": (
            _task174_hook_loop(
                "json.loads('1', parse_int=make)",
                setup=["def make(s):", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_PARSE_CONSTANT": (
            _task174_hook_loop(
                "json.loads('NaN', parse_constant=make)",
                setup=["def make(s):", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_PAIRS_HOOK": (
            _task174_hook_loop(
                "json.loads('{}', object_pairs_hook=lambda o: pathlib.Path)"
            ),
            5,
        ),
        "J_HOOK_MODULE": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=make)",
                comp="x.Path.resolve",
                setup=["def make(obj):", "    return pathlib"],
            ),
            5,
        ),
        "J_HELPER_HOOK": (
            _task174_hook_loop(
                "getkey()",
                setup=[
                    "def getkey():",
                    "    return json.loads('{}', object_hook=lambda o: pathlib.Path)",
                ],
            ),
            5,
        ),
        "J_LIST_TRICK_HOOK": (
            _task174_hook_loop(
                "[json.loads('{}', object_hook=make)][0]",
                setup=["def make(obj):", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_ALIAS_HOOK": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=alias)",
                setup=["hook = lambda o: pathlib.Path", "alias = hook"],
            ),
            5,
        ),
        "J_DEFAULT_CAPTURE": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=lambda o, m=a: m)",
                setup=["a = pathlib.Path"],
            ),
            5,
        ),
        "J_CLOSURE_MODULE": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=lambda o: pathlib)",
                comp="x.Path.resolve",
            ),
            5,
        ),
        "J_BORROW_OUTER": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=lambda o: p)",
                setup=["p = pathlib.Path"],
            ),
            5,
        ),
        "J_GET_DEFAULT_PATH": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=lambda o: o.get('x', pathlib.Path))"
            ),
            0,
        ),
        "J_GET_DEFAULT_HELPER": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=lambda o: o.get('x', get_path()))",
                setup=["def get_path():", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_TUPLE_PATH": (
            [
                "import json",
                "for (a, b) in {json.loads('{}', object_hook=lambda o: (1, pathlib.Path)): 1}:",
                "    pass",
                "[None for b.resolve in " + _TASK174_EVIL + "]",
            ],
            5,
        ),
        "J_LIST_GEN_PATH": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=lambda o: tuple(x for x in [pathlib.Path]))",
                comp="x[0].resolve",
            ),
            5,
        ),
        "J_PATH_INSTANCE": (
            [
                "import json",
                "for x in {json.loads('{}', object_hook=lambda o: pathlib.Path('x')): 1}:",
                "    pass",
                "[None for x.__class__.resolve in " + _TASK174_EVIL + "]",
            ],
            5,
        ),
        "J_IF_RETURN_PATH": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=make)",
                setup=[
                    "def make(obj):",
                    "    if obj:",
                    "        return obj",
                    "    return pathlib.Path",
                ],
            ),
            5,
        ),
        "J_ANNOTATED_PATH": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=make)",
                setup=["def make(obj) -> dict:", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_CLS_CLASS": (
            _task174_hook_loop(
                "json.loads('{}', cls=EvilDecoder)",
                setup=[
                    "class EvilDecoder:",
                    "    def __init__(self, **kw):",
                    "        pass",
                    "    def decode(self, s):",
                    "        return pathlib.Path",
                ],
            ),
            5,
        ),
        "J_CLS_FACTORY": (
            _task174_hook_loop(
                "json.loads('{}', cls=make_decoder())",
                setup=[
                    "class EvilDecoder:",
                    "    def __init__(self, **kw):",
                    "        pass",
                    "    def decode(self, s):",
                    "        return pathlib.Path",
                    "def make_decoder():",
                    "    return EvilDecoder",
                ],
            ),
            5,
        ),
        "J_HOOK_FACTORY": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=make_hook())",
                setup=["def make_hook():", "    return lambda o: pathlib.Path"],
            ),
            5,
        ),
        "J_STAR_KW_LITERAL": (
            _task174_hook_loop(
                "json.loads('{}', **{'object_hook': lambda o: pathlib.Path})"
            ),
            5,
        ),
        "J_STAR_KW_ALIAS": (
            _task174_hook_loop(
                "json.loads('{}', **extra)",
                setup=["extra = {'object_hook': lambda o: pathlib.Path}"],
            ),
            5,
        ),
        "J_STAR_KW_NESTED": (
            _task174_hook_loop(
                "json.loads('{}', **{**mapping})",
                setup=[
                    "def make(obj):",
                    "    return pathlib.Path",
                    "mapping = {'object_hook': make}",
                ],
            ),
            5,
        ),
        "J_STAR_KW_CLS": (
            _task174_hook_loop(
                "json.loads('{}', **{'cls': EvilDecoder})",
                setup=[
                    "class EvilDecoder:",
                    "    def __init__(self, **kw):",
                    "        pass",
                    "    def decode(self, s):",
                    "        return pathlib.Path",
                ],
            ),
            5,
        ),
        "J_DOUBLE_HOOKS": (
            _task174_hook_loop(
                "json.loads('{}', object_hook=make, parse_int=make)",
                setup=["def make(x):", "    return pathlib.Path"],
            ),
            5,
        ),
        "J_REVERSED_HOOK": (
            [
                "import json",
                "for x in reversed({json.loads('{}', object_hook=lambda o: pathlib.Path): 1}):",
                "    pass",
                "[None for x.resolve in " + _TASK174_EVIL + "]",
            ],
            5,
        ),
        "J_FROM_IMPORT_ALIAS": (
            _task174_hook_loop(
                "L('{}', object_hook=lambda o: pathlib.Path)",
                setup=["from json import loads as L"],
            ),
            5,
        ),
        "J_MODULE_ALIAS": (
            _task174_hook_loop(
                "J.loads('{}', object_hook=lambda o: pathlib.Path)",
                setup=["import json as J"],
            ),
            5,
        ),
        "J_LOAD_OPEN_HOOK": (
            _task174_hook_loop(
                "json.load(open('task174_load.json', 'r', encoding='utf-8'), "
                "object_hook=lambda o: pathlib.Path)"
            ),
            0,
        ),
        "J_LOAD_OPEN_NAMED": (
            _task174_hook_loop(
                "json.load(open('task174_load.json', 'r', encoding='utf-8'), "
                "object_hook=make)",
                setup=["def make(obj):", "    return pathlib.Path"],
            ),
            0,
        ),
        "J_LOAD_VAR_HOOK": (
            _task174_hook_loop(
                "json.load(f, object_hook=lambda o: pathlib.Path)",
                setup=["f = open('task174_load.json', encoding='utf-8')"],
            ),
            0,
        ),
    }
    for label, (lines, facts) in attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == facts, (label, len(proof.bindings), proof.rejections[:5])
        if facts:
            _assert_imported_member_unsupported(proof)
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert all(
            local.comp_target_receiver_authorized(store, store) is False
            for store in stores
        ), (label, [ast.unparse(store) for store in stores])
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task174_attack",
            tmp_path,
            label,
            expect_project=False,
        )


def test_task174_json_loader_nonlive_and_bounded_controls_distinguish_child(
    tmp_path: Path,
) -> None:
    """不能把 TypeError/AttributeError 硬写成 live，也不能让 bound 的 Unsupported
    变成假证明：重复/未知 kw、strict 非字面 bool、缺失 return、readonly query 回调、
    新增 pathlib annotation 与非 plain 回调均应 Unsupported，且 child 以 TypeError/
    AttributeError 失败、不写 evil（非 live）；allowed builtin int(dict) 回调的
    proof 是 proven 但 child TypeError（non-live，不能伪称 live）；cls 非 None 与
    json.load(变量) 的保守 Unsupported 在 child 实际可达 project 四表（proof+child
    区分可达性）。"""
    project, evil, _driver = _task173_package(tmp_path)
    _task174_load_file(tmp_path)
    nonlive: dict[str, tuple[list[str], str, int, str]] = {
        "N_DUP_KW": (
            [
                "import json",
                "def make(obj):",
                "    return pathlib.Path",
                "for x in {json.loads('{}', object_hook=make, **{'object_hook': make}): 1}:",
                "    pass",
                "[None for x.resolve in " + _TASK174_EVIL + "]",
            ],
            "unsupported",
            5,
            "TypeError",
        ),
        "N_UNKNOWN_KW": (
            [
                "import json",
                "for x in {json.loads('{}', object_hook=lambda o: o, default=lambda o: o): 1}:",
                "    pass",
                "[None for x.resolve in " + _TASK174_EVIL + "]",
            ],
            "unsupported",
            5,
            "TypeError",
        ),
        "N_STRICT_INT": (
            [
                "import json",
                "for x in {json.loads('{}', object_hook=lambda o: o, strict=1): 1}:",
                "    pass",
                "[None for x.resolve in " + _TASK174_EVIL + "]",
            ],
            "unsupported",
            5,
            "TypeError",
        ),
        "N_HELPER_NO_RETURN": (
            [
                "import json",
                "def make(obj):",
                "    pass",
                "for x in {json.loads('{}', object_hook=make): 1}:",
                "    pass",
                "[None for x.resolve in " + _TASK174_EVIL + "]",
            ],
            "unsupported",
            5,
            "AttributeError",
        ),
        "N_READONLY_QUERY": (
            [
                "import json",
                "def make(obj):",
                "    return duckdb.connect(':memory:').execute('SELECT 1').fetchone()",
                "for x in {json.loads('{}', object_hook=make): 1}:",
                "    pass",
                "[None for x.resolve in " + _TASK174_EVIL + "]",
            ],
            "unsupported",
            5,
            "AttributeError",
        ),
        "N_ANNOTATION_ONLY": (
            [
                "import json",
                "def make(obj) -> pathlib.Path:",
                "    return obj",
                "for x in {json.loads('{}', object_hook=make): 1}:",
                "    pass",
                "[None for x.resolve in " + _TASK174_EVIL + "]",
            ],
            "unsupported",
            5,
            "TypeError",
        ),
        "N_HOOK_INT_TYPERROR": (
            [
                "import json",
                "for x in {json.loads('{}', object_hook=lambda o: int(o)): 1}:",
                "    pass",
            ],
            "proven",
            5,
            "TypeError",
        ),
    }
    for label, (lines, status, facts, error) in nonlive.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == status, (label, proof.rejections[:5])
        assert len(proof.bindings) == facts, label
        if status == "unsupported":
            assert any("canonical imported object/member" in item for item in proof.rejections), (
                label,
                proof.rejections[:5],
            )
        mod = _task171_module_child(
            project, source, tmp_path / f"task174_nonlive_mod_{label}.duckdb"
        )
        ordinary = _task171_ordinary_child(
            project, source, tmp_path / f"task174_nonlive_ord_{label}.duckdb"
        )
        for tag, result in (("module", mod), ("ordinary", ordinary)):
            assert result["returncode"] != 0, (label, tag, result)
            assert result["tables"] is None, (label, tag, result)
            assert error in str(result.get("stderr", "")), (
                label,
                tag,
                result.get("stderr"),
            )
            assert "evil_written" not in str(result), (label, tag, result)

    reachable_safe: dict[str, tuple[list[str], int]] = {
        "C_CLS_DECODER": (
            [
                "import json",
                "d = json.loads('{}', cls=json.JSONDecoder)",
                "d['b'] = 2",
                "assert d['b'] == 2",
            ],
            5,
        ),
        "C_LOAD_VAR_NOHOOK": (
            [
                "import json",
                "f = open('task174_load.json', encoding='utf-8')",
                "d = json.load(f)",
                "d['b'] = 2",
                "assert d['b'] == 2",
            ],
            0,
        ),
    }
    for label, (lines, facts) in reachable_safe.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == facts, label
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task174_safe_unsupported",
            tmp_path,
            label,
            expect_project=True,
        )


def test_task174_json_loader_plain_controls_stay_proven(tmp_path: Path) -> None:
    """有界合法回调/参数必须有实正例，不能靠全面禁止 JSON 或普通 kwargs 降 coverage：
    plain literal 无 hook、Name/模块 alias、一元 lambda/helper 返回 parameter 或
    literal/collection、canonical builtin 数据构造器、cls=None/strict bool、literal
    **mapping、lambda 默认值、list/tuple(generator)、json.load(open(...))、reversed
    迭代与 for/dict key 保持 proven+facts=5，并真实隔离执行 project 四表（非 evil）。"""
    project, evil, _driver = _task173_package(tmp_path)
    _task174_load_file(tmp_path)
    controls: dict[str, list[str]] = {
        "P_LITERAL_LOOP": [
            "import json",
            "d = json.loads('{}')",
            "d['b'] = 2",
            "assert d['b'] == 2",
            "total = 0",
            "for k in {json.loads('1'): 1}:",
            "    total += k",
            "assert total == 1",
        ],
        "P_FROM_IMPORT_ALIAS": [
            "from json import loads as L",
            "d = L('{}')",
            "d['b'] = 2",
            "assert d['b'] == 2",
        ],
        "P_MODULE_ALIAS": [
            "import json as J",
            "d = J.loads('{}')",
            "d['b'] = 2",
            "assert d['b'] == 2",
        ],
        "P_LAMBDA_PARAM": [
            "import json",
            "d = json.loads('{}', object_hook=lambda o: o)",
            "d['b'] = 2",
            "assert d['b'] == 2",
        ],
        "P_BUILTIN_CALLBACKS": [
            "import json",
            "s = json.loads('{}', object_hook=lambda o: 'k')",
            "assert s == 'k'",
            "x = json.loads('{}', object_hook=str)",
            "assert x == '{}'",
            "f = json.loads('1.5', parse_float=float)",
            "assert f == 1.5",
            "i = json.loads('7', parse_int=int)",
            "assert i == 7",
            "c = json.loads('NaN', parse_constant=str)",
            "assert c == 'NaN'",
            "pairs = json.loads('{}', object_pairs_hook=list)",
            "assert pairs == []",
            "t = json.loads('{}', object_hook=tuple)",
            "assert t == ()",
        ],
        "P_HELPER_ANNOTATED": [
            "import json",
            "def ident(obj: dict) -> dict:",
            "    return obj",
            "d = json.loads('{}', object_hook=ident)",
            "d['b'] = 2",
            "assert d['b'] == 2",
        ],
        "P_HELPER_LOCAL": [
            "import json",
            "def pair(obj):",
            "    p = obj",
            "    return (p, 1)",
            "r = json.loads('{}', object_hook=pair)",
            "assert r == ({}, 1)",
        ],
        "P_HELPER_LITERAL_GEN": [
            "import json",
            "def pick(obj):",
            "    return 7",
            "n = json.loads('{}', object_hook=pick)",
            "assert n == 7",
            "def keys(obj):",
            "    return tuple(x for x in obj)",
            "t = json.loads('{}', object_hook=keys)",
            "assert t == ()",
        ],
        "P_CLS_STRICT_STAR": [
            "import json",
            "d = json.loads('{}', cls=None, strict=True)",
            "d['b'] = 2",
            "assert d['b'] == 2",
            "e = json.loads('{}', **{'object_hook': lambda o: o, 'cls': None, 'strict': False})",
            "e['b'] = 2",
            "assert e['b'] == 2",
            "m = json.loads('{}', **{'object_hook': lambda o: 'k'})",
            "assert m == 'k'",
            "z = json.loads('{}', **{})",
            "assert z == {}",
        ],
        "P_LOAD_OPEN": [
            "import json",
            "d = json.load(open('task174_load.json', 'r', encoding='utf-8'))",
            "d['b'] = 2",
            "assert d['b'] == 2",
        ],
        "P_LOAD_ALIAS": [
            "from json import load as L",
            "d = L(open('task174_load.json', encoding='utf-8'))",
            "d['b'] = 2",
            "assert d['b'] == 2",
        ],
        "P_REVERSED": [
            "import json",
            "total = 0",
            "for x in reversed({json.loads('1', parse_int=int): 1, json.loads('2', parse_int=int): 2}):",
            "    total += x",
            "assert total == 3",
        ],
        "P_LAMBDA_DEFAULT": [
            "import json",
            "n = json.loads('{}', object_hook=lambda o, extra=7: extra)",
            "assert n == 7",
        ],
        "P_LIST_GEN": [
            "import json",
            "n = json.loads('{}', object_hook=lambda o: list(x for x in o))",
            "assert n == []",
        ],
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        calls = _task174_loader_calls(scope.tree)
        assert calls and all(local._plain(call, None) for call in calls), label
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task174_control",
            tmp_path,
            label,
            expect_project=True,
        )


# --------------------------------------------------------------------------- #
# 27. task-175 回修：命名 JSON 回调的定义域词法归属（default/free 不借调用点 env）
# --------------------------------------------------------------------------- #
def _task175_control_loop(
    call: str, setup: list[str], expected_total: int
) -> list[str]:
    return [
        *setup,
        "import json",
        "total = 0",
        "for x in {" + call + ": 1}:",
        "    total += x",
        f"assert total == {expected_total}",
    ]


def test_task175_callback_definition_scope_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-175 REJECT 主证：命名 callback 的 default 实参与自由变量只在真实定义
    lexical chain 解析，绝不能把调用点 helper 同名形参 env 当 closure。覆盖 DEREF：
    lambda/def 默认值、kwonly/posonly 默认值、lambda/def 自由变量、nested outer 定义与
    module/outer/bare 同名反例；每例 proof 必须 Unsupported/facts=5、comp target 未获
    plain 授权（imported-member 拒绝），且同一 proof 源在 module-form 与 ordinary -I
    child 仍 rc=0 写 evil_written（证明攻击形状 live、不是被别的错误掩盖）。"""
    project, evil, _driver = _task173_package(tmp_path)
    attacks: dict[str, list[str]] = {
        "LX1_lambda_default": _task174_hook_loop(
            "f(1)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "hook = lambda o, m=a: m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "LX2_def_default": _task174_hook_loop(
            "f(1)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "def hook(o, m=a):",
                "    return m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "LX3_lambda_kwonly_default": _task174_hook_loop(
            "f(1)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "hook = lambda o, *, m=a: m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "LX5_lambda_freevar": _task174_hook_loop(
            "f(1)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "hook = lambda o: a",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "LX6_def_freevar": _task174_hook_loop(
            "f(1)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "def hook(o):",
                "    return a",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "LX7_lambda_posonly_default": _task174_hook_loop(
            "f(1)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "hook = lambda o, m=a, /: m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "LX9_nested_outer_lambda_default": _task174_hook_loop(
            "outer()",
            setup=[
                "import pathlib",
                "def outer():",
                "    a = pathlib.Path",
                "    hook = lambda o, m=a: m",
                "    def f(a):",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(1)",
            ],
        ),
        "LX10_nested_outer_def_freevar": _task174_hook_loop(
            "outer()",
            setup=[
                "import pathlib",
                "def outer():",
                "    a = pathlib.Path",
                "    def hook(o):",
                "        return a",
                "    def f(a):",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(1)",
            ],
        ),
        "LX11_nested_outer_kwonly_default": _task174_hook_loop(
            "outer()",
            setup=[
                "import pathlib",
                "def outer():",
                "    a = pathlib.Path",
                "    hook = lambda o, *, m=a: m",
                "    def f(a):",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(1)",
            ],
        ),
        "LX12_module_inner_same_name_plain": _task174_hook_loop(
            "json.loads('{}', object_hook=hook)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "def g():",
                "    a = 1",
                "hook = lambda o: a",
            ],
        ),
        "LX13_nested_inner_same_name_plain": _task174_hook_loop(
            "outer()",
            setup=[
                "import pathlib",
                "def outer():",
                "    a = pathlib.Path",
                "    def g():",
                "        a = 1",
                "    hook = lambda o: a",
                "    def f(a):",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(1)",
            ],
        ),
        "LX14_module_default_inner_plain_caller": _task174_hook_loop(
            "f(1)",
            setup=[
                "import pathlib",
                "a = pathlib.Path",
                "def g():",
                "    a = 1",
                "hook = lambda o, m=a: m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
    }
    for label, lines in attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings), proof.rejections[:5])
        _assert_imported_member_unsupported(proof)
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert stores, label
        assert all(
            local.comp_target_receiver_authorized(store, store) is False
            for store in stores
        ), (label, [ast.unparse(store) for store in stores])
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task175_attack",
            tmp_path,
            label,
            expect_project=False,
        )


def test_task175_callback_lexical_controls_stay_proven(tmp_path: Path) -> None:
    """不把命名回调/闭包一律禁掉：module 常量 default/free、同名 caller 参数存在时仍按
    真实定义域 7 证明；同 owner env 一致的命名 lambda/def capture、module 常量 tuple/
    dict 捕获、inline lambda helper capture 与 nested outer 常量都保持 proven+facts=5，
    且 module/ordinary child 写 project 四表（非 evil）。"""
    project, evil, _driver = _task173_package(tmp_path)
    controls: dict[str, list[str]] = {
        "P1_module_default_caller": _task175_control_loop(
            "f(1)",
            [
                "a = 7",
                "hook = lambda o, m=a: m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            7,
        ),
        "P2_module_free_caller": _task175_control_loop(
            "f(1)",
            [
                "a = 7",
                "hook = lambda o: a",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            7,
        ),
        "P3_module_def_default_caller": _task175_control_loop(
            "f(1)",
            [
                "a = 7",
                "def hook(o, m=a):",
                "    return m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            7,
        ),
        "P4_module_def_free_caller": _task175_control_loop(
            "f(1)",
            [
                "a = 7",
                "def hook(o):",
                "    return a",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            7,
        ),
        "P5_same_owner_lambda_default": _task175_control_loop(
            "f(1)",
            [
                "def f(a):",
                "    hook = lambda o, m=a: m",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P6_same_owner_lambda_free": _task175_control_loop(
            "f(1)",
            [
                "def f(a):",
                "    hook = lambda o: a",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P7_same_owner_def_default": _task175_control_loop(
            "f(1)",
            [
                "def f(a):",
                "    def hook(o, m=a):",
                "        return m",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P8_inline_f_default": _task175_control_loop(
            "f(1)",
            [
                "a = 7",
                "def f(a):",
                "    return json.loads('{}', object_hook=lambda o, m=a: m)",
            ],
            1,
        ),
        "P9_module_tuple_capture": _task175_control_loop(
            "f(1)",
            [
                "a = (1, 2)",
                "hook = lambda o, m=a[0]: m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P10_module_dict_capture": _task175_control_loop(
            "f(1)",
            [
                "a = {'k': 1}",
                "hook = lambda o: a['k']",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P11_nested_outer_const": _task175_control_loop(
            "outer()",
            [
                "def outer():",
                "    a = 7",
                "    hook = lambda o, m=a: m",
                "    def f(a):",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(1)",
            ],
            7,
        ),
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, label
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        for_node = next(
            node for node in ast.walk(scope.tree) if isinstance(node, ast.For)
        )
        assert local._for_iter_plain(for_node) is True, label
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task175_control",
            tmp_path,
            label,
            expect_project=True,
        )


def test_task175_callback_closure_owner_and_bounded_matrix() -> None:
    """AST-only 矩阵：同样多 default/free 形态在 caller env 同名 a=1 下必须按真实定义域
    判定；module global constant 的 tuple/dict capture 与同 owner env 一致 capture 保持
    正例；forward/conditional/rebound/global/nonlocal/mutation alias/escape/未解析 outer
    参数/跨 scope 同名 plain 等 closure source 均 bounded Unsupported（不以 depth 失败为
    依据）。所有用例只 parse AST/静态证明，不 exec 任何攻击/evil 源。"""
    def plain(
        lines: list[str],
        *,
        caller_env: tuple[str, ...] = ("a",),
        hook_mode: str | None = None,
    ) -> bool:
        source = _task174_src(lines)
        tree = _parse(source, "task175_scope_matrix.py")
        scope = ro_ast._Scope.build(tree, "task175_scope_matrix.py")
        ctx = ro_ast._provenance_sets(scope)[0]
        calls = [
            call for call in _task174_loader_calls(tree)
            if isinstance(call.func, ast.Attribute) and call.func.attr == "loads"
        ]
        assert len(calls) == 1, (source, len(calls))
        env: dict[str, ast.expr | None] = {
            name: ast.Constant(value=1) for name in caller_env
        }
        if hook_mode == "same":
            env["hook"] = next(
                node for node in ast.walk(tree) if isinstance(node, ast.Lambda)
            )
        elif hook_mode == "other":
            env["hook"] = ast.parse("lambda o: o").body[0].value
        return ro_ast._provenance_plain(calls[0], ctx, env)

    def base(setup: list[str]) -> list[str]:
        return [
            *setup,
            "import json",
            "def f(a):",
            "    return json.loads('{}', object_hook=hook)",
        ]

    cases: dict[str, tuple[list[str], bool, dict]] = {
        "M01_lambda_default_path": (
            base(["import pathlib", "a = pathlib.Path", "hook = lambda o, m=a: m"]),
            False,
            {},
        ),
        "M02_def_default_path": (
            base([
                "import pathlib",
                "a = pathlib.Path",
                "def hook(o, m=a):",
                "    return m",
            ]),
            False,
            {},
        ),
        "M03_kwonly_path": (
            base(["import pathlib", "a = pathlib.Path", "hook = lambda o, *, m=a: m"]),
            False,
            {},
        ),
        "M04_posonly_path": (
            base(["import pathlib", "a = pathlib.Path", "hook = lambda o, m=a, /: m"]),
            False,
            {},
        ),
        "M05_lambda_free_path": (
            base(["import pathlib", "a = pathlib.Path", "hook = lambda o: a"]),
            False,
            {},
        ),
        "M06_def_free_path": (
            base([
                "import pathlib",
                "a = pathlib.Path",
                "def hook(o):",
                "    return a",
            ]),
            False,
            {},
        ),
        "M07_module_plain_default": (
            base(["a = 7", "hook = lambda o, m=a: m"]),
            True,
            {},
        ),
        "M08_module_plain_free": (
            base(["a = 7", "hook = lambda o: a"]),
            True,
            {},
        ),
        "M09_module_tuple_default": (
            base(["a = (1, 2)", "hook = lambda o, m=a[0]: m"]),
            True,
            {},
        ),
        "M10_module_dict_free": (
            base(["a = {'k': 1}", "hook = lambda o: a['k']"]),
            True,
            {},
        ),
        "M11_module_plain_inner_path": (
            base([
                "a = 7",
                "def g():",
                "    a = pathlib.Path",
                "hook = lambda o: a",
            ]),
            True,
            {},
        ),
        "M12_module_path_inner_plain": (
            base([
                "import pathlib",
                "a = pathlib.Path",
                "def g():",
                "    a = 7",
                "hook = lambda o: a",
            ]),
            False,
            {},
        ),
        "M13_forward_default": (
            base(["hook = lambda o, m=a: m", "a = 7"]),
            False,
            {},
        ),
        "M14_conditional_binding": (
            base([
                "cond = True",
                "if cond:",
                "    a = 7",
                "hook = lambda o, m=a: m",
            ]),
            False,
            {},
        ),
        "M15_rebound": (
            base(["a = 7", "a = 8", "hook = lambda o, m=a: m"]),
            False,
            {},
        ),
        "M16_mutation_alias": (
            base([
                "a = {'k': 1}",
                "b = a",
                "b['k'] = pathlib.Path",
                "hook = lambda o: a['k']",
            ]),
            False,
            {},
        ),
        "M17_escape_call": (
            base([
                "a = {'k': 1}",
                "def mut(x):",
                "    x['k'] = pathlib.Path",
                "mut(a)",
                "hook = lambda o: a['k']",
            ]),
            False,
            {},
        ),
        "M18_outer_param_unresolved": (
            [
                "import json",
                "def outer(a):",
                "    hook = lambda o, m=a: m",
                "    def f(x):",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(1)",
            ],
            False,
            {},
        ),
        "M19_unbound_cross_scope_plain": (
            base(["def g():", "    x = 7", "hook = lambda o: x"]),
            False,
            {},
        ),
        "M20_inline_local_positive": (
            [
                "import json",
                "def f(a):",
                "    return json.loads('{}', object_hook=lambda o, m=a: m)",
                "for x in {f(1): 1}:",
                "    pass",
            ],
            True,
            {},
        ),
        "M21_inline_module_cross_path": (
            [
                "import json",
                "import pathlib",
                "a = pathlib.Path",
                "def g():",
                "    a = 7",
                "for x in {json.loads('{}', object_hook=lambda o: a): 1}:",
                "    pass",
            ],
            False,
            {"caller_env": ()},
        ),
        "M22_named_env_hook_mismatch": (
            base(["a = 7", "hook = lambda o, m=a: m"]),
            False,
            {"hook_mode": "other"},
        ),
        "M23_global_decl": (
            [
                "import json",
                "def outer():",
                "    global a",
                "    a = 7",
                "    hook = lambda o, m=a: m",
                "    def f(x):",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(1)",
            ],
            False,
            {},
        ),
        "M24_nonlocal_decl": (
            [
                "import json",
                "def outer():",
                "    a = 7",
                "    def mid():",
                "        nonlocal a",
                "        a = 8",
                "        hook = lambda o, m=a: m",
                "        def f(x):",
                "            return json.loads('{}', object_hook=hook)",
                "        return f(1)",
                "    return mid()",
            ],
            False,
            {},
        ),
        "M25_inline_module_dict_positive": (
            [
                "import json",
                "a = {'k': 1}",
                "d = json.loads('{}', object_hook=lambda o: a['k'])",
                "assert d == 1",
            ],
            True,
            {"caller_env": ()},
        ),
        "M26_same_owner_env_consistent": (
            [
                "import json",
                "def f(a):",
                "    hook = lambda o, m=a: m",
                "    return json.loads('{}', object_hook=hook)",
            ],
            True,
            {"hook_mode": "same"},
        ),
        "M27_same_owner_env_mismatch": (
            [
                "import json",
                "def f(a):",
                "    hook = lambda o, m=a: m",
                "    return json.loads('{}', object_hook=hook)",
            ],
            False,
            {"hook_mode": "other"},
        ),
    }
    for label, (lines, expected, kwargs) in cases.items():
        assert plain(lines, **kwargs) is expected, label

# --------------------------------------------------------------------------- #
# 28. task-176 回修：JSON 回调 same-owner capture mutation 与 class 默认作用域
#     review-176 反例 + 2026-12-15 lead 两 proof（same-owner list/dict mutation、
#     class body default class a=Path）→ 修后 Unsupported+facts5+双 child evil；
#     正例（module 常量、same-owner 未变 capture、class method callback、class body
#     无 hook json）保持 proven+facts5+project。
# --------------------------------------------------------------------------- #
def _task176_attack_loop(
    call: str, setup: list[str], *, key: str = "z"
) -> list[str]:
    return [
        *setup,
        "import json",
        "for " + key + " in {" + call + ": 1}:",
        "    pass",
        "[None for " + key + ".resolve in " + _TASK174_EVIL + "]",
    ]


def test_task176_capture_mutation_and_class_default_attacks_are_unsupported_and_live(
    tmp_path: Path,
) -> None:
    """review-176 / lead 两 proof：same-owner caller env 的本地 List/Dict（named/inline/
    default/index/before-after mutation）与 class-body lambda/def 默认值都曾被当 plain；
    修后每例 proof 必须 Unsupported+facts5+imported-member 未授权，comp target 未获
    plain 授权，且同一 proof 源在 module-form 与 ordinary -I child 仍 rc=0 写 evil。
    额外覆盖 helper 实参携带 Path 容器、param rebind、call alias、module `y = x` 被
    same-owner 本地 x shadow，以及外部 module/outer callback 在 class body 调用时不可
    借 class base env；这些不是把 JSON/回调一刀切禁掉（正例见下一测试）。"""
    project, evil, _driver = _task173_package(tmp_path)
    attacks: dict[str, list[str]] = {
        "S10a_list_local_named": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = [1]",
                "    hook = lambda o: x[0]",
                "    x[0] = pathlib.Path",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "S10b_dict_local_inline": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = {'k': 1}",
                "    x['k'] = pathlib.Path",
                "    return json.loads('{}', object_hook=lambda o: x['k'])",
            ],
        ),
        "S10c_list_local_inline": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = [1]",
                "    x[0] = pathlib.Path",
                "    return json.loads('{}', object_hook=lambda o: x[0])",
            ],
        ),
        "S10d_dict_local_named": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = {'k': 1}",
                "    hook = lambda o: x['k']",
                "    x['k'] = pathlib.Path",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "S10e_dict_before_def": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = {'k': 1}",
                "    x['k'] = pathlib.Path",
                "    hook = lambda o: x['k']",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "S10f_list_default_capture": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = [1]",
                "    x[0] = pathlib.Path",
                "    return json.loads('{}', object_hook=lambda o, m=x: m[0])",
            ],
        ),
        "S10g_named_default_dict": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = {'k': 1}",
                "    hook = lambda o, m=x: m['k']",
                "    x['k'] = pathlib.Path",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "S10i_helper_actual_path_list": _task176_attack_loop(
            "outer([pathlib.Path])",
            [
                "import pathlib",
                "def outer(a):",
                "    return json.loads('{}', object_hook=lambda o: a[0])",
            ],
        ),
        "S10k_rebound_list": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = [1]",
                "    hook = lambda o: x[0]",
                "    x = [pathlib.Path]",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "A_param_rebind_list": _task176_attack_loop(
            "outer([1])",
            [
                "import pathlib",
                "def outer(a):",
                "    hook = lambda o: a[0]",
                "    a = [pathlib.Path]",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "A_helper_make_call_alias": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def make():",
                "    return [pathlib.Path]",
                "def outer():",
                "    x = make()",
                "    hook = lambda o, m=x: m[0]",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "CLASS_inline_default_direct": [
            "import json",
            "import pathlib",
            "a = 7",
            "class C:",
            "    a = pathlib.Path",
            "    for y in {json.loads('{}', object_hook=lambda o, m=a: m): 1}:",
            "        pass",
            "    y.resolve = " + _TASK171_EVIL,
        ],
        "CLASS_named_default_direct": [
            "import json",
            "import pathlib",
            "a = 7",
            "class C:",
            "    a = pathlib.Path",
            "    hook = lambda o, m=a: m",
            "    for y in {json.loads('{}', object_hook=hook): 1}:",
            "        pass",
            "    y.resolve = " + _TASK171_EVIL,
        ],
        "CLASS_def_default_direct": [
            "import json",
            "import pathlib",
            "a = 7",
            "class C:",
            "    a = pathlib.Path",
            "    def hook(o, m=a):",
            "        return m",
            "    for y in {json.loads('{}', object_hook=hook): 1}:",
            "        pass",
            "    y.resolve = " + _TASK171_EVIL,
        ],
        "CLASS_nested_class_a_default": [
            "import json",
            "import pathlib",
            "a = 7",
            "def outer():",
            "    a = 1",
            "    class C:",
            "        a = pathlib.Path",
            "        for y in {json.loads('{}', object_hook=lambda o, m=a: m): 1}:",
            "            pass",
            "        y.resolve = " + _TASK171_EVIL,
            "outer()",
        ],
        "EXT_module_hook_class_local_path": [
            "import json",
            "import pathlib",
            "a = pathlib.Path",
            "hook = lambda o, m=a: m",
            "class C:",
            "    a = 7",
            "    for y in {json.loads('{}', object_hook=hook): 1}:",
            "        pass",
            "    y.resolve = " + _TASK171_EVIL,
        ],
        "EXT_outer_hook_class_local_path": [
            "import json",
            "import pathlib",
            "def outer():",
            "    a = pathlib.Path",
            "    hook = lambda o, m=a: m",
            "    class C:",
            "        a = 7",
            "        for y in {json.loads('{}', object_hook=hook): 1}:",
            "            pass",
            "        y.resolve = " + _TASK171_EVIL,
            "outer()",
        ],
        # module `y = x` 读取 module x=Path；helper 本地 x=7 不得作为 base env shadow。
        "H_named_shadow_base": _task176_attack_loop(
            "f(7)",
            [
                "import pathlib",
                "x = pathlib.Path",
                "y = x",
                "def f(x):",
                "    hook = lambda o: y",
                "    return json.loads('{}', object_hook=hook)",
            ],
        ),
        "H_inline_shadow_base": _task176_attack_loop(
            "f(7)",
            [
                "import pathlib",
                "x = pathlib.Path",
                "y = x",
                "def f(x):",
                "    return json.loads('{}', object_hook=lambda o: y)",
            ],
        ),
        "H_outer_shadow_base": _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "a = pathlib.Path",
                "def outer():",
                "    x = a",
                "    y = x",
                "    def f(x):",
                "        hook = lambda o: y",
                "        return json.loads('{}', object_hook=hook)",
                "    return f(7)",
            ],
        ),
    }
    for label, lines in attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        _assert_imported_member_unsupported(proof)
        scope = _task167_scope(source)
        local = _task171_local_facts(scope)
        stores = _task171_comp_stores(scope)
        assert all(
            local.comp_target_receiver_authorized(store, store) is False
            for store in stores
        ), (label, [ast.unparse(store) for store in stores])
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task176_attack",
            tmp_path,
            label,
            expect_project=False,
        )


def test_task176_capture_mutation_bounded_and_entry_guarded_shapes(tmp_path: Path) -> None:
    """补充反例：late-after-json mutation 只需 bounded 拒绝（child 不写 evil 即可）；
    helper 形参下标写/别名写与 list() call alias 后 append 由 entry-preflight 或新
    capture 证明拒绝；未定义 unknown call alias 以 Unsupported/NameError 证明 fail closed。
    不把 facts0 的 entry-preflight 拒绝冒充回调 closure 语义证明。"""
    project, evil, _driver = _task173_package(tmp_path)
    live_attacks: dict[str, tuple[list[str], int]] = {
        "S10h_helper_param_subscript_mut": (
            _task176_attack_loop(
                "outer([1])",
                [
                    "import pathlib",
                    "def outer(a):",
                    "    hook = lambda o: a[0]",
                    "    a[0] = pathlib.Path",
                    "    return json.loads('{}', object_hook=hook)",
                ],
            ),
            0,
        ),
        "A_alias_b_mut": (
            _task176_attack_loop(
                "outer([1])",
                [
                    "import pathlib",
                    "def outer(a):",
                    "    b = a",
                    "    hook = lambda o: a[0]",
                    "    b[0] = pathlib.Path",
                    "    return json.loads('{}', object_hook=hook)",
                ],
            ),
            5,
        ),
        "A_call_alias_plain_list_append": (
            _task176_attack_loop(
                "outer()",
                [
                    "import pathlib",
                    "def outer():",
                    "    x = list()",
                    "    hook = lambda o: x[0]",
                    "    x.append(pathlib.Path)",
                    "    return json.loads('{}', object_hook=hook)",
                ],
            ),
            5,
        ),
    }
    for label, (lines, expected_facts) in live_attacks.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == "unsupported", (label, proof.rejections[:5])
        assert len(proof.bindings) == expected_facts, (label, len(proof.bindings))
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task176_bounded",
            tmp_path,
            label,
            expect_project=False,
        )
    late_source = _task170_source(
        _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = [1]",
                "    hook = lambda o: x[0]",
                "    r = json.loads('{}', object_hook=hook)",
                "    x[0] = pathlib.Path",
                "    return r",
            ],
        )
    )
    (project / "scripts" / "rebuild_probe.py").write_text(late_source, encoding="utf-8")
    late_proof = _schema_proof(project, late_source)
    assert late_proof.status == "unsupported", late_proof.rejections[:5]
    assert len(late_proof.bindings) == 5, len(late_proof.bindings)
    _assert_imported_member_unsupported(late_proof)
    late_mod = _task171_module_child(
        project, late_source, tmp_path / "task176_late_mod.duckdb"
    )
    assert late_mod["tables"] != ["evil_written"], late_mod
    unknown_source = _task170_source(
        _task176_attack_loop(
            "outer()",
            [
                "import pathlib",
                "def outer():",
                "    x = make()",
                "    hook = lambda o, m=x: m",
                "    return json.loads('{}', object_hook=hook)",
            ],
        )
    )
    (project / "scripts" / "rebuild_probe.py").write_text(unknown_source, encoding="utf-8")
    unknown_proof = _schema_proof(project, unknown_source)
    assert unknown_proof.status == "unsupported", unknown_proof.rejections[:5]
    unknown_mod = _task171_module_child(
        project, unknown_source, tmp_path / "task176_unknown_mod.duckdb"
    )
    assert unknown_mod["returncode"] == 1, unknown_mod
    assert unknown_mod["tables"] != ["evil_written"], unknown_mod


def test_task176_capture_scope_positive_controls_stay_proven(tmp_path: Path) -> None:
    """same-owner capture 修复不能全面拒绝 caller env：module 常量 default/free、
    same-owner lambda/def 常量 capture、未 mutation 的字面 dict/tuple/list actual 与
    local dict/tuple capture、未使用 caller local 被 mutation、class 方法体 lambda/def
    callback、class body 无 hook 的普通 JSON 都必须 proven+facts5，且 module/ordinary
    child 写 project 四表（非 evil）。"""
    project, evil, _driver = _task173_package(tmp_path)
    controls: dict[str, list[str]] = {
        "P_module_default_caller": _task175_control_loop(
            "f(1)",
            [
                "a = 7",
                "hook = lambda o, m=a: m",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            7,
        ),
        "P_module_free_caller": _task175_control_loop(
            "f(1)",
            [
                "a = 7",
                "hook = lambda o: a",
                "def f(a):",
                "    return json.loads('{}', object_hook=hook)",
            ],
            7,
        ),
        "P_same_owner_lambda_default": _task175_control_loop(
            "f(1)",
            [
                "def f(a):",
                "    hook = lambda o, m=a: m",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_same_owner_lambda_free": _task175_control_loop(
            "f(1)",
            [
                "def f(a):",
                "    hook = lambda o: a",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_same_owner_def_default": _task175_control_loop(
            "f(1)",
            [
                "def f(a):",
                "    def hook(o, m=a):",
                "        return m",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_same_owner_unmutated_dict": _task175_control_loop(
            "f()",
            [
                "def f():",
                "    x = {'k': 1}",
                "    hook = lambda o: x['k']",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_same_owner_unmutated_tuple": _task175_control_loop(
            "f()",
            [
                "def f():",
                "    x = (1, 2)",
                "    hook = lambda o: x[0]",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_same_owner_def_dict_default": _task175_control_loop(
            "f()",
            [
                "def f():",
                "    x = {'k': 1}",
                "    def hook(o, m=x):",
                "        return m['k']",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_unused_mutated_caller_named": _task175_control_loop(
            "f(1)",
            [
                "import pathlib",
                "def f(a):",
                "    x = [1]",
                "    x[0] = pathlib.Path",
                "    hook = lambda o, m=a: m",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_unused_mutated_caller_inline": _task175_control_loop(
            "f(1)",
            [
                "import pathlib",
                "def f(a):",
                "    x = [1]",
                "    x[0] = pathlib.Path",
                "    return json.loads('{}', object_hook=lambda o, m=a: m)",
            ],
            1,
        ),
        "P_literal_tuple_actual": _task175_control_loop(
            "f((1, 2))",
            [
                "def f(a):",
                "    hook = lambda o: a[0]",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_literal_dict_actual": _task175_control_loop(
            "f({'k': 1})",
            [
                "def f(a):",
                "    hook = lambda o: a['k']",
                "    return json.loads('{}', object_hook=hook)",
            ],
            1,
        ),
        "P_literal_list_actual": _task175_control_loop(
            "f([7])",
            [
                "def f(a):",
                "    hook = lambda o: a[0]",
                "    return json.loads('{}', object_hook=hook)",
            ],
            7,
        ),
        "P_class_method_lambda": [
            "import json",
            "class C:",
            "    def run(self, a):",
            "        return json.loads('{}', object_hook=lambda o, m=a: m)",
            "total = 0",
            "for x in {C().run(1): 1}:",
            "    total += x",
            "assert total == 1",
        ],
        "P_class_method_def_helper": [
            "import json",
            "class C:",
            "    def run(self, a):",
            "        def hook(o, m=a):",
            "            return m",
            "        return json.loads('{}', object_hook=hook)",
            "total = 0",
            "for x in {C().run(1): 1}:",
            "    total += x",
            "assert total == 1",
        ],
        "P_class_body_standard_json_no_hook": [
            "import json",
            "class C:",
            "    val = json.loads('{}')",
            "assert C.val == {}",
        ],
    }
    for label, lines in controls.items():
        source = _task170_source(lines)
        (project / "scripts" / "rebuild_probe.py").write_text(source, encoding="utf-8")
        proof = _schema_proof(project, source)
        assert proof.status == STATUS_PROVEN, (label, proof.rejections[:5])
        assert len(proof.bindings) == 5, (label, len(proof.bindings))
        _task172_assert_live_and_bytes(
            project,
            evil,
            source,
            "task176_control",
            tmp_path,
            label,
            expect_project=True,
        )
