"""task-205：两类资产负债表维护写必须有真实事务、可读备份与失败整体回滚。

事故/缺陷（task-203 写契约与 lead 实读）：
- `scripts/fix_core_tier1_misfill.py`：备份 COPY 与目标 UPDATE 各自走
  `write_connection()`（autocommit）；目标 UPDATE 不在真实事务里。
- `scripts/repair_bs_subjects_implausible.py`：bank 与 gross 两条 UPDATE 在
  同一次 `write_connection()` 里先后 autocommit；第一条成功、第二条失败会留下
  部分写入；且 `--backup-root` 接受任意用户路径（可逃出 scratch）。

本回归只使用 pytest 临时 DuckDB + 临时 scratch 根（先 assert 隔离），通过真实
`DuckDBStore.transaction()` 运行脚本；在第一条/第二条目标 UPDATE 后注入异常，
验证全部目标行恢复、非目标行/列不变、备份 parquet 的 keys/字段可读、锁释放、
没有 completed/成功输出。事务观察记录真实 BEGIN/COMMIT/ROLLBACK 与写锁文件
（`.value-dashboard.update.lock` + `.duckdb.write.lock`），不是假 with。
"""

from __future__ import annotations

import copy
import json
import os
import types
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest

from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import (
    DatabasePathSet,
    PathIsolationError,
    VdEnv,
    canonicalize_path,
)
from scripts import fix_core_tier1_misfill as tier1
from scripts import repair_bs_subjects_implausible as bs_repair

PROJECT_ROOT = canonicalize_path(Path(__file__).resolve().parents[2])

UPDATE_LOCK_NAME = ".value-dashboard.update.lock"
DUCK_WRITE_LOCK_NAME = ".duckdb.write.lock"

EXPECTED_TIER1_UPDATE = (
    "UPDATE balance_sheet SET core_tier1_capital_adequacy_ratio = NULL "
    "WHERE core_tier1_capital_adequacy_ratio IS NOT NULL"
)
EXPECTED_BANK_UPDATE = (
    "UPDATE balance_sheet AS b SET accumulated_depreciation = NULL FROM stock_meta m "
    "WHERE m.stock_code = b.stock_code AND b.accumulated_depreciation IS NOT NULL "
    "AND COALESCE(m.sw_level1, '') = '银行'"
)
EXPECTED_IMPLAUSIBLE_UPDATE = (
    "UPDATE balance_sheet SET fixed_assets_gross = NULL, accumulated_depreciation = NULL "
    "WHERE fixed_assets_gross IS NOT NULL AND fixed_assets IS NOT NULL "
    "AND fixed_assets_gross < fixed_assets - 1.0"
)

REPAIR_BACKUP_COLUMNS = (
    "stock_code",
    "report_date",
    "fixed_assets",
    "fixed_assets_gross",
    "accumulated_depreciation",
    "other_current_assets",
    "receivables_financing",
    "long_term_payables",
    "investment_property",
    "development_expenditure",
)


def _norm_sql(sql: str) -> str:
    return " ".join(str(sql).split()).upper()


def _make_directory_link(link: Path, target: Path) -> None:
    """Create a real Windows junction (or POSIX dir symlink) for escape tests."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_directory_link(link: Path) -> None:
    if not os.path.lexists(link):
        return
    if os.name == "nt":
        os.rmdir(link)
    else:
        link.unlink()


def _assert_isolated_temp(paths: DatabasePathSet) -> Path:
    root = canonicalize_path(paths.duckdb_path.parent)
    assert paths.env is VdEnv.TEST
    assert root == canonicalize_path(paths.run_root)
    assert root.is_dir()
    assert root != PROJECT_ROOT and PROJECT_ROOT not in root.parents, f"non-temp root: {root}"
    assert paths.duckdb_path.name == "valuedashboard.duckdb"
    return root


class InjectedFailure(RuntimeError):
    """故障注入：在目标 SQL 已执行后抛出，模拟第二条/事务中途失败。"""


class _RecordingConnection:
    """真实连接代理：记录 BEGIN/COMMIT/ROLLBACK、SQL 与两个锁文件实态。"""

    def __init__(self, inner: Any, recorder: MutationRecorder) -> None:
        self._inner = inner
        self._rec = recorder
        self._in_tx = False

    def begin(self) -> None:
        self._inner.begin()
        self._in_tx = True
        self._rec.events.append((
            "begin", self._rec.update_lock.exists(), self._rec.duck_write_lock.exists(),
        ))

    def commit(self) -> None:
        self._inner.commit()
        self._in_tx = False
        self._rec.events.append((
            "commit", self._rec.update_lock.exists(), self._rec.duck_write_lock.exists(),
        ))

    def rollback(self) -> None:
        self._inner.rollback()
        self._in_tx = False
        self._rec.events.append((
            "rollback", self._rec.update_lock.exists(), self._rec.duck_write_lock.exists(),
        ))

    def close(self) -> None:
        self._inner.close()
        self._rec.events.append(("close",))

    def execute(self, sql: str, params: Any = None) -> Any:
        cursor = self._inner.execute(sql) if params is None else self._inner.execute(sql, params)
        norm = _norm_sql(sql)
        self._rec.events.append((
            "execute", norm, self._in_tx,
            self._rec.update_lock.exists(), self._rec.duck_write_lock.exists(),
            str(sql),
        ))
        if (
            self._rec.fail_after_sql is not None
            and not self._rec.fired
            and norm == self._rec.fail_after_sql
        ):
            self._rec.fired = True
            raise InjectedFailure(f"injected failure after SQL: {norm[:70]}")
        return cursor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class MutationRecorder:
    def __init__(self, db_path: Path, *, fail_after_sql: str | None = None) -> None:
        self.update_lock = db_path.parent / UPDATE_LOCK_NAME
        self.duck_write_lock = db_path.parent / DUCK_WRITE_LOCK_NAME
        self.fail_after_sql = _norm_sql(fail_after_sql) if fail_after_sql else None
        self.fired = False
        self.events: list[tuple[Any, ...]] = []

    def wrap(self, inner: Any) -> _RecordingConnection:
        return _RecordingConnection(inner, self)


class _RecordingStore(DuckDBStore):
    def __init__(self, *, paths: DatabasePathSet, recorder: MutationRecorder) -> None:
        self.recorder = recorder
        super().__init__(paths=paths)

    def _connect_writer(self) -> Any:
        return self.recorder.wrap(super()._connect_writer())


def _install_recording_store(
    monkeypatch: pytest.MonkeyPatch, module: Any, paths: DatabasePathSet,
    recorder: MutationRecorder,
) -> None:
    def factory(*, paths: DatabasePathSet) -> _RecordingStore:
        assert paths.duckdb_path == expected.duckdb_path
        return _RecordingStore(paths=paths, recorder=recorder)

    expected = paths
    monkeypatch.setattr(module, "DuckDBStore", factory)


def _forbidden(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("write-capable helper must not run in default/dry-run plan")


def _snapshot(duck: DuckDBStore, table: str, order_by: str) -> list[dict[str, Any]]:
    with duck.read_connection() as conn:
        cursor = conn.execute(f"SELECT * FROM {table} ORDER BY {order_by}")
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _read_parquet(path: Path, order_by: str) -> tuple[list[str], list[dict[str, Any]]]:
    connection = duckdb.connect()
    try:
        cursor = connection.execute(
            f"SELECT * FROM read_parquet(?) ORDER BY {order_by}", [str(path)]
        )
        columns = [item[0] for item in cursor.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        return columns, rows
    finally:
        connection.close()


def _execute_events(events: list[tuple[Any, ...]], norm_sql: str) -> list[tuple[Any, ...]]:
    return [event for event in events if event[0] == "execute" and event[1] == norm_sql]


def _assert_mutation_observed_in_real_tx(
    events: list[tuple[Any, ...]], target_norms: tuple[str, ...], *,
    expect_rollback: bool,
) -> None:
    kinds = [event[0] for event in events]
    assert kinds.count("begin") == 1, events
    assert kinds.count("commit") == (0 if expect_rollback else 1), events
    assert kinds.count("rollback") == (1 if expect_rollback else 0), events
    begin = next(event for event in events if event[0] == "begin")
    assert begin[1] is True and begin[2] is True, f"BEGIN must run with both writer locks held: {begin}"
    terminal_kind = "rollback" if expect_rollback else "commit"
    terminal = next(event for event in events if event[0] == terminal_kind)
    assert terminal[1] is True and terminal[2] is True, (
        f"{terminal_kind.upper()} must still hold both writer locks: {terminal}"
    )
    begin_index = events.index(begin)
    terminal_index = events.index(terminal)
    for index, event in enumerate(events):
        if event[0] != "execute":
            continue
        assert begin_index < index < terminal_index, (
            f"SQL outside the single real transaction: {event}"
        )
        assert event[2] is True, f"SQL ran outside real transaction: {event}"
        assert event[3] is True and event[4] is True, (
            f"SQL ran without the outer update lock + inner duck write lock held: {event}"
        )
    for norm in target_norms:
        matches = _execute_events(events, norm)
        assert len(matches) == 1, f"{norm}: {matches}"
        _kind, _sql, in_tx, update_lock, duck_lock, _raw = matches[0]
        assert in_tx is True, f"target SQL ran outside real transaction: {matches[0]}"
        assert update_lock is True and duck_lock is True, (
            f"target SQL ran without both writer locks: {matches[0]}"
        )
    copy_events = [event for event in events if event[0] == "execute" and event[1].startswith("COPY ")]
    assert len(copy_events) == 1, events
    assert copy_events[0][2] is True and copy_events[0][3] is True and copy_events[0][4] is True, (
        f"backup COPY must run inside the same real transaction under both locks: {copy_events[0]}"
    )
    assert events.index(begin) < events.index(copy_events[0])
    for norm in target_norms:
        assert events.index(copy_events[0]) < events.index(_execute_events(events, norm)[0])


# --------------------------------------------------------------------------- #
# fix_core_tier1_misfill.py
# --------------------------------------------------------------------------- #
TIER1_INSERT = (
    "INSERT INTO balance_sheet (stock_code, report_date, report_type, total_liabilities, "
    "total_equity, core_tier1_capital_adequacy_ratio, tier1_capital_adequacy_ratio, "
    "capital_adequacy_ratio, total_assets, fixed_assets) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
TIER1_SEED = (
    ("600001", date(2024, 12, 31), "annual", 100.0, 50.0, 2.0, 1.5, 10.0, 900.0, 300.0),
    ("600002", date(2024, 12, 31), "annual", 60.0, 40.0, 1.5, 2.0, 9.0, 700.0, 200.0),
    ("600003", date(2024, 12, 31), "annual", 100.0, 20.0, None, None, 8.0, 500.0, 100.0),
    ("600004", date(2023, 12, 31), "annual", 80.0, 20.0, None, 1.0, 7.0, 400.0, 90.0),
    ("600005", date(2024, 12, 31), "annual", 50.0, 25.0, None, None, 11.0, 300.0, 70.0),
)


def _seed_tier1(duck: DuckDBStore) -> None:
    with duck.write_connection() as conn:
        conn.executemany(TIER1_INSERT, TIER1_SEED)


def _tier1_fixture(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, tmp_path: Path,
    recorder: MutationRecorder,
) -> None:
    monkeypatch.setattr(tier1, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(tier1, "project_root", lambda: tmp_path)
    _install_recording_store(monkeypatch, tier1, database_paths, recorder)


def test_fix_core_success_commits_real_transaction_and_backup_payload(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = _assert_isolated_temp(database_paths)
    _seed_tier1(duckdb_store)
    before = _snapshot(duckdb_store, "balance_sheet", "stock_code, report_date")
    recorder = MutationRecorder(database_paths.duckdb_path)
    _tier1_fixture(monkeypatch, database_paths, tmp_path, recorder)

    assert tier1.main(["--yes"]) == 0
    captured = capsys.readouterr()
    assert "[BACKUP]" in captured.out and "[OK]" in captured.out and "2 -> 0" in captured.out, captured
    assert "[EVIDENCE]" in captured.out, captured

    _assert_mutation_observed_in_real_tx(
        recorder.events, (_norm_sql(EXPECTED_TIER1_UPDATE),), expect_rollback=False,
    )
    # SQL 字面量未被改写：脚本实际发出的 UPDATE 与原文归一化后完全一致。
    assert _execute_events(recorder.events, _norm_sql(EXPECTED_TIER1_UPDATE))[0][1] == _norm_sql(EXPECTED_TIER1_UPDATE)
    # 原 UPDATE 之前已有 COPY 备份；备份列未被削减。
    copy_sql = next(e[1] for e in recorder.events if e[0] == "execute" and e[1].startswith("COPY "))
    assert "SELECT STOCK_CODE, REPORT_DATE, CORE_TIER1_CAPITAL_ADEQUACY_RATIO" in copy_sql, copy_sql
    assert "WHERE CORE_TIER1_CAPITAL_ADEQUACY_RATIO IS NOT NULL" in copy_sql, copy_sql

    after = _snapshot(duckdb_store, "balance_sheet", "stock_code, report_date")
    expected = copy.deepcopy(before)
    for row in expected:
        if row["stock_code"] in {"600001", "600002"}:
            row[tier1.COLUMN] = None
    assert after == expected, "only target rows' target column may change; non-target rows/cols stay identical"

    backup_dirs = sorted((tmp_path / ".planning").glob("maintenance-backup-core-tier1-null-*"))
    assert len(backup_dirs) == 1
    backup_path = backup_dirs[0] / "balance_sheet_core_tier1.parquet"
    assert backup_path.is_file()
    assert root in canonicalize_path(backup_path).parents
    columns, rows = _read_parquet(backup_path, "stock_code, report_date")
    assert columns == ["stock_code", "report_date", tier1.COLUMN]
    assert rows == [
        {"stock_code": "600001", "report_date": date(2024, 12, 31), tier1.COLUMN: 2.0},
        {"stock_code": "600002", "report_date": date(2024, 12, 31), tier1.COLUMN: 1.5},
    ]

    assert not (database_paths.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
    assert not (database_paths.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()


def test_fix_core_failure_after_update_rolls_back_and_prints_no_success(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_tier1(duckdb_store)
    before = _snapshot(duckdb_store, "balance_sheet", "stock_code, report_date")
    target = _norm_sql(EXPECTED_TIER1_UPDATE)
    recorder = MutationRecorder(database_paths.duckdb_path, fail_after_sql=target)
    _tier1_fixture(monkeypatch, database_paths, tmp_path, recorder)

    assert tier1.main(["--yes"]) == 1
    captured = capsys.readouterr()
    assert "[OK]" not in captured.out and "[EVIDENCE]" not in captured.out, captured.out
    assert "->" not in captured.out, captured.out
    assert "[ABORT]" in captured.err and "事务已回滚" in captured.err and "injected failure" in captured.err, captured.err
    assert "completed" not in (captured.out + captured.err).lower()

    _assert_mutation_observed_in_real_tx(
        recorder.events, (target,), expect_rollback=True,
    )
    assert _snapshot(duckdb_store, "balance_sheet", "stock_code, report_date") == before

    backup_dirs = sorted((tmp_path / ".planning").glob("maintenance-backup-core-tier1-null-*"))
    assert len(backup_dirs) == 1
    columns, rows = _read_parquet(
        backup_dirs[0] / "balance_sheet_core_tier1.parquet", "stock_code, report_date"
    )
    assert columns == ["stock_code", "report_date", tier1.COLUMN]
    assert rows == [
        {"stock_code": "600001", "report_date": date(2024, 12, 31), tier1.COLUMN: 2.0},
        {"stock_code": "600002", "report_date": date(2024, 12, 31), tier1.COLUMN: 1.5},
    ]
    assert not (database_paths.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
    assert not (database_paths.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()


def test_fix_core_default_dry_run_reads_only_no_lock_no_backup(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_tier1(duckdb_store)
    before = _snapshot(duckdb_store, "balance_sheet", "stock_code, report_date")
    recorder = MutationRecorder(database_paths.duckdb_path)
    _tier1_fixture(monkeypatch, database_paths, tmp_path, recorder)
    monkeypatch.setattr(tier1, "exclusive_update", _forbidden)

    assert tier1.main([]) == 0
    out = capsys.readouterr().out
    assert "[DRY RUN] 将要置 NULL 的行数：2" in out
    assert "[BACKUP]" not in out and "[OK]" not in out
    assert recorder.events == [], f"dry-run must not open writer/transaction: {recorder.events}"
    assert _snapshot(duckdb_store, "balance_sheet", "stock_code, report_date") == before
    assert not (tmp_path / ".planning").exists()
    assert not (database_paths.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
    assert not (database_paths.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()

# --------------------------------------------------------------------------- #
# repair_bs_subjects_implausible.py
# --------------------------------------------------------------------------- #
META_INSERT = (
    "INSERT INTO stock_meta (stock_code, name, exchange, sw_level1) VALUES (?, ?, ?, ?)"
)
META_SEED = (
    ("BANK1", "银行一", "SSE", "银行"),
    ("BROKER1", "券商一", "SSE", "非银金融"),
    ("IMPL1", "机械一", "SSE", "机械设备"),
    ("OVERLAP1", "银行二", "SSE", "银行"),
    ("CLEAN1", "银行三", "SSE", "银行"),
    ("NULLSW", "无行业", "SSE", None),
    ("BANKGROSS1", "银行四", "SSE", "银行"),
)
BS_COLUMNS = (
    "stock_code", "report_date", "report_type", "fixed_assets", "fixed_assets_gross",
    "accumulated_depreciation", "other_current_assets", "receivables_financing",
    "long_term_payables", "investment_property", "development_expenditure",
    "total_assets", "total_liabilities", "total_equity",
    "core_tier1_capital_adequacy_ratio",
)
BS_INSERT = (
    f"INSERT INTO balance_sheet ({', '.join(BS_COLUMNS)}) "
    f"VALUES ({', '.join(['?'] * len(BS_COLUMNS))})"
)


def _bs_row(
    stock_code: str, *, net: float, gross: float, accum: float | None,
    base: float, core: float | None = 7.5,
) -> dict[str, Any]:
    return {
        "stock_code": stock_code,
        "report_date": date(2024, 12, 31),
        "report_type": "annual",
        "fixed_assets": net,
        "fixed_assets_gross": gross,
        "accumulated_depreciation": accum,
        "other_current_assets": base + 1.0,
        "receivables_financing": base + 2.0,
        "long_term_payables": base + 3.0,
        "investment_property": base + 4.0,
        "development_expenditure": base + 5.0,
        "total_assets": 1000.0 + base,
        "total_liabilities": 600.0 + base,
        "total_equity": 400.0 + base,
        "core_tier1_capital_adequacy_ratio": core,
    }


BS_ROWS = (
    _bs_row("BANK1", net=400.0, gross=500.0, accum=100.0, base=10.0, core=7.7),
    _bs_row("BROKER1", net=150.0, gross=200.0, accum=50.0, base=20.0, core=8.1),
    _bs_row("IMPL1", net=100.0, gross=50.0, accum=20.0, base=30.0, core=7.2),
    _bs_row("OVERLAP1", net=100.0, gross=10.0, accum=5.0, base=40.0, core=9.9),
    _bs_row("CLEAN1", net=300.0, gross=400.0, accum=None, base=50.0, core=6.6),
    _bs_row("NULLSW", net=65.0, gross=70.0, accum=60.0, base=60.0, core=None),
    _bs_row("BANKGROSS1", net=100.0, gross=50.0, accum=None, base=70.0, core=None),
)
REPAIR_TARGET_KEYS = {"BANK1", "IMPL1", "OVERLAP1", "BANKGROSS1"}


def _seed_repair(duck: DuckDBStore) -> None:
    with duck.write_connection() as conn:
        conn.executemany(META_INSERT, META_SEED)
        conn.executemany(
            BS_INSERT, [tuple(row[column] for column in BS_COLUMNS) for row in BS_ROWS]
        )


def _before_bs(duck: DuckDBStore) -> list[dict[str, Any]]:
    return _snapshot(duck, "balance_sheet", "stock_code, report_date")


def _expected_repair_after(before: list[dict[str, Any]]) -> list[dict[str, Any]]:
    expected = copy.deepcopy(before)
    for row in expected:
        code = row["stock_code"]
        if code in {"BANK1", "OVERLAP1"}:
            row["accumulated_depreciation"] = None
        if code in {"IMPL1", "OVERLAP1", "BANKGROSS1"}:
            row["fixed_assets_gross"] = None
            row["accumulated_depreciation"] = None
    return expected


def _expected_backup_rows(before: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = [
        {column: row[column] for column in REPAIR_BACKUP_COLUMNS}
        for row in before
        if row["stock_code"] in REPAIR_TARGET_KEYS
    ]
    return sorted(rows, key=lambda item: (item["stock_code"], item["report_date"]))


@pytest.fixture
def bs_env(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet,
) -> DatabasePathSet:
    """把脚本解析到 pytest 临时档位/临时库（与 database_paths 同一份）。"""
    monkeypatch.setenv("VD_ENV", "test")
    monkeypatch.setenv("VD_DUCKDB_PATH", str(database_paths.duckdb_path))
    monkeypatch.setenv("VD_SQLITE_PATH", str(database_paths.sqlite_path))
    monkeypatch.setenv("VD_TEST_RUN_ROOT", str(database_paths.run_root))
    return database_paths


def _assert_repair_backup(backup_path: Path, before: list[dict[str, Any]]) -> None:
    assert backup_path.is_file()
    columns, rows = _read_parquet(backup_path, "stock_code, report_date")
    assert len(columns) == len(REPAIR_BACKUP_COLUMNS) == 10, columns
    assert set(columns) == set(REPAIR_BACKUP_COLUMNS), columns
    expected = _expected_backup_rows(before)
    assert [row["stock_code"] for row in rows] == [row["stock_code"] for row in expected]
    assert rows == expected, "backup must contain real keys/values for all 10 payload columns"


def test_repair_bs_success_commits_both_updates_in_one_real_transaction(
    monkeypatch: pytest.MonkeyPatch, bs_env: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = _assert_isolated_temp(bs_env)
    _seed_repair(duckdb_store)
    before = _before_bs(duckdb_store)
    recorder = MutationRecorder(bs_env.duckdb_path)
    _install_recording_store(monkeypatch, bs_repair, bs_env, recorder)

    # no --backup-root: default ".planning" must resolve inside validated temp run_root
    assert bs_repair.main(["--yes"]) == 0
    captured = capsys.readouterr()
    assert "completed" not in captured.out.lower()
    evidence = json.loads(captured.out)
    assert evidence["mode"] == "WRITE"
    assert evidence["database"] == str(bs_env.duckdb_path)
    assert evidence["before"] == {
        "bank_accumulated_depreciation_rows": 2,
        "implausible_gross_lt_net_rows": 3,
    }
    assert evidence["after"] == {
        "bank_accumulated_depreciation_rows": 0,
        "implausible_gross_lt_net_rows": 0,
    }
    assert set(evidence["backup"]) == {"path", "restore_hint"}

    targets = (
        _norm_sql(EXPECTED_BANK_UPDATE),
        _norm_sql(EXPECTED_IMPLAUSIBLE_UPDATE),
    )
    _assert_mutation_observed_in_real_tx(recorder.events, targets, expect_rollback=False)
    bank_event = _execute_events(recorder.events, targets[0])[0]
    impl_event = _execute_events(recorder.events, targets[1])[0]
    assert bank_event[1] == _norm_sql(EXPECTED_BANK_UPDATE)
    assert impl_event[1] == _norm_sql(EXPECTED_IMPLAUSIBLE_UPDATE)
    assert recorder.events.index(bank_event) < recorder.events.index(impl_event)

    commit_index = next(i for i, event in enumerate(recorder.events) if event[0] == "commit")
    for norm in (
        _norm_sql(bs_repair.SQL_BANK_ACCUM_COUNT),
        _norm_sql(bs_repair.SQL_IMPLAUSIBLE_COUNT),
    ):
        matches = _execute_events(recorder.events, norm)
        assert len(matches) == 1, f"inside-tx postcondition must run once: {norm}"
        assert matches[0][2] is True, "postcondition must run inside the same real transaction"
        assert recorder.events.index(matches[0]) < commit_index

    after = _before_bs(duckdb_store)
    assert after == _expected_repair_after(before)

    backup_path = canonicalize_path(evidence["backup"]["path"])
    assert root in backup_path.parents, f"backup escaped temp scratch: {backup_path}"
    assert backup_path.parent.name.startswith("maintenance-backup-bs-subjects-")
    _assert_repair_backup(backup_path, before)
    assert "balance_sheet_subjects.parquet" in evidence["backup"]["restore_hint"]

    assert not (bs_env.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
    assert not (bs_env.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()


def test_repair_bs_failure_after_first_update_rolls_back_both(
    monkeypatch: pytest.MonkeyPatch, bs_env: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(bs_env)
    _seed_repair(duckdb_store)
    before = _before_bs(duckdb_store)
    bank_norm = _norm_sql(EXPECTED_BANK_UPDATE)
    impl_norm = _norm_sql(EXPECTED_IMPLAUSIBLE_UPDATE)
    recorder = MutationRecorder(bs_env.duckdb_path, fail_after_sql=bank_norm)
    _install_recording_store(monkeypatch, bs_repair, bs_env, recorder)

    assert bs_repair.main(["--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "", f"failed write must not print evidence/completed: {captured.out!r}"
    assert "[ABORT]" in captured.err and "事务已回滚" in captured.err, captured.err
    assert "injected failure" in captured.err and "备份目标" in captured.err, captured.err
    assert "completed" not in (captured.out + captured.err).lower()

    _assert_mutation_observed_in_real_tx(recorder.events, (bank_norm,), expect_rollback=True)
    assert _execute_events(recorder.events, impl_norm) == [], "second UPDATE must not run after injection"
    assert _before_bs(duckdb_store) == before, "first UPDATE must be rolled back"

    backup_path = bs_env.duckdb_path.parent / ".planning"
    backup_dirs = sorted(backup_path.glob("maintenance-backup-bs-subjects-*"))
    assert len(backup_dirs) == 1
    _assert_repair_backup(backup_dirs[0] / "balance_sheet_subjects.parquet", before)
    assert not (bs_env.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
    assert not (bs_env.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()


def test_repair_bs_failure_after_second_update_rolls_back_both(
    monkeypatch: pytest.MonkeyPatch, bs_env: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(bs_env)
    _seed_repair(duckdb_store)
    before = _before_bs(duckdb_store)
    bank_norm = _norm_sql(EXPECTED_BANK_UPDATE)
    impl_norm = _norm_sql(EXPECTED_IMPLAUSIBLE_UPDATE)
    recorder = MutationRecorder(bs_env.duckdb_path, fail_after_sql=impl_norm)
    _install_recording_store(monkeypatch, bs_repair, bs_env, recorder)

    assert bs_repair.main(["--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "", f"failed write must not print evidence/completed: {captured.out!r}"
    assert "[ABORT]" in captured.err and "事务已回滚" in captured.err, captured.err
    assert "completed" not in (captured.out + captured.err).lower()

    _assert_mutation_observed_in_real_tx(recorder.events, (bank_norm, impl_norm), expect_rollback=True)
    assert _before_bs(duckdb_store) == before, "both UPDATEs must be rolled back, not just the second"

    backup_dirs = sorted((bs_env.duckdb_path.parent / ".planning").glob("maintenance-backup-bs-subjects-*"))
    assert len(backup_dirs) == 1
    _assert_repair_backup(backup_dirs[0] / "balance_sheet_subjects.parquet", before)
    assert not (bs_env.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
    assert not (bs_env.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()


def test_repair_bs_default_dry_run_reads_only_no_lock_no_backup(
    monkeypatch: pytest.MonkeyPatch, bs_env: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(bs_env)
    _seed_repair(duckdb_store)
    before = _before_bs(duckdb_store)
    recorder = MutationRecorder(bs_env.duckdb_path)
    _install_recording_store(monkeypatch, bs_repair, bs_env, recorder)
    monkeypatch.setattr(bs_repair, "exclusive_update", _forbidden)

    assert bs_repair.main([]) == 0
    out = capsys.readouterr().out
    assert '"mode": "DRY-RUN"' in out
    assert "[dry-run] 未写库" in out
    assert recorder.events == [], f"dry-run must not open writer/transaction: {recorder.events}"
    assert _before_bs(duckdb_store) == before
    assert not (tmp_path / ".planning").exists()
    assert not (bs_env.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
    assert not (bs_env.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()


def test_repair_bs_rejects_non_scratch_backup_root_bounded(
    monkeypatch: pytest.MonkeyPatch, bs_env: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(bs_env)
    _seed_repair(duckdb_store)
    before = _before_bs(duckdb_store)
    recorder = MutationRecorder(bs_env.duckdb_path)
    _install_recording_store(monkeypatch, bs_repair, bs_env, recorder)

    outside_target = tmp_path.parent / "outside-junction-target"
    outside_target.mkdir()
    junction = tmp_path / "junction-escape"
    _make_directory_link(junction, outside_target)
    existing_file = tmp_path / "existing-file-not-dir.bin"
    existing_file.write_text("x", encoding="utf-8")
    bad_roots = (
        str(tmp_path.parent / "escaped-backup"),                      # absolute outside run_root
        "../escaped-backup",                                         # relative traversal outside run_root
        str(tmp_path / ".planning" / ".." / ".." / "escaped-backup"),  # nested .. escape
        str(tmp_path.parent / (tmp_path.name + "-sibling")),        # sibling-prefix of run_root
        str(PROJECT_ROOT / "scripts" / "not-scratch"),              # repo non-scratch path
        str(junction),                                               # resolved junction target outside
        str(junction / "nested"),                                    # child through junction
        str(existing_file),                                          # inside run_root but not a directory
    )
    try:
        for bad_root in bad_roots:
            assert bs_repair.main(["--yes", "--backup-root", bad_root]) == 2
            captured = capsys.readouterr()
            assert captured.out == "", f"invalid backup dest must not emit evidence: {captured.out!r}"
            assert "[ERROR]" in captured.err and "--backup-root" in captured.err, captured.err
            assert "completed" not in (captured.out + captured.err).lower()
            assert recorder.events == [], "invalid backup dest must fail before lock/transaction"
            assert not (bs_env.duckdb_path.parent / UPDATE_LOCK_NAME).exists()
            assert not (bs_env.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()
        assert not (tmp_path.parent / "escaped-backup").exists()
        assert not (tmp_path.parent / (tmp_path.name + "-sibling")).exists()
        assert not any(outside_target.glob("maintenance-backup-*"))
        assert not (tmp_path / ".planning").exists()
        assert _before_bs(duckdb_store) == before
    finally:
        _remove_directory_link(junction)


def test_repair_bs_formal_backup_root_resolves_only_protected_project_planning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Formal policy: only resolved project_root()/.planning (+ basename sibling guard)."""
    project = tmp_path / "project"
    planning = project / ".planning"
    planning.mkdir(parents=True)
    fake_paths = types.SimpleNamespace(env=VdEnv.FORMAL, run_root=project / "data")
    monkeypatch.setattr(bs_repair, "project_root", lambda: project)

    assert bs_repair._resolve_backup_root(".planning", fake_paths) == canonicalize_path(planning)
    assert bs_repair._resolve_backup_root(".planning/sub/..", fake_paths) == canonicalize_path(planning)
    assert bs_repair._resolve_backup_root(str(planning / "sub"), fake_paths) == canonicalize_path(
        planning / "sub"
    )

    outside_target = tmp_path / "formal-outside-target"
    outside_target.mkdir()
    junction = planning / "junction-out"
    _make_directory_link(junction, outside_target)
    not_dir = planning / "not-a-dir.bin"
    not_dir.write_text("x", encoding="utf-8")
    try:
        rejected = [
            str(project),                                      # project root itself
            str(project / ".planning-evil"),                   # basename sibling-prefix
            str(project / ".planning2"),                       # basename sibling
            str(planning / ".." / "escape"),                   # traversal out of .planning
            str(project / "scripts" / "not-scratch"),          # repo non-scratch dir
            str(project / "data" / "backup"),                  # formal run_root is NOT backup scratch
            str(tmp_path / "outside"),                         # absolute outside project
            "../escape",                                       # relative traversal outside project
            str(junction),                                     # resolved junction target outside
            str(junction / "nested"),                          # child through junction
            str(not_dir),                                      # inside allowed root but a file
        ]
        for raw_root in rejected:
            with pytest.raises(PathIsolationError):
                bs_repair._resolve_backup_root(raw_root, fake_paths)
    finally:
        _remove_directory_link(junction)


def test_repair_bs_accepts_scratch_quote_path_and_escapes_copy_literal(
    monkeypatch: pytest.MonkeyPatch, bs_env: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(bs_env)
    _seed_repair(duckdb_store)
    before = _before_bs(duckdb_store)
    recorder = MutationRecorder(bs_env.duckdb_path)
    _install_recording_store(monkeypatch, bs_repair, bs_env, recorder)
    backup_root = tmp_path / "backup's root"

    assert bs_repair.main(["--yes", "--backup-root", str(backup_root)]) == 0
    evidence = json.loads(capsys.readouterr().out)
    backup_path = Path(evidence["backup"]["path"])
    assert "'" in str(backup_path) and backup_path.is_file()
    assert backup_root in canonicalize_path(backup_path).parents
    _assert_repair_backup(backup_path, before)
    assert "''" in evidence["backup"]["restore_hint"], "COPY path literal must escape single quotes"
    copy_sql = next(e[1] for e in recorder.events if e[0] == "execute" and e[1].startswith("COPY "))
    assert "''" in copy_sql, copy_sql
    assert _before_bs(duckdb_store) == _expected_repair_after(before)


def test_repair_bs_lock_conflict_fails_bounded_without_write(
    monkeypatch: pytest.MonkeyPatch, bs_env: DatabasePathSet,
    duckdb_store: DuckDBStore, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    import time

    _assert_isolated_temp(bs_env)
    _seed_repair(duckdb_store)
    before = _before_bs(duckdb_store)
    recorder = MutationRecorder(bs_env.duckdb_path)
    _install_recording_store(monkeypatch, bs_repair, bs_env, recorder)
    lock = bs_env.duckdb_path.parent / UPDATE_LOCK_NAME
    lock.write_text(f"pid={os.getpid()}\ntime={time.time()}\n", encoding="ascii")

    assert bs_repair.main(["--yes"]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "写锁" in captured.err and "completed" not in (captured.out + captured.err).lower()
    assert lock.exists(), "existing holder lock must not be removed"
    assert recorder.events == [], "lock conflict must not enter a write transaction"
    assert _before_bs(duckdb_store) == before
    assert not (bs_env.duckdb_path.parent / DUCK_WRITE_LOCK_NAME).exists()
    assert not (bs_env.duckdb_path.parent / ".planning").exists()
