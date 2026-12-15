"""Task-207 regression: 保险负债修复的真事务、canonical 备份与写锁边界。

本文件只用 scoped_pytest 建出的临时 DuckDB 根（VD_ENV=test），绝不读取/写入正式库。
所有写入都走真实 DuckDBStore.transaction()；测试代理只观察真实事务栈并注入故障，
不把核心库事务替换成伪事务。
"""

from __future__ import annotations

import ast
import contextlib
import os
from pathlib import Path
from typing import Any

import pytest

from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import DatabasePathSet, VdEnv
from app.core.storage.update_lock import UpdateLockError
from scripts import _maintenance_safety
from scripts import repair_insurance_contract_liability as insurance
from tests.support.seed import Seed

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
REPAIR_SOURCE = SCRIPTS_DIR / "repair_insurance_contract_liability.py"
LOCK_NAME = ".value-dashboard.update.lock"
MISSING = object()


def _assert_isolated(paths: DatabasePathSet) -> None:
    """先证明测试根是 wrapper 建的临时根，而不是正式 data/。"""
    run_root = Path(os.environ["VD_TEST_RUN_ROOT"]).resolve()
    assert os.environ.get("VD_ENV") == "test"
    assert paths.env is VdEnv.TEST
    assert run_root.is_dir()
    assert run_root in paths.duckdb_path.resolve().parents
    assert run_root in paths.sqlite_path.resolve().parents
    formal = (PROJECT_ROOT / "data" / "valuedashboard.duckdb").resolve()
    assert paths.duckdb_path.resolve() != formal


def _seed_stock(duck: DuckDBStore, code: str, name: str, *, sw_level2: str | None = "保险Ⅱ") -> None:
    Seed(duck).stock(
        code,
        name=name,
        exchange="SSE",
        listing_date="2010-01-05",
        is_listed=True,
        is_st=False,
        is_suspended=False,
        sw_level1="非银金融" if sw_level2 else "食品饮料",
        sw_level2=sw_level2,
        csrc_l1="金融业" if sw_level2 else "制造业",
        total_shares=100,
        circ_shares=80,
    )


def _seed_balance(
    duck: DuckDBStore, code: str, report_date: str, *,
    contract_liabilities: float | None,
    total_liabilities: float,
) -> None:
    Seed(duck).balance(
        code, report_date,
        total_assets=total_liabilities * 1.1,
        total_liabilities=total_liabilities,
        total_equity=total_liabilities * 0.1,
        contract_liabilities=contract_liabilities,
    )


def _seed_target_fixture(duck: DuckDBStore) -> None:
    """2 只保险股各 1 个目标行 + 同股不应命中的行 + 非保险低占比行。"""
    _seed_stock(duck, "601318", "中国平安")
    _seed_stock(duck, "601628", "中国人寿")
    _seed_stock(duck, "600519", "贵州茅台", sw_level2=None)
    _seed_balance(duck, "601318", "2025-12-31", contract_liabilities=5_360_910_000_000, total_liabilities=11_653_115_000_000)
    _seed_balance(duck, "601628", "2025-12-31", contract_liabilities=5_825_026_000_000, total_liabilities=6_248_298_000_000)
    # 保险股但早于 CAS25（旧准则；必须保留）
    _seed_balance(duck, "601318", "2013-12-31", contract_liabilities=49_156_000_000, total_liabilities=537_217_000_000)
    # 保险股、CAS25 之后但占比 < 0.25（真实合同负债；必须保留）
    _seed_balance(duck, "601318", "2024-06-30", contract_liabilities=1_000_000_000, total_liabilities=10_000_000_000)
    # 非保险股、低占比（不在行业判据内；必须保留且 scope_breach=0）
    _seed_balance(duck, "600519", "2025-12-31", contract_liabilities=8_006_739_780.94, total_liabilities=49_875_590_112.37)


def _seed_zero_candidate_fixture(duck: DuckDBStore) -> None:
    """没有任何行命中清理判据；但每行都是必须完整保留的 canary。

    - 601318：保险股，但早于 CAS25（旧准则口径，必须保留）
    - 601318：保险股，CAS25 后但占比 < 0.25（真实合同负债，必须保留）
    - 600519：非保险股且高占比（行业判据外，必须保留）
    """
    _seed_stock(duck, "601318", "中国平安")
    _seed_stock(duck, "600519", "贵州茅台", sw_level2=None)
    _seed_balance(duck, "601318", "2013-12-31", contract_liabilities=49_156_000_000, total_liabilities=537_217_000_000)
    _seed_balance(duck, "601318", "2024-06-30", contract_liabilities=1_000_000_000, total_liabilities=10_000_000_000)
    _seed_balance(duck, "600519", "2025-12-31", contract_liabilities=40_000_000_000, total_liabilities=49_875_590_112.37)


def _snapshot(duck: DuckDBStore) -> dict[str, float | None]:
    rows = duck.read_query(
        "SELECT stock_code, CAST(report_date AS VARCHAR) AS d, contract_liabilities "
        "FROM balance_sheet ORDER BY stock_code, report_date"
    )
    return {
        f"{row['stock_code']}@{str(row['d'])[:10]}": row["contract_liabilities"]
        for row in rows
    }


def _backup_snapshot(duck: DuckDBStore, backup_dir: str) -> dict[str, float | None]:
    parquet = Path(backup_dir) / "balance_sheet.parquet"
    assert parquet.is_file(), f"canonical backup missing: {parquet}"
    path_sql = str(parquet).replace("'", "''")
    rows = duck.read_query(
        "SELECT stock_code, CAST(report_date AS VARCHAR) AS d, contract_liabilities "
        f"FROM read_parquet('{path_sql}') ORDER BY stock_code, report_date"
    )
    return {
        f"{row['stock_code']}@{str(row['d'])[:10]}": row["contract_liabilities"]
        for row in rows
    }


def _lock_file(paths: DatabasePathSet) -> Path:
    return paths.duckdb_path.parent / LOCK_NAME


def _redirect_backup_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "backup-project-root"
    root.mkdir()
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", root)
    return root


def _update_execute_lineno() -> int:
    """当前 AST 中 repair() 内唯一 `execute(build_update_sql(...))` 的行号。

    不写死源码行：写契约检查/注释等改动会让行号平移，但 scanner finding 必须
    仍按 path/table/op 语义选中真实 SQL 执行点（task-216 F3）。
    """
    tree = ast.parse(REPAIR_SOURCE.read_text(encoding="utf-8"))
    repair_fn = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "repair"
    )
    update_calls = [
        node for node in ast.walk(repair_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
        and node.args
        and isinstance(node.args[0], ast.Call)
        and isinstance(node.args[0].func, ast.Name)
        and node.args[0].func.id == "build_update_sql"
    ]
    assert len(update_calls) == 1, "repair() must contain exactly one execute(build_update_sql(...))"
    return update_calls[0].lineno


class _ObservedConn:
    """Proxy real DuckDB connection: record ops/lock state, never replace execute."""

    def __init__(self, raw: Any, events: list[tuple[Any, ...]], lock_file: Path) -> None:
        self._raw = raw
        self._events = events
        self._lock_file = lock_file

    def execute(self, sql: str, params: Any = MISSING) -> Any:
        self._events.append(("execute", self._lock_file.exists(), sql))
        if params is MISSING:
            return self._raw.execute(sql)
        return self._raw.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _ObservedStore:
    """Real DuckDBStore wrapper: calls real write_connection()/transaction()."""

    def __init__(self, inner: DuckDBStore, events: list[tuple[Any, ...]], lock_file: Path) -> None:
        self._inner = inner
        self._events = events
        self._lock_file = lock_file

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @contextlib.contextmanager
    def write_connection(self, *args: Any, **kwargs: Any):
        self._events.append(("write_connection", self._lock_file.exists()))
        with self._inner.write_connection(*args, **kwargs) as conn:
            yield _ObservedConn(conn, self._events, self._lock_file)
        self._events.append(("write_connection_exit", self._lock_file.exists()))

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_file.exists()))
        try:
            with self._inner.transaction(*args, **kwargs) as conn:
                yield _ObservedConn(conn, self._events, self._lock_file)
        finally:
            self._events.append(("transaction_exit", self._lock_file.exists()))


class _ReadObservedStore(_ObservedStore):
    """在 `_ObservedStore` 基础上记录候选读取：不安全写参数必须在读候选之前拒绝。"""

    def read_query(self, *args: Any, **kwargs: Any) -> Any:
        self._events.append(("read_query", args))
        return self._inner.read_query(*args, **kwargs)


class _FaultConn(_ObservedConn):
    """Inject one error after the real UPDATE has executed inside the real transaction."""

    def __init__(
        self, raw: Any, events: list[tuple[Any, ...]], lock_file: Path, state: dict[str, bool],
    ) -> None:
        super().__init__(raw, events, lock_file)
        self._state = state

    def execute(self, sql: str, params: Any = MISSING) -> Any:
        self._events.append(("execute", self._lock_file.exists(), sql))
        stripped = sql.strip()
        if stripped.startswith("UPDATE balance_sheet"):
            result = self._raw.execute(sql) if params is MISSING else self._raw.execute(sql, params)
            self._state["updated"] = True
            return result
        if self._state.get("updated") and stripped.startswith("SELECT b.stock_code"):
            self._events.append(("injected_failure", self._lock_file.exists(), sql))
            raise RuntimeError("injected after-update failure")
        if params is MISSING:
            return self._raw.execute(sql)
        return self._raw.execute(sql, params)


class _FaultStore(_ObservedStore):
    def __init__(
        self, inner: DuckDBStore, events: list[tuple[Any, ...]], lock_file: Path,
        state: dict[str, bool],
    ) -> None:
        super().__init__(inner, events, lock_file)
        self._state = state

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_file.exists()))
        try:
            with self._inner.transaction(*args, **kwargs) as conn:
                yield _FaultConn(conn, self._events, self._lock_file, self._state)
        finally:
            self._events.append(("transaction_exit", self._lock_file.exists()))


def test_write_binds_same_db_lock_canonical_backup_and_real_transaction(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_target_fixture(duckdb_store)
    backup_root = _redirect_backup_root(monkeypatch, tmp_path)
    lock_file = _lock_file(database_paths)
    before = _snapshot(duckdb_store)
    events: list[tuple[Any, ...]] = []
    observed = _ObservedStore(duckdb_store, events, lock_file)
    real_backup = insurance.backup_tables

    def recording_backup(duck_arg: Any, tables: list[str], tag: str) -> Any:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        return real_backup(duck_arg, tables, tag)

    monkeypatch.setattr(insurance, "backup_tables", recording_backup)

    report = insurance.repair(
        observed, yes=True, backup=True, lock_path=database_paths.duckdb_path,
    )

    assert report["status"] == "completed"
    assert report["transaction_committed"] is True
    assert report["selected_before"] == 2
    assert report["written"] == 2
    assert report["remaining_after"] == 0
    assert report["scope_breach_rows"] == 0
    assert report["lock_path"] == str(database_paths.duckdb_path.resolve())
    assert report["backup_tables"] == ["balance_sheet"]
    assert not lock_file.exists(), "outer exclusive_update must release after write"

    backup_events = [event for event in events if event[0] == "backup"]
    assert backup_events and backup_events[0][1:] == (True, ["balance_sheet"], "p06-contract-liab")
    assert backup_events[0][3] == "p06-contract-liab"
    tx_enter = next(index for index, event in enumerate(events) if event[0] == "transaction_enter")
    tx_exit = next(index for index, event in enumerate(events) if event[0] == "transaction_exit")
    update_index = next(
        index for index, event in enumerate(events)
        if event[0] == "execute" and event[2].strip().startswith("UPDATE balance_sheet")
    )
    assert backup_events and events.index(backup_events[0]) < tx_enter < update_index < tx_exit
    assert all(event[1] is True for event in events if event[0] in {"backup", "transaction_enter", "execute", "transaction_exit"})

    # 真实 canonical backup：parquet 是写前快照，且覆盖 balance_sheet 全部行。
    backup_dir = Path(report["backup_dir"])
    assert backup_root in backup_dir.parents
    assert _backup_snapshot(duckdb_store, report["backup_dir"]) == pytest.approx(before)
    # 只清目标行；scope 之外（CAS25 前、低占比、非保险）完整保留。
    after = _snapshot(duckdb_store)
    assert after["601318@2025-12-31"] is None
    assert after["601628@2025-12-31"] is None
    for key in before:
        if key not in {"601318@2025-12-31", "601628@2025-12-31"}:
            if before[key] is None:
                assert after[key] is None
            else:
                assert after[key] == pytest.approx(before[key])


def test_codes_scope_only_clears_selected_insurance_rows(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_target_fixture(duckdb_store)
    _redirect_backup_root(monkeypatch, tmp_path)
    before = _snapshot(duckdb_store)

    report = insurance.repair(
        duckdb_store, yes=True, codes=["601628"], backup=True,
        lock_path=database_paths.duckdb_path,
    )

    assert report["selected_before"] == 1
    assert report["written"] == 1
    assert report["remaining_after"] == 0
    assert report["selected"]["codes"] == ["601628"]
    after = _snapshot(duckdb_store)
    assert after["601628@2025-12-31"] is None
    assert after["601318@2025-12-31"] == pytest.approx(before["601318@2025-12-31"])
    assert _backup_snapshot(duckdb_store, report["backup_dir"]) == pytest.approx(before)


def test_industry_predicate_protects_non_insurance_high_ratio_row(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_stock(duckdb_store, "600519", "贵州茅台", sw_level2=None)
    _seed_stock(duckdb_store, "601318", "中国平安")
    _seed_balance(duckdb_store, "600519", "2025-12-31", contract_liabilities=40_000_000_000, total_liabilities=49_875_590_112.37)
    _seed_balance(duckdb_store, "601318", "2025-12-31", contract_liabilities=5_360_910_000_000, total_liabilities=11_653_115_000_000)
    _redirect_backup_root(monkeypatch, tmp_path)

    report = insurance.repair(duckdb_store, yes=True, backup=True, lock_path=database_paths.duckdb_path)

    assert report["selected_before"] == 1
    assert report["written"] == 1
    assert report["scope_breach_rows"] == 1, "非保险高占比行是行业门槛承重证据，必须仍被计数"
    after = _snapshot(duckdb_store)
    assert after["600519@2025-12-31"] == pytest.approx(40_000_000_000)
    assert after["601318@2025-12-31"] is None


def test_default_preview_and_dry_run_do_not_lock_backup_or_write(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_target_fixture(duckdb_store)
    backup_root = _redirect_backup_root(monkeypatch, tmp_path)
    before = _snapshot(duckdb_store)
    lock_file = _lock_file(database_paths)
    events: list[tuple[Any, ...]] = []
    observed = _ObservedStore(duckdb_store, events, lock_file)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"read-only preview called write-side helper: {args!r} {kwargs!r}")

    monkeypatch.setattr(insurance, "exclusive_update", forbidden)
    monkeypatch.setattr(insurance, "backup_tables", forbidden)
    monkeypatch.setattr(insurance, "DuckDBStore", lambda *, paths: observed)
    monkeypatch.setattr(insurance, "require_formal_maintenance_paths", lambda: database_paths)

    assert insurance.main([]) is None
    assert _snapshot(duckdb_store) == pytest.approx(before)
    assert not lock_file.exists()
    assert not (backup_root / ".planning").exists()
    assert events == []

    # 旧 caller 形态 yes=False + backup=False + lock_path=None 仍可只读预览。
    preview = insurance.repair(observed, yes=False, backup=False, lock_path=None)
    assert preview["mode"] == "dry_run"
    assert preview["dry_run"] is True
    assert preview["written"] == 0
    assert preview["selected"]["rows"] == 2
    assert _snapshot(duckdb_store) == pytest.approx(before)
    assert not lock_file.exists()
    assert events == []


def test_unsafe_write_flags_are_rejected_without_target_write(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_target_fixture(duckdb_store)
    backup_root = _redirect_backup_root(monkeypatch, tmp_path)
    before = _snapshot(duckdb_store)
    lock_file = _lock_file(database_paths)
    other = (tmp_path / "other.duckdb").resolve()

    cases = [
        ({"backup": False, "lock_path": database_paths.duckdb_path}, "backup=False"),
        ({"backup": True, "lock_path": None}, "lock_path=None"),
        ({"backup": True, "lock_path": other}, "does not match"),
    ]
    for kwargs, match in cases:
        with pytest.raises(ValueError, match=match):
            insurance.repair(duckdb_store, yes=True, **kwargs)
        assert _snapshot(duckdb_store) == pytest.approx(before), kwargs
        assert not lock_file.exists(), kwargs
        assert not (backup_root / ".planning").exists(), kwargs


def test_zero_candidates_unsafe_write_flags_raise_before_db_read_lock_backup_or_write(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """零候选（task-216 F1）：三个不安全写参数仍必须显式 ValueError。

    不仅不能 no_candidates 兜底，还必须在候选 DB 读取、锁、备份、写之前失败；
    canary 行完整，非法 lock 路径不被续用/转换。
    """
    _assert_isolated(database_paths)
    _seed_zero_candidate_fixture(duckdb_store)
    backup_root = _redirect_backup_root(monkeypatch, tmp_path)
    before = _snapshot(duckdb_store)
    lock_file = _lock_file(database_paths)
    illegal_lock = (tmp_path / "other.duckdb").resolve()
    events: list[tuple[Any, ...]] = []
    observed = _ReadObservedStore(duckdb_store, events, lock_file)

    assert insurance.select_repair_rows(duckdb_store) == [], "fixture must have zero candidates"
    assert set(before) == {
        "601318@2013-12-31", "601318@2024-06-30", "600519@2025-12-31",
    }, "zero-candidate canary rows must exist before the unsafe matrix"
    events.clear()

    cases = [
        ({"backup": False, "lock_path": database_paths.duckdb_path}, "backup=False"),
        ({"backup": True, "lock_path": None}, "lock_path=None"),
        ({"backup": True, "lock_path": illegal_lock}, "does not match"),
    ]
    for kwargs, match in cases:
        with pytest.raises(ValueError, match=match):
            insurance.repair(observed, yes=True, **kwargs)
        assert events == [], f"unsafe args must reject before candidate DB read: {kwargs}"
        assert _snapshot(duckdb_store) == pytest.approx(before), kwargs
        assert not lock_file.exists(), kwargs
        assert not illegal_lock.exists(), "illegal lock path must not be reused or converted"
        assert not (backup_root / ".planning").exists(), kwargs


def test_zero_candidates_valid_write_contract_finishes_without_lock_backup_or_dml(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """合法写契约 + 真零候选：真实 no_candidates 自由收尾，不取锁/不备份/无 DML；
    同一零候选库的 preview（yes=False，backup=False/lock_path=None）仍只读可 plan。"""
    _assert_isolated(database_paths)
    _seed_zero_candidate_fixture(duckdb_store)
    backup_root = _redirect_backup_root(monkeypatch, tmp_path)
    before = _snapshot(duckdb_store)
    lock_file = _lock_file(database_paths)
    events: list[tuple[Any, ...]] = []
    observed = _ObservedStore(duckdb_store, events, lock_file)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"zero-candidate write path called write-side helper: {args!r} {kwargs!r}")

    monkeypatch.setattr(insurance, "exclusive_update", forbidden)
    monkeypatch.setattr(insurance, "backup_tables", forbidden)

    report = insurance.repair(
        observed, yes=True, backup=True, lock_path=database_paths.duckdb_path,
    )
    assert report["status"] == "no_candidates"
    assert report["mode"] == "write"
    assert report["dry_run"] is False
    assert report["selected"]["rows"] == 0
    assert report["written"] == 0
    assert report["backup_dir"] is None
    assert _snapshot(duckdb_store) == pytest.approx(before)
    assert not lock_file.exists()
    assert not (backup_root / ".planning").exists()
    assert events == [], "valid zero-candidate write must not enter write/tx/execute paths"

    preview = insurance.repair(observed, yes=False, backup=False, lock_path=None)
    assert preview["mode"] == "dry_run"
    assert preview["dry_run"] is True
    assert preview["selected"]["rows"] == 0
    assert preview["written"] == 0
    assert _snapshot(duckdb_store) == pytest.approx(before)
    assert not lock_file.exists()
    assert not (backup_root / ".planning").exists()
    assert events == []


def test_external_update_lock_blocks_before_backup_and_write(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_target_fixture(duckdb_store)
    backup_root = _redirect_backup_root(monkeypatch, tmp_path)
    before = _snapshot(duckdb_store)
    lock_file = _lock_file(database_paths)
    lock_file.write_text(f"pid={os.getpid()}\ntime=1\n", encoding="ascii")
    events: list[tuple[Any, ...]] = []
    observed = _ObservedStore(duckdb_store, events, lock_file)
    try:
        with pytest.raises(UpdateLockError, match="another incremental update is running"):
            insurance.repair(observed, yes=True, backup=True, lock_path=database_paths.duckdb_path)
    finally:
        lock_file.unlink(missing_ok=True)
    assert _snapshot(duckdb_store) == pytest.approx(before)
    assert not (backup_root / ".planning").exists()
    assert not any(event[0] in {"backup", "write_connection", "transaction_enter", "execute"} for event in events)


def test_failure_after_update_rolls_back_all_rows_and_releases_lock(
    duckdb_store: DuckDBStore, database_paths: DatabasePathSet,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_target_fixture(duckdb_store)
    backup_root = _redirect_backup_root(monkeypatch, tmp_path)
    before = _snapshot(duckdb_store)
    lock_file = _lock_file(database_paths)
    events: list[tuple[Any, ...]] = []
    state: dict[str, bool] = {}
    fault_store = _FaultStore(duckdb_store, events, lock_file, state)

    with pytest.raises(RuntimeError, match="injected after-update failure"):
        insurance.repair(fault_store, yes=True, backup=True, lock_path=database_paths.duckdb_path)

    assert state.get("updated") is True
    assert any(event[0] == "injected_failure" and event[1] is True for event in events)
    # 真实 transaction began + real UPDATE ran under lock; error occurred after update.
    tx_enter = next(index for index, event in enumerate(events) if event[0] == "transaction_enter")
    update_index = next(
        index for index, event in enumerate(events)
        if event[0] == "execute" and event[2].strip().startswith("UPDATE balance_sheet")
    )
    failure_index = next(index for index, event in enumerate(events) if event[0] == "injected_failure")
    tx_exit = next(index for index, event in enumerate(events) if event[0] == "transaction_exit")
    assert tx_enter < update_index < failure_index < tx_exit
    assert all(event[1] is True for event in events if event[0] in {"transaction_enter", "execute", "injected_failure", "transaction_exit"})

    # 事务回滚还原全部原值（包括 UPDATE 已命中的目标行），不是只回滚后置检查。
    assert _snapshot(duckdb_store) == pytest.approx(before)
    assert not lock_file.exists(), "outer lock must be released on rollback"
    backup_dirs = sorted((backup_root / ".planning").glob("maintenance-backup-p06-contract-liab-*"))
    assert len(backup_dirs) == 1
    assert _backup_snapshot(duckdb_store, str(backup_dirs[0])) == pytest.approx(before)


def test_script_ast_keeps_original_sql_and_moves_write_into_real_transaction() -> None:
    tree = ast.parse(REPAIR_SOURCE.read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert "_no_lock" not in functions
    repair_fn = functions["repair"]
    repair_text = ast.get_source_segment(REPAIR_SOURCE.read_text(encoding="utf-8"), repair_fn) or ""
    assert "write_connection" not in repair_text
    assert "exclusive_update(lock_path)" in repair_text
    assert 'backup_tables(duck, ["balance_sheet"], "p06-contract-liab")' in repair_text
    assert "with duck.transaction() as conn:" in repair_text

    tx_with = next(
        node for node in ast.walk(repair_fn)
        if isinstance(node, ast.With)
        and any(
            isinstance(item.context_expr, ast.Call)
            and isinstance(item.context_expr.func, ast.Attribute)
            and item.context_expr.func.attr == "transaction"
            for item in node.items
        )
    )
    body = tx_with.body
    executes = [
        node for node in ast.walk(tx_with)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
    ]
    update_calls = [
        node for node in executes
        if isinstance(node.args[0], ast.Call)
        and isinstance(node.args[0].func, ast.Name)
        and node.args[0].func.id == "build_update_sql"
    ]
    assert len(update_calls) == 1
    update = update_calls[0]
    after_raises = [
        node for node in body
        if isinstance(node, ast.If)
        and any(
            isinstance(stmt, ast.Raise)
            and isinstance(stmt.exc, ast.Call)
            and isinstance(stmt.exc.func, ast.Name)
            and stmt.exc.func.id == "TargetPostconditionError"
            for stmt in node.body
        )
    ]
    assert after_raises, "after-update postcondition failure must raise inside the transaction"
    assert update.lineno < min(node.lineno for node in after_raises)
    # 原 SQL holder/validator 保留：builder 仍从原始 UPDATE_REPAIR_SQL 收窄 code IN。
    builder = functions["build_update_sql"]
    builder_text = ast.get_source_segment(REPAIR_SOURCE.read_text(encoding="utf-8"), builder) or ""
    assert "UPDATE_REPAIR_SQL" in builder_text
    assert "normalize_codes" in builder_text
    assert "b.stock_code IN" in builder_text
    validator_text = ast.get_source_segment(
        REPAIR_SOURCE.read_text(encoding="utf-8"), functions["normalize_codes"],
    ) or ""
    assert "code.isdigit()" in validator_text and "len(code) != 6" in validator_text


def test_scanner_accepts_validated_in_list_update_with_real_tx_backup_and_lock() -> None:
    from scripts.verify_no_dangerous_maintenance import scan_script

    findings = scan_script(REPAIR_SOURCE, root=SCRIPTS_DIR)
    targets = [
        finding for finding in findings
        if finding.path.name == "repair_insurance_contract_liability.py"
        and finding.table == "balance_sheet" and finding.op == "update"
    ]
    assert len(targets) == 1
    finding = targets[0]
    assert not finding.violation, finding.contract_problem
    assert finding.proof == "validated_in_list_update"
    assert finding.contract_problem == ""
    assert finding.has_lock and finding.requires_lock
    assert finding.line == _update_execute_lineno()
    assert "exclusive_update(lock_path)" in finding.evidence
    assert "validated_literal_update" in finding.evidence
