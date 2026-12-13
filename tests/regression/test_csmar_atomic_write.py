"""CSMAR 三个导入脚本的原子写与默认只读保护回归（reports/211 I3c）。

事故链：三个 CSMAR 导入脚本在切换前都是
1. dry-run 也会先 init_duckdb_schema（默认路径产生 DDL）；
2. 备份在 exclusive_update 之外、写完前不校验可读性/行数；
3. 多表写入用 write_connection 逐表自动提交 —— 后面的表失败时前面的表已落库；
4. 没有 after=before-before_source+len(data) 与 fetch_batch 实数校验；
5. 空表、空 report_date、重复主键都可能把 csmar 行删掉后写 0 行。

本文件只用**隔离临时库**（schema 模板复制件）与真实 DuckDB 事务验证以上五点，
不 mock 事务、不触碰正式库。每个用例的参数化覆盖三个脚本各自的目标表/字段配置。
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from app.core.storage.cold_archive_guard import ColdArchiveTableError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = PROJECT_ROOT / "scripts"

MODULE_NAMES = (
    "import_csmar_indicator_supplement",
    "import_csmar_statement_items",
    "import_csmar_tables_full",
)


def _load_module(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_vd_csmar_atomic_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _case_for(name: str) -> SimpleNamespace:
    module = _load_module(name)
    if name == "import_csmar_indicator_supplement":
        first, second = module.SPECS[0], module.SPECS[1]
        return SimpleNamespace(
            name=name, module=module,
            table=first["table"], fields=list(first["map"].values()),
            second_table=second["table"], second_fields=list(second["map"].values()),
        )
    if name == "import_csmar_statement_items":
        first, second = "csmar_balance_items", "csmar_income_items"
        return SimpleNamespace(
            name=name, module=module,
            table=first, fields=module.TABLE_FIELDS[first][:2],
            second_table=second, second_fields=module.TABLE_FIELDS[second][:2],
        )
    first, second = "csmar_fi_t1", "csmar_fi_t8"
    return SimpleNamespace(
        name=name, module=module,
        table=first, fields=["F050101B"],
        second_table=second, second_fields=["F050101B"],
    )


@pytest.fixture(params=MODULE_NAMES, ids=lambda item: item.removeprefix("import_"))
def case(request: pytest.FixtureRequest) -> SimpleNamespace:
    return _case_for(request.param)


def _create_table(
    store, table: str, fields: list[str], *, omit: frozenset[str] = frozenset()
) -> None:
    parts = ["stock_code VARCHAR NOT NULL", "report_date DATE NOT NULL"]
    parts += [f"{field} DOUBLE" for field in fields if field not in omit]
    for column, declaration in (
        ("source", "source VARCHAR NOT NULL"),
        ("fetch_time", "fetch_time TIMESTAMP"),
        ("batch_id", "batch_id VARCHAR"),
    ):
        if column not in omit:
            parts.append(declaration)
    parts.append("PRIMARY KEY (stock_code, report_date)")
    with store.write_connection() as connection:
        connection.execute(f"CREATE TABLE {table} ({', '.join(parts)})")


def _seed(store, table: str, fields: list[str], rows: list[dict]) -> int:
    column_sql = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    with store.write_connection() as connection:
        for row in rows:
            connection.execute(
                f"INSERT INTO {table} (stock_code, report_date, {column_sql}, source, fetch_time) "
                f"VALUES (?, ?, {placeholders}, ?, ?)",
                [row["stock_code"], row["report_date"], *[row.get(field) for field in fields],
                 row["source"], pd.Timestamp("2026-01-01")],
            )
    return len(rows)


def _frame(fields: list[str], rows: list[dict]) -> pd.DataFrame:
    records = []
    for row in rows:
        record = {"stock_code": row["stock_code"], "report_date": pd.Timestamp(row["report_date"])}
        record.update({field: row.get(field) for field in fields})
        records.append(record)
    return pd.DataFrame(records)


def _prepared(module, table: str, fields: list[str], frame: pd.DataFrame, digest: str):
    return [(table, fields, frame, digest)]


def _digest(seed_text: str) -> str:
    return hashlib.sha256(seed_text.encode("utf-8")).hexdigest()


def _count(store, sql: str, params: list | None = None) -> int:
    return int(store.read_query(sql, params or [])[0]["n"])


# ─── 1. dry-run 先于任何 DB 构造/schema 初始化 ────────────────────────────


def test_dry_run_returns_before_store_or_schema_init(case: SimpleNamespace) -> None:
    tree = ast.parse(Path(case.module.__file__).read_text(encoding="utf-8"))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    dry_run_index = None
    forbidden: list[tuple[int, str]] = []
    for index, statement in enumerate(main.body):
        if (
            isinstance(statement, ast.If)
            and _is_negative_yes_guard(statement.test)
            and any(isinstance(child, ast.Return) for child in ast.walk(statement))
        ):
            dry_run_index = index
        for child in ast.walk(statement):
            if isinstance(child, ast.Call) and _call_name(child) in {"DuckDBStore", "init_duckdb_schema"}:
                forbidden.append((index, _call_name(child)))
    assert dry_run_index is not None, f"{case.name}: main 缺少 dry-run 早退分支"
    assert {name for _, name in forbidden} == {"DuckDBStore", "init_duckdb_schema"}, (
        f"{case.name}: --yes 写入路径必须显式构造 store 并初始化 schema"
    )
    assert all(index > dry_run_index for index, _ in forbidden), (
        f"{case.name}: dry-run 早退必须排在 DuckDBStore/init_duckdb_schema 之前"
    )


def _write_source_tree(case: SimpleNamespace, root: Path) -> None:
    """在临时目录里造出真实 .dta 源文件树，让 dry-run 走真实读文件路径。"""
    module = case.module
    if case.name == "import_csmar_indicator_supplement":
        for spec in module.SPECS:
            path = root / spec["file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            frame = pd.DataFrame(
                [{"Stkcd": 1, "Accper": pd.Timestamp("2020-12-31"), **{c: 1.0 for c in spec["map"]}}]
            )
            frame.to_stata(path, write_index=False, version=118)
        return
    if case.name == "import_csmar_statement_items":
        # 同一物理文件被多张平面表共用：按文件汇总所有需要的列，只写一次，
        # 否则后面的表会覆盖前面的列（真实数据文件不会这样省略列）。
        needed: dict[tuple[str, str], set[str]] = {}
        for table, sources in module.TABLE_SOURCES.items():
            for relative, folder in sources:
                needed.setdefault((folder, relative), set()).add(module.TABLE_FIELDS[table][0])
        for (folder, relative), fields in needed.items():
            path = root / folder / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            frame = pd.DataFrame(
                [{"Stkcd": 1, "Accper": pd.Timestamp("2020-12-31"),
                  **{field: 1.0 for field in sorted(fields)}}]
            )
            frame.to_stata(path, write_index=False, version=118)
        return
    for relative in module.TABLE_FILES.values():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame([{"Stkcd": 1, "Accper": pd.Timestamp("2020-12-31"), "F050101B": 1.0}])
        frame.to_stata(path, write_index=False, version=118)


def test_dry_run_reads_files_without_touching_database(
    case: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_source_tree(case, tmp_path / "package")
    monkeypatch.setattr(case.module, "PACKAGE_DIR", tmp_path / "package")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("dry-run 不得构造 store / 初始化 schema / 解析正式库路径")

    monkeypatch.setattr(case.module, "DuckDBStore", forbidden)
    monkeypatch.setattr(case.module, "init_duckdb_schema", forbidden)
    monkeypatch.setattr(case.module, "require_formal_maintenance_paths", forbidden)
    monkeypatch.setattr("sys.argv", ["import_csmar.py"])

    case.module.main()  # dry-run 默认路径：只读源文件 + 计划，不写库
    assert not list(tmp_path.rglob("*.duckdb"))


def _is_negative_yes_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        operand = test.operand
        return (
            isinstance(operand, ast.Attribute)
            and isinstance(operand.value, ast.Name)
            and operand.value.id == "args"
            and operand.attr == "yes"
        )
    return False


def _call_name(node: ast.Call) -> str:
    parts: list[str] = []
    current = node.func
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return ".".join(reversed(parts))


# ─── 2. 成功路径：备份先于 DELETE、source 范围、行数与 fetch_batch 对账 ────


def test_atomic_write_backs_up_first_and_keeps_other_sources(
    case: SimpleNamespace, duckdb_store, tmp_path: Path
) -> None:
    store, table, fields = duckdb_store, case.table, case.fields
    _create_table(store, table, fields)
    _seed(store, table, fields, [
        {"stock_code": "000001", "report_date": "2020-12-31", **{fields[0]: 1.0}, "source": "csmar"},
        {"stock_code": "000002", "report_date": "2020-12-31", **{fields[0]: 2.0}, "source": "csmar"},
        {"stock_code": "000003", "report_date": "2020-12-31", **{fields[0]: 3.0}, "source": "other"},
    ])
    frame = _frame(fields, [
        {"stock_code": "000001", "report_date": "2021-12-31", **{fields[0]: 10.0}},
        {"stock_code": "000009", "report_date": "2021-12-31", **{fields[0]: 90.0}},
    ])
    prepared = _prepared(case.module, table, fields, frame, _digest("atomic"))
    backup = tmp_path / "backup"

    summary = case.module._execute_atomic_write(
        store, prepared, backup, pd.Timestamp("2026-12-13").to_pydatetime(), "batch-test"
    )

    assert summary[table]["rows"] == 2
    assert _count(store, f"SELECT count(*) AS n FROM {table}") == 3
    assert _count(store, f"SELECT count(*) AS n FROM {table} WHERE source = 'csmar'") == 2
    assert _count(store, f"SELECT count(*) AS n FROM {table} WHERE source = 'other'") == 1
    backup_file = backup / f"{table}.parquet"
    assert backup_file.is_file()
    assert _count(store, "SELECT count(*) AS n FROM read_parquet(?)", [str(backup_file)]) == 3
    batches = store.read_query(
        "SELECT batch_id, data_type, source, row_count, confidence FROM fetch_batch "
        "WHERE batch_id = ?", [f"batch-test-{table}"]
    )
    assert [(row["data_type"], row["source"], row["row_count"], row["confidence"]) for row in batches] == [
        (table, "csmar", 2, "strict")
    ]


# ─── 3. 多表写入：后面的表失败，前面的表必须回滚 ──────────────────────────


def test_multi_table_failure_rolls_back_earlier_tables(
    case: SimpleNamespace, duckdb_store, tmp_path: Path
) -> None:
    store = duckdb_store
    _create_table(store, case.table, case.fields)
    _create_table(store, case.second_table, case.second_fields)
    _seed(store, case.table, case.fields, [
        {"stock_code": "000001", "report_date": "2020-12-31", **{case.fields[0]: 1.0}, "source": "csmar"},
    ])
    _seed(store, case.second_table, case.second_fields, [
        {"stock_code": "000002", "report_date": "2020-12-31",
         **{case.second_fields[0]: 2.0}, "source": "other"},
    ])
    first = _prepared(case.module, case.table, case.fields, _frame(case.fields, [
        {"stock_code": "000001", "report_date": "2021-12-31", **{case.fields[0]: 10.0}},
    ]), _digest("first"))
    second = _prepared(case.module, case.second_table, case.second_fields, _frame(case.second_fields, [
        # 与 other 来源已有行同主键 -> INSERT 触发主键冲突（真实 SQL 失败）
        {"stock_code": "000002", "report_date": "2020-12-31", **{case.second_fields[0]: 99.0}},
    ]), _digest("second"))

    with pytest.raises(Exception, match="PRIMARY KEY|Constraint|Duplicate"):
        case.module._execute_atomic_write(
            store, [*first, *second], tmp_path / "backup",
            pd.Timestamp("2026-12-13").to_pydatetime(), "batch-fail",
        )

    assert _count(store, f"SELECT count(*) AS n FROM {case.table}") == 1
    assert _count(store, f"SELECT count(*) AS n FROM {case.table} WHERE source = 'other'") == 0
    assert _count(store, f"SELECT count(*) AS n FROM {case.second_table}") == 1
    assert _count(store, "SELECT count(*) AS n FROM fetch_batch WHERE batch_id LIKE 'batch-fail-%'") == 0
    # 备份发生在 DELETE 之前：失败后两份备份都在，但表内容未被改。
    assert (tmp_path / "backup" / f"{case.table}.parquet").is_file()
    assert (tmp_path / "backup" / f"{case.second_table}.parquet").is_file()


# ─── 4. 备份不可信时禁止 DELETE ─────────────────────────────────────────


def test_unverified_backup_blocks_delete(
    case: SimpleNamespace, duckdb_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = duckdb_store
    _create_table(store, case.table, case.fields)
    _seed(store, case.table, case.fields, [
        {"stock_code": "000001", "report_date": "2020-12-31", **{case.fields[0]: 1.0}, "source": "csmar"},
    ])
    original_backup = case.module._backup_table

    def lying_backup(connection, table: str, destination: Path) -> int:
        original_backup(connection, table, destination)
        return 999  # 备份文件存在但回读行数与写前不一致

    monkeypatch.setattr(case.module, "_backup_table", lying_backup)
    prepared = _prepared(case.module, case.table, case.fields, _frame(case.fields, [
        {"stock_code": "000009", "report_date": "2021-12-31", **{case.fields[0]: 90.0}},
    ]), _digest("backup"))

    with pytest.raises(RuntimeError, match="备份不可信"):
        case.module._execute_atomic_write(
            store, prepared, tmp_path / "backup",
            pd.Timestamp("2026-12-13").to_pydatetime(), "batch-backup",
        )
    assert _count(store, f"SELECT count(*) AS n FROM {case.table}") == 1
    assert _count(store, "SELECT count(*) AS n FROM fetch_batch WHERE batch_id LIKE 'batch-backup-%'") == 0


# ─── 5. 空表 / 空 report_date / 重复主键 / 计划外表名在 DELETE 前拒绝 ─────


@pytest.mark.parametrize("kind", ["empty", "null_date", "duplicate", "unknown_table"])
def test_validate_prepared_rejects_bad_inputs(case: SimpleNamespace, kind: str) -> None:
    table, fields = case.table, case.fields
    if kind == "empty":
        frame = pd.DataFrame(columns=["stock_code", "report_date", *fields])
    elif kind == "null_date":
        frame = _frame(fields, [{"stock_code": "000001", "report_date": "2020-12-31", **{fields[0]: 1.0}}])
        frame.loc[0, "report_date"] = pd.NaT
    elif kind == "duplicate":
        frame = _frame(fields, [
            {"stock_code": "000001", "report_date": "2020-12-31", **{fields[0]: 1.0}},
            {"stock_code": "000001", "report_date": "2020-12-31", **{fields[0]: 2.0}},
        ])
    else:
        frame = _frame(fields, [{"stock_code": "000001", "report_date": "2020-12-31", **{fields[0]: 1.0}}])
        table = "csmar_not_planned"
    with pytest.raises(ValueError):
        case.module._validate_prepared([(table, fields, frame, _digest(kind))])


# ─── 6. 目标 schema 缺列时在备份前拒绝 ──────────────────────────────────


def test_target_schema_mismatch_rejected_before_backup(
    case: SimpleNamespace, duckdb_store, tmp_path: Path
) -> None:
    store = duckdb_store
    _create_table(store, case.table, case.fields, omit=frozenset({"batch_id"}))  # 故意缺溯源列
    _seed(store, case.table, case.fields, [
        {"stock_code": "000001", "report_date": "2020-12-31",
         **{case.fields[0]: 1.0}, "source": "csmar"},
    ])
    frame = _frame(case.fields, [
        {"stock_code": "000009", "report_date": "2021-12-31",
         **{field: 9.0 for field in case.fields}},
    ])
    with pytest.raises(ValueError, match="schema 缺少列"):
        case.module._execute_atomic_write(
            store, _prepared(case.module, case.table, case.fields, frame, _digest("schema")),
            tmp_path / "backup", pd.Timestamp("2026-12-13").to_pydatetime(), "batch-schema",
        )
    assert _count(store, f"SELECT count(*) AS n FROM {case.table}") == 1
    assert not (tmp_path / "backup" / f"{case.table}.parquet").exists()


# ─── 7. DELETE 分支覆盖全部计划内表；未知表拒绝 ──────────────────────────


def test_delete_branch_covers_every_planned_table(case: SimpleNamespace, duckdb_store) -> None:
    store = duckdb_store
    with store.write_connection() as connection:
        for table in sorted(case.module.KNOWN_TABLES):
            connection.execute(f"CREATE TABLE {table} (source VARCHAR)")
            case.module._delete_source_rows(connection, table)
    with store.write_connection() as connection, pytest.raises(ValueError, match="未登记 DELETE"):
        case.module._delete_source_rows(connection, "csmar_not_planned")


# ─── 8. 冷库视图目标必须在写入前被拒绝 ─────────────────────────────────


def test_cold_archive_view_target_rejected(case: SimpleNamespace, duckdb_store, tmp_path: Path) -> None:
    store = duckdb_store
    with store.write_connection() as connection:
        connection.execute(
            f"CREATE VIEW {case.table} AS SELECT '000001' AS stock_code, "
            "'2020-12-31'::DATE AS report_date, 1.0 AS value"
        )
    frame = _frame(case.fields, [
        {"stock_code": "000009", "report_date": "2021-12-31", **{field: 9.0 for field in case.fields}},
    ])
    with pytest.raises(ColdArchiveTableError):
        case.module._execute_atomic_write(
            store, _prepared(case.module, case.table, case.fields, frame, _digest("view")),
            tmp_path / "backup", pd.Timestamp("2026-12-13").to_pydatetime(), "batch-view",
        )
    assert not (tmp_path / "backup" / f"{case.table}.parquet").exists()
