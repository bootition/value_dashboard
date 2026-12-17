"""字段级财报版本仓（schema v51）的表结构 / 迁移 / 回退安全测试。

依据：docs/reports/213 §3（AlphaPilot 真实更正样本 → 字段级版本）、
docs/reports/211 §3.2（financial_statement_version / financial_revision_event）。
守卫目标：
① 新表存在、版本 51 已记账、主键是 version_key/event_key（不是 stock_code+report_date）；
② 既有三表仍以 (stock_code, report_date) 为主键、既有数据在 v50→v51 升级中一行不改；
③ v50 的「索引没清干净就重试」保证不被 v51 记账破坏（MAX(version) 不能提前停在 51）；
④ v50 之后全库仍无二级索引（新表也不能偷偷建索引）。
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app.core.financial_versions import (
    EVENT_TABLE,
    VERSION_TABLE,
    FinancialVersionInput,
    record_versions,
)
from app.core.storage import schema as schema_module
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import DatabasePathSet
from app.core.storage.schema import (
    DUCKDB_SCHEMA_VERSION,
    V51_FINANCIAL_VERSIONS_DESCRIPTION,
    init_all_schema,
    init_duckdb_schema,
)
from app.core.storage.sqlite_store import SQLiteStore

_EXISTING_PROJECTION_TABLES = ("income_statement", "balance_sheet", "cash_flow")


def _tables(store: DuckDBStore) -> set[str]:
    rows = store.read_query(
        "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main'"
    )
    return {str(row["table_name"]) for row in rows}


def _migration_versions(store: DuckDBStore) -> dict[int, str]:
    rows = store.read_query(
        "SELECT version, description FROM schema_migrations ORDER BY version"
    )
    return {int(row["version"]): str(row["description"]) for row in rows}


def _primary_key_columns(store: DuckDBStore, table: str) -> list[str]:
    rows = store.read_query(
        "SELECT constraint_column_names FROM duckdb_constraints() "
        "WHERE table_name = ? AND constraint_type = 'PRIMARY KEY'",
        [table],
    )
    assert len(rows) == 1, f"{table} 应有且仅有一个主键约束，实际 {len(rows)}"
    return [str(name) for name in rows[0]["constraint_column_names"]]


def test_v51_tables_registered_with_version_key_primary_keys(
    duckdb_store: DuckDBStore,
) -> None:
    """新表存在、v51 记账正确、主键按版本（不是股票+报告期），既有三表角色不变。"""
    tables = _tables(duckdb_store)
    assert {VERSION_TABLE, EVENT_TABLE} <= tables
    assert set(_EXISTING_PROJECTION_TABLES) <= tables

    versions = _migration_versions(duckdb_store)
    assert DUCKDB_SCHEMA_VERSION >= 51
    assert versions.get(51) == V51_FINANCIAL_VERSIONS_DESCRIPTION
    assert max(versions) == DUCKDB_SCHEMA_VERSION

    # 版本表不能按 (stock_code, report_date) 唯一：主键是业务内容指纹 version_key。
    assert _primary_key_columns(duckdb_store, VERSION_TABLE) == ["version_key"]
    assert _primary_key_columns(duckdb_store, EVENT_TABLE) == ["event_key"]

    # 既有三张表保持 (stock_code, report_date) 主键（最新值投影角色不变）。
    for table in _EXISTING_PROJECTION_TABLES:
        assert _primary_key_columns(duckdb_store, table) == ["stock_code", "report_date"]

    # v50 后全库无二级索引：新表只能用 PRIMARY KEY，不得偷偷建索引。
    assert duckdb_store.read_query("SELECT index_name FROM duckdb_indexes()") == []


def test_v51_upgrade_keeps_existing_projection_rows_and_is_idempotent(
    database_paths: DatabasePathSet,
) -> None:
    """模拟 v50 库升级：新表补建、51 记账一次；既有三表数据一行不改、不重复记账。"""
    duck = DuckDBStore(paths=database_paths)
    sqlite = SQLiteStore(paths=database_paths)
    init_all_schema(duckdb_store=duck, sqlite_store=sqlite)

    duck.write_query(
        "INSERT INTO income_statement "
        "(stock_code, report_date, interest_expense, revenue) VALUES "
        "('002714', DATE '2026-09-30', 1686745877.51, 1000.0)"
    )
    assert 51 in _migration_versions(duck)

    # 模拟 v50 终态（仅针对 v51 版本仓；v52 记账一并撤掉，否则 MAX 不会回到 50）。
    duck.write_query(f"DROP TABLE {EVENT_TABLE}")
    duck.write_query(f"DROP TABLE {VERSION_TABLE}")
    duck.write_query("DELETE FROM schema_migrations WHERE version = 51")
    duck.write_query("DELETE FROM schema_migrations WHERE version = 52")
    duck.write_query("DELETE FROM schema_migrations WHERE version = 53")
    duck.write_query("DELETE FROM schema_migrations WHERE version = 54")
    duck.write_query("DELETE FROM schema_migrations WHERE version = 55")
    assert max(_migration_versions(duck)) == 50
    assert VERSION_TABLE not in _tables(duck)

    # MAX(version)=50 != DUCKDB_SCHEMA_VERSION：快速启动必须回落完整 init。
    init_all_schema(duckdb_store=duck, sqlite_store=sqlite, skip_if_current=True)

    assert {VERSION_TABLE, EVENT_TABLE} <= _tables(duck)
    versions = _migration_versions(duck)
    assert versions.get(51) == V51_FINANCIAL_VERSIONS_DESCRIPTION
    assert max(versions) == DUCKDB_SCHEMA_VERSION
    assert duck.read_query(
        "SELECT count(*) AS n FROM schema_migrations WHERE version = 51"
    )[0]["n"] == 1

    row = duck.read_query(
        "SELECT stock_code, report_date, interest_expense, revenue FROM income_statement"
    )
    assert len(row) == 1
    assert row[0]["stock_code"] == "002714"
    assert row[0]["report_date"] == date(2026, 9, 30)
    assert row[0]["interest_expense"] == 1686745877.51
    assert row[0]["revenue"] == 1000.0

    # 再跑一遍完整 init：幂等，既有行与 51 记账都不重复。
    init_duckdb_schema(duck)
    row_after = duck.read_query(
        "SELECT stock_code, report_date, interest_expense, revenue FROM income_statement"
    )
    assert row_after == row
    assert duck.read_query(
        "SELECT count(*) AS n FROM schema_migrations WHERE version = 51"
    )[0]["n"] == 1
    assert max(_migration_versions(duck)) == DUCKDB_SCHEMA_VERSION


def test_v51_is_not_recorded_when_v50_cleanup_fails_and_retried(
    database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v50 清理失败时：50/51 记账都不能留（MAX<51 → 下次全量 init 重试）；恢复后一起补记。"""
    duck = DuckDBStore(paths=database_paths)
    sqlite = SQLiteStore(paths=database_paths)
    init_all_schema(duckdb_store=duck, sqlite_store=sqlite)
    assert {50, 51} <= set(_migration_versions(duck))

    # 先在版本仓放一条真实版本，验证失败的迁移重试不会碰已经导入的版本数据。
    imported = record_versions(
        duck,
        [
            FinancialVersionInput(
                stock_code="002714.SZ",
                statement="income_statement",
                report_date=date(2026, 9, 30),
                field_name="interest_expense",
                value=1686745877.51,
                announcement_id="1225639870",
                announcement_date=date(2026, 10, 30),
                available_at=datetime(2026, 11, 2, 0, 0),
                source="alphapilot",
            )
        ],
    )
    assert imported.inserted == 1

    unhealthy = {
        "present_before": [],
        "dropped": [],
        "failed": {"idx_probe": "injected failure"},
        "remaining": ["idx_probe"],
        "complete": False,
    }
    monkeypatch.setattr(
        schema_module, "drop_useless_secondary_indexes", lambda store: dict(unhealthy)
    )
    init_duckdb_schema(duck)

    versions = _migration_versions(duck)
    assert 50 not in versions, "v50 清理失败却留着 50 记账 → 永不重试"
    assert 51 not in versions, "v50 清理失败却写 51 → MAX(version)=51 会把快速启动锁死"
    assert max(versions) < 51
    assert schema_module._schemas_at_current_version(duck, sqlite) is False

    # 版本仓已有数据不因完整 init 重跑而丢失；51 记账确实只差在清理完成。
    assert duck.read_query(f"SELECT count(*) AS n FROM {VERSION_TABLE}")[0]["n"] == 1

    healthy = {
        "present_before": [],
        "dropped": [],
        "failed": {},
        "remaining": [],
        "complete": True,
    }
    monkeypatch.setattr(
        schema_module, "drop_useless_secondary_indexes", lambda store: dict(healthy)
    )
    init_duckdb_schema(duck)

    versions = _migration_versions(duck)
    assert {50, 51} <= set(versions)
    assert max(versions) == DUCKDB_SCHEMA_VERSION
    assert versions[51] == V51_FINANCIAL_VERSIONS_DESCRIPTION
    assert duck.read_query(f"SELECT count(*) AS n FROM {VERSION_TABLE}")[0]["n"] == 1
    assert schema_module._schemas_at_current_version(duck, sqlite) is True
