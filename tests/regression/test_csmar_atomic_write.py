"""CSMAR 三个导入脚本的原子写与默认只读保护回归（reports/211 I3c）。

事故链：三个 CSMAR 导入脚本在切换前都是
1. dry-run 也会先 init_duckdb_schema（默认路径产生 DDL）；
2. 备份在 exclusive_update 之外、写完前不校验可读性/行数；
3. 多表写入用 write_connection 逐表自动提交 —— 后面的表失败时前面的表已落库；
4. 没有 after=before-before_source+len(data) 与 fetch_batch 实数校验；
5. 空表、空 report_date、重复主键都可能把 csmar 行删掉后写 0 行。

2026-12-13（task-54）：三份同构的备份/事务/对账逻辑已收敛到
``app.core.storage.csmar_atomic`` 的唯一实现；本文件验证它真实行为（临时物理
DuckDB 表、真实 Parquet 备份、真实事务回滚），并钉住三个脚本只保留数据准备与
各自 dry-run summary 形状，不允许把同一份实现再复制回脚本。
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from app.core.storage import csmar_atomic
from app.core.storage.cold_archive_guard import ColdArchiveTableError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = PROJECT_ROOT / "scripts"

MODULE_NAMES = (
    "import_csmar_indicator_supplement",
    "import_csmar_statement_items",
    "import_csmar_tables_full",
)

#: 收敛后不允许再出现在脚本里的第二份原子写实现（R1：一个事实只能有一个实现）。
DUPLICATED_HELPERS = frozenset({
    "_validate_prepared", "_target_columns", "_validate_target_schema",
    "_backup_table", "_delete_source_rows", "_build_rows", "_write_table",
    "_execute_atomic_write",
})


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


def _plan(table: str, fields: list[str], frame: pd.DataFrame, digest: str):
    return csmar_atomic.TablePlan(
        table=table, fields=tuple(fields), frame=frame, digest=digest
    )


def _digest(seed_text: str) -> str:
    return hashlib.sha256(seed_text.encode("utf-8")).hexdigest()


def _execute(store, case: SimpleNamespace, plans, backup_dir: Path, batch_id: str) -> dict:
    return csmar_atomic.execute_atomic_write(
        store,
        plans,
        known_tables=case.module.KNOWN_TABLES,
        backup_root=backup_dir,
        fetched_at=pd.Timestamp("2026-12-13").to_pydatetime(),
        batch_id=batch_id,
        adapter_version=case.module.ADAPTER_VERSION,
    )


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

    captured: dict = {}
    original = case.module._dry_run

    def spy(plans):
        captured["plans"] = list(plans)
        captured["summary"] = original(plans)
        return captured["summary"]

    monkeypatch.setattr(case.module, "_dry_run", spy)
    case.module.main()  # dry-run 默认路径：只读源文件 + 计划，不写库
    assert not list(tmp_path.rglob("*.duckdb"))

    # 计划范围/真实行数来自源文件，而不是调用方声明。
    assert all(isinstance(plan, csmar_atomic.TablePlan) for plan in captured["plans"])
    summary = captured["summary"]
    assert set(summary) == set(case.module.KNOWN_TABLES)
    plans = {plan.table: plan for plan in captured["plans"]}
    for table, entry in summary.items():
        assert entry["rows"] == 1
        assert entry["columns"] == len(plans[table].fields)
        assert entry["stocks"] == 1
        assert entry["report_date_range"] == "2020-12-31~2020-12-31"
        assert len(entry["digest"]) == 12
    first = summary[case.table]
    if case.name == "import_csmar_indicator_supplement":
        # 该脚本的 dry-run summary 形状保留 non_null 覆盖率（其余脚本没有）。
        assert set(first) == {"rows", "columns", "stocks", "report_date_range", "digest", "non_null"}
        assert set(first["non_null"]) == set(plans[case.table].fields)
    else:
        assert set(first) == {"rows", "columns", "stocks", "report_date_range", "digest"}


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


# ─── 2. 成功路径：备份先于 DELETE、source 范围、行数/计划范围/批次对账 ────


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
    source_digest = _digest("atomic")
    plan = _plan(table, fields, frame, source_digest)
    backup = tmp_path / "backup"

    summary = _execute(store, case, [plan], backup, "batch-ok")

    assert summary == {table: {"rows": 2, "columns": len(fields), "after_total": 3}}
    assert _count(store, f"SELECT count(*) AS n FROM {table}") == 3
    assert _count(store, f"SELECT count(*) AS n FROM {table} WHERE source = 'csmar'") == 2
    assert _count(store, f"SELECT count(*) AS n FROM {table} WHERE source = 'other'") == 1
    backup_file = backup / f"{table}.parquet"
    assert backup_file.is_file()
    # 备份是写前全表（含非 csmar 旧行），行数必须等于写前总数。
    backed_up = store.read_query(
        "SELECT source, count(*) AS n FROM read_parquet(?) GROUP BY source ORDER BY source",
        [str(backup_file)],
    )
    assert [(row["source"], row["n"]) for row in backed_up] == [("csmar", 2), ("other", 1)]
    batches = store.read_query(
        "SELECT data_type, source, adapter_version, row_count, raw_response_hash, "
        "report_date_range, confidence FROM fetch_batch WHERE batch_id = ?",
        [f"batch-ok-{table}"],
    )
    assert len(batches) == 1
    batch = batches[0]
    assert (batch["data_type"], batch["source"], batch["adapter_version"]) == (
        table, "csmar", case.module.ADAPTER_VERSION
    )
    assert batch["row_count"] == 2
    assert batch["raw_response_hash"] == source_digest[:32]
    assert batch["report_date_range"] == "2021-12-31~2021-12-31"
    assert batch["confidence"] == "strict"


# ─── 3. 多表写入：后面的表失败，前面的表必须回滚到写前事实 ─────────────────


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
    first = _plan(case.table, case.fields, _frame(case.fields, [
        {"stock_code": "000001", "report_date": "2021-12-31", **{case.fields[0]: 10.0}},
    ]), _digest("first"))
    second = _plan(case.second_table, case.second_fields, _frame(case.second_fields, [
        # 与 other 来源已有行同主键 -> INSERT 触发主键冲突（真实 SQL 失败）
        {"stock_code": "000002", "report_date": "2020-12-31", **{case.second_fields[0]: 99.0}},
    ]), _digest("second"))
    backup = tmp_path / "backup"

    with pytest.raises(Exception, match="PRIMARY KEY|Constraint|Duplicate"):
        _execute(store, case, [first, second], backup, "batch-fail")

    # 前面的表已经被 DELETE/INSERT 过，事务回滚 + 回滚后复验必须让它回到写前值。
    assert _count(store, f"SELECT count(*) AS n FROM {case.table}") == 1
    assert _count(store, f"SELECT count(*) AS n FROM {case.table} WHERE source = 'csmar'") == 1
    restored = store.read_query(
        f"SELECT {case.fields[0]} AS value FROM {case.table} WHERE stock_code = '000001'"
    )
    assert [row["value"] for row in restored] == [1.0]
    assert _count(store, f"SELECT count(*) AS n FROM {case.second_table}") == 1
    assert _count(store, f"SELECT count(*) AS n FROM {case.second_table} WHERE source = 'other'") == 1
    assert _count(store, "SELECT count(*) AS n FROM fetch_batch WHERE batch_id LIKE 'batch-fail-%'") == 0
    # 备份发生在 DELETE 之前：失败后两份备份都在，但表内容未被改。
    assert (backup / f"{case.table}.parquet").is_file()
    assert (backup / f"{case.second_table}.parquet").is_file()


# ─── 4. 备份不可信时禁止 DELETE ─────────────────────────────────────────


def test_unverified_backup_blocks_delete(
    case: SimpleNamespace, duckdb_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = duckdb_store
    _create_table(store, case.table, case.fields)
    _seed(store, case.table, case.fields, [
        {"stock_code": "000001", "report_date": "2020-12-31", **{case.fields[0]: 1.0}, "source": "csmar"},
    ])
    original_backup = csmar_atomic.backup_table

    def lying_backup(connection, table: str, destination: Path) -> int:
        original_backup(connection, table, destination)
        return 999  # 备份文件存在但回读行数与写前不一致

    monkeypatch.setattr(csmar_atomic, "backup_table", lying_backup)
    plan = _plan(case.table, case.fields, _frame(case.fields, [
        {"stock_code": "000009", "report_date": "2021-12-31", **{case.fields[0]: 90.0}},
    ]), _digest("backup"))

    with pytest.raises(RuntimeError, match="备份不可信"):
        _execute(store, case, [plan], tmp_path / "backup", "batch-backup")
    assert _count(store, f"SELECT count(*) AS n FROM {case.table}") == 1
    assert _count(store, "SELECT count(*) AS n FROM fetch_batch WHERE batch_id LIKE 'batch-backup-%'") == 0


# ─── 5. 空表 / 空 report_date / 重复主键 / 计划外表名在 DELETE 前拒绝 ─────


@pytest.mark.parametrize("kind", ["empty", "null_date", "duplicate", "unknown_table", "duplicate_table"])
def test_validate_plans_rejects_bad_inputs(case: SimpleNamespace, kind: str) -> None:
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
    if kind == "unknown_table":
        plans = [_plan("csmar_not_planned", fields, frame, _digest(kind))]
    elif kind == "duplicate_table":
        plan = _plan(table, fields, frame, _digest(kind))
        plans = [plan, plan]
    else:
        plans = [_plan(table, fields, frame, _digest(kind))]
    with pytest.raises(ValueError):
        csmar_atomic.validate_plans(plans, case.module.KNOWN_TABLES)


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
        _execute(store, case, [_plan(case.table, case.fields, frame, _digest("schema"))],
                 tmp_path / "backup", "batch-schema")
    assert _count(store, f"SELECT count(*) AS n FROM {case.table}") == 1
    assert not (tmp_path / "backup" / f"{case.table}.parquet").exists()


# ─── 7. DELETE 分支覆盖全部计划内表；未知表/非法标识符拒绝 ─────────────────


def test_delete_branch_covers_every_planned_table(case: SimpleNamespace, duckdb_store) -> None:
    store = duckdb_store
    with store.write_connection() as connection:
        for table in sorted(case.module.KNOWN_TABLES):
            connection.execute(f"CREATE TABLE {table} (source VARCHAR)")
            csmar_atomic.delete_source_rows(
                connection, table, known_tables=case.module.KNOWN_TABLES
            )
    with store.write_connection() as connection, pytest.raises(ValueError, match="未登记 DELETE"):
        csmar_atomic.delete_source_rows(
            connection, "csmar_not_planned", known_tables=case.module.KNOWN_TABLES
        )
    with store.write_connection() as connection, pytest.raises(ValueError, match="未登记 DELETE"):
        csmar_atomic.delete_source_rows(
            connection, "csmar_fi_t1; DROP TABLE x", known_tables=case.module.KNOWN_TABLES
        )


# ─── 8. 冷库视图目标必须在写入前被拒绝 ─────────────────────────────────


def test_cold_archive_view_target_rejected(
    case: SimpleNamespace, duckdb_store, tmp_path: Path
) -> None:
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
        _execute(store, case, [_plan(case.table, case.fields, frame, _digest("view"))],
                 tmp_path / "backup", "batch-view")
    assert not (tmp_path / "backup" / f"{case.table}.parquet").exists()


# ─── 9. R1：三个脚本只保留数据准备，不再各带一份原子写实现 ────────────────


@pytest.mark.parametrize("name", MODULE_NAMES)
def test_scripts_delegate_to_single_shared_atomic_implementation(name: str) -> None:
    module = _load_module(name)
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    defined = {
        node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not (defined & DUPLICATED_HELPERS), (
        f"{name}: 仍有第二份原子写实现 {sorted(defined & DUPLICATED_HELPERS)}"
    )
    assert {"_prepare", "_dry_run"} <= defined, f"{name}: 数据准备与 summary 形状应由脚本保留"
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert "csmar_atomic" in imported, f"{name}: 必须复用共享存储核心"
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    called = {_call_name(node) for node in ast.walk(main) if isinstance(node, ast.Call)}
    assert "csmar_atomic.execute_atomic_write" in called
    assert not any(
        _call_name(node).rsplit(".", 1)[-1] == "transaction"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    ), f"{name}: 事务边界必须只在共享核心里"


# ─── 10. 三脚本各自的 --only 参数语义不退化 ─────────────────────────────


@pytest.mark.parametrize("name", ["import_csmar_indicator_supplement", "import_csmar_tables_full"])
def test_only_parameter_narrows_plan_and_rejects_unknown(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case_for(name)
    _write_source_tree(case, tmp_path / "package")
    monkeypatch.setattr(case.module, "PACKAGE_DIR", tmp_path / "package")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("--only dry-run 不得构造 store / 初始化 schema")

    monkeypatch.setattr(case.module, "DuckDBStore", forbidden)
    monkeypatch.setattr(case.module, "init_duckdb_schema", forbidden)
    monkeypatch.setattr(case.module, "require_formal_maintenance_paths", forbidden)
    captured: dict = {}
    monkeypatch.setattr(
        case.module, "_dry_run",
        lambda plans: captured.setdefault("tables", [plan.table for plan in plans]),
    )

    monkeypatch.setattr(sys, "argv", ["import_csmar.py", "--only", case.table])
    case.module.main()
    assert captured["tables"] == [case.table]

    monkeypatch.setattr(sys, "argv", ["import_csmar.py", "--only", "csmar_not_planned"])
    with pytest.raises(SystemExit) as excinfo:
        case.module.main()
    assert excinfo.value.code == 2


# ─── 11. 计划内表必须与当前 schema 一致（csmar_fi_t7 已删，不得再登记）──────


def _current_schema_target_tables() -> set[str]:
    """当前 schema 能解析出的目标表名 = 主库物理 DDL ∪ 冷库清单登记。

    csmar_fi_t7 两边都不在：DDL 随「杠杆已自算」删除，冷库清单也不收它 ——
    所以它不能再出现在导入计划里（否则默认全量 ``--yes`` 必然失败）。
    冷库清单的结构与 physical_switch 合法性由 test_cold_archive_split.py 守护，
    这里只取表名做计划解析，不重复实现清单校验。
    """
    from app.core.storage.schema import DUCKDB_SCHEMA_V1

    physical = set(
        re.findall(r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", DUCKDB_SCHEMA_V1)
    )
    config = yaml.safe_load(
        (PROJECT_ROOT / "config" / "cold_archive.yaml").read_text(encoding="utf-8")
    )
    return physical | {entry["table"] for entry in config["tables"]}


def _forbid_database_access(module, monkeypatch: pytest.MonkeyPatch) -> None:
    """dry-run 路径一旦构造 store / 初始化 schema / 解析正式库路径就立刻失败。"""

    def forbidden(*_args, **_kwargs):
        raise AssertionError("dry-run 不得构造 store / 初始化 schema / 解析正式库路径")

    monkeypatch.setattr(module, "DuckDBStore", forbidden)
    monkeypatch.setattr(module, "init_duckdb_schema", forbidden)
    monkeypatch.setattr(module, "require_formal_maintenance_paths", forbidden)


def test_full_import_plan_drops_removed_leverage_table() -> None:
    """csmar_fi_t7 的 DDL 已删（杠杆本项目自算），计划 map 里也必须消失。

    旧 TABLE_FILES 仍登记 t7 时，默认全量 dry-run 会把它算进计划；``--yes`` 在
    目标 schema 校验时必然失败 —— 默认计划就成了只能手工 ``--only`` 绕开的半成品。
    """
    module = _load_module("import_csmar_tables_full")

    assert "csmar_fi_t7" not in module.TABLE_FILES, (
        "csmar_fi_t7 已随 DDL 删除（杠杆由本项目自算），不得再登记进导入计划"
    )
    # KNOWN_TABLES 必须由同一张 map 自然派生（R1），不允许 ignore/deny 特判。
    assert frozenset(module.TABLE_FILES) == module.KNOWN_TABLES
    assert "csmar_fi_t7" not in module.KNOWN_TABLES


def test_full_plan_targets_resolve_in_current_schema() -> None:
    """默认计划的每张目标表都必须能被当前 schema 解析，不得留 t7 这种空目标。"""
    module = _load_module("import_csmar_tables_full")

    unresolved = sorted(set(module.TABLE_FILES) - _current_schema_target_tables())
    assert not unresolved, (
        "默认全量计划含 current schema 解析不到的表（无物理 DDL、也不在冷库清单）："
        f"{unresolved}；先从 TABLE_FILES 移除，或先补 DDL / 冷库登记"
    )


def test_default_full_dry_run_plan_equals_table_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认（不传 --only）全量 dry-run 的计划范围 == TABLE_FILES，且不含 t7。"""
    case = _case_for("import_csmar_tables_full")
    _write_source_tree(case, tmp_path / "package")
    monkeypatch.setattr(case.module, "PACKAGE_DIR", tmp_path / "package")
    _forbid_database_access(case.module, monkeypatch)
    captured: dict = {}
    monkeypatch.setattr(
        case.module,
        "_dry_run",
        lambda plans: captured.setdefault("tables", [plan.table for plan in plans]),
    )
    monkeypatch.setattr(sys, "argv", ["import_csmar.py"])
    case.module.main()

    assert captured["tables"] == list(case.module.TABLE_FILES)
    assert "csmar_fi_t7" not in captured["tables"]


@pytest.mark.parametrize(
    "only",
    ["csmar_fi_t7", "csmar_fi_t1,csmar_fi_t7"],
    ids=["removed-table-alone", "removed-table-in-list"],
)
def test_only_rejects_removed_table_instead_of_silent_filter(
    only: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """--only 指到已删的 t7 必须显式 unsupported 退出（2），不能过滤后继续。"""
    module = _load_module("import_csmar_tables_full")

    def forbidden(*_args, **_kwargs):
        raise AssertionError(f"--only 含计划外表名时不得准备任何源数据: {only}")

    monkeypatch.setattr(module, "_prepare", forbidden)
    monkeypatch.setattr(sys, "argv", ["import_csmar.py", "--only", only])
    with caplog.at_level("ERROR"), pytest.raises(SystemExit) as excinfo:
        module.main()

    assert excinfo.value.code == 2
    assert "csmar_fi_t7" in caplog.text


def test_only_still_narrows_surviving_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """删 t7 不影响旧 --only 语义：其它表名仍收窄计划，且顺序按 TABLE_FILES。"""
    case = _case_for("import_csmar_tables_full")
    _write_source_tree(case, tmp_path / "package")
    monkeypatch.setattr(case.module, "PACKAGE_DIR", tmp_path / "package")
    _forbid_database_access(case.module, monkeypatch)
    captured: dict = {}
    monkeypatch.setattr(
        case.module,
        "_dry_run",
        lambda plans: captured.setdefault("tables", [plan.table for plan in plans]),
    )
    monkeypatch.setattr(
        sys, "argv", ["import_csmar.py", "--only", "csmar_fi_t9,csmar_fi_t1"]
    )
    case.module.main()

    assert captured["tables"] == ["csmar_fi_t1", "csmar_fi_t9"]
