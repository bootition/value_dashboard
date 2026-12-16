"""Task-182 regression: maintenance CLI write coordination for four scripts.

Covered scripts (each keeps its original CLI and SQL):
- scripts/import_csmar.py: default/--dry-run plan must not init schema, lock,
  backup or write; --yes needs canonical confirm_destructive + one
  exclusive_update(paths.duckdb_path) covering schema init, backup and the
  single transaction with the original full-table DELETE/INSERT SQL.
- scripts/fix_core_tier1_misfill.py: default is read-only plan; --yes wraps the
  backup COPY and the original UPDATE in the same writer lock (backup first).
- scripts/repair_share_capital.py: old default was WRITE; now default/--dry-run
  is plan-only and --yes requires confirm_destructive, schema init, backup of
  stock_meta and the original UPDATE inside one writer lock.
- scripts/import_csmar_deducted_profit.py: _backup moved under the same
  exclusive_update as _apply; no nested lock; metadata/lineage/evidence kept.

Only isolated pytest temp DuckDB roots are used.  Formal database paths are
never resolved (require_formal_maintenance_paths is monkeypatched to the
fixture-validated temp DatabasePathSet in every runtime test); backups either go
to a temp project_root or a recording spy.  No HTTP, network, or production
maintenance run is performed.
"""
from __future__ import annotations

import ast
import builtins
import contextlib
import hashlib
import json
import os
import re
import sys
import time
import types
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage import duckdb_store as duckdb_store_module  # noqa: E402
from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    DatabasePathSet,
    PathIsolationError,
    VdEnv,
    canonicalize_path,
)
from app.core.storage.update_lock import exclusive_update  # noqa: E402
from scripts import _maintenance_safety  # noqa: E402
from scripts import fix_core_tier1_misfill as tier1  # noqa: E402
from scripts import import_csmar as csmar_import  # noqa: E402
from scripts import import_csmar_deducted_profit as deducted  # noqa: E402
from scripts import repair_share_capital as share_repair  # noqa: E402
from scripts.verify_no_dangerous_maintenance import scan_script  # noqa: E402

TARGETS = {
    "fix_core_tier1_misfill.py": tier1,
    "repair_share_capital.py": share_repair,
    "import_csmar_deducted_profit.py": deducted,
    "import_csmar.py": csmar_import,
}

EXPECTED_DELETE_INSERT = {
    "stock_meta": ("DELETE FROM stock_meta", "INSERT INTO stock_meta SELECT * FROM insert_df"),
    "balance_sheet": ("DELETE FROM balance_sheet", "INSERT INTO balance_sheet SELECT * FROM insert_df"),
    "income_statement": ("DELETE FROM income_statement", "INSERT INTO income_statement SELECT * FROM insert_df"),
    "cash_flow": ("DELETE FROM cash_flow", "INSERT INTO cash_flow SELECT * FROM insert_df"),
    "dividends": ("DELETE FROM dividends", "INSERT INTO dividends SELECT * FROM insert_df"),
}

EXPECTED_TIER1_UPDATE = (
    "UPDATE balance_sheet SET core_tier1_capital_adequacy_ratio = NULL "
    "WHERE core_tier1_capital_adequacy_ratio IS NOT NULL"
)
EXPECTED_REPAIR_UPDATE = (
    "UPDATE stock_meta SET total_shares = COALESCE(NULLIF(share_patch.total_shares, NULL), "
    "stock_meta.total_shares), circ_shares = COALESCE(NULLIF(share_patch.circ_shares, NULL), "
    "stock_meta.circ_shares) FROM share_patch WHERE stock_meta.stock_code = share_patch.stock_code "
    "AND (stock_meta.total_shares IS NULL OR stock_meta.total_shares = 0 "
    "OR stock_meta.circ_shares IS NULL OR stock_meta.circ_shares = 0)"
)

MISSING = object()


def _norm_sql(sql: str) -> str:
    return " ".join(sql.split()).upper()


def _assert_isolated_temp(paths: DatabasePathSet) -> Path:
    root = canonicalize_path(paths.duckdb_path.parent)
    assert paths.env is VdEnv.TEST
    assert root == canonicalize_path(paths.run_root)
    assert root.is_dir()
    project = canonicalize_path(PROJECT_ROOT)
    assert root != project and project not in root.parents, f"refusing non-temp root: {root}"
    assert paths.duckdb_path.name == "valuedashboard.duckdb"
    return root


def _update_lock(paths: DatabasePathSet) -> Path:
    return paths.duckdb_path.parent / ".value-dashboard.update.lock"


def _duck_write_lock(paths: DatabasePathSet) -> Path:
    return paths.duckdb_path.parent / ".duckdb.write.lock"


def _hold_update_lock(paths: DatabasePathSet) -> Path:
    """Create a live-owner update lock file (current process, no created drift)."""
    lock = _update_lock(paths)
    lock.write_text(f"pid={os.getpid()}\ntime={time.time()}\n", encoding="ascii")
    return lock


def _event_conn(raw: Any, events: list[tuple[Any, ...]], lock_file: Path) -> Any:
    class _Conn:
        def _caller_dataframes(self, sql: str) -> list[str]:
            # DuckDB resolves local DataFrame names (insert_df) from the direct
            # caller frame; register only names referenced by this statement while
            # the spy wraps execute (and unregister only after the cursor is used
            # for non-write reads).
            frame = sys._getframe(2)
            tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", sql))
            registered: list[str] = []
            for name, value in (frame.f_locals if frame is not None else {}).items():
                if name in tokens and isinstance(value, pd.DataFrame):
                    try:
                        raw.register(name, value)
                        registered.append(name)
                    except Exception:  # noqa: BLE001
                        pass
            return registered

        def execute(self, sql: str, params: Any = MISSING) -> Any:
            events.append(("execute", lock_file.exists(), sql))
            registered = self._caller_dataframes(sql)
            try:
                if params is MISSING:
                    return raw.execute(sql)
                return raw.execute(sql, params)
            finally:
                for name in registered:
                    with contextlib.suppress(Exception):
                        raw.unregister(name)

        def executemany(self, sql: str, params: Any = MISSING) -> Any:
            events.append(("executemany", lock_file.exists(), sql))
            registered = self._caller_dataframes(sql)
            try:
                if params is MISSING:
                    return raw.executemany(sql)
                return raw.executemany(sql, params)
            finally:
                for name in registered:
                    with contextlib.suppress(Exception):
                        raw.unregister(name)

        def __getattr__(self, name: str) -> Any:
            return getattr(raw, name)

    return _Conn()


class _EventStore:
    """Wrap a real temp DuckDBStore; record write/execute events plus lock state."""

    def __init__(self, inner: DuckDBStore, events: list[tuple[Any, ...]], lock_file: Path) -> None:
        self._inner = inner
        self._events = events
        self._lock_file = lock_file

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @contextlib.contextmanager
    def write_connection(self, *args: Any, **kwargs: Any):
        self._events.append(("write_enter", self._lock_file.exists()))
        try:
            with self._inner.write_connection(*args, **kwargs) as conn:
                yield _event_conn(conn, self._events, self._lock_file)
        finally:
            self._events.append(("write_exit", self._lock_file.exists()))

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_file.exists()))
        try:
            with self._inner.transaction(*args, **kwargs) as conn:
                yield _event_conn(conn, self._events, self._lock_file)
        finally:
            self._events.append(("transaction_exit", self._lock_file.exists()))


def _install_lock_spy(monkeypatch: pytest.MonkeyPatch, module: Any, expected: DatabasePathSet,
                      events: list[tuple[Any, ...]], lock_file: Path) -> None:
    real_lock = exclusive_update

    @contextlib.contextmanager
    def lock_spy(path: Path):
        assert path == expected.duckdb_path, f"lock must use validated DB path: {path}"
        events.append(("lock_enter", lock_file.exists()))
        try:
            with real_lock(path):
                events.append(("lock_held", lock_file.exists()))
                yield
        finally:
            events.append(("lock_exit", lock_file.exists()))

    monkeypatch.setattr(module, "exclusive_update", lock_spy)


def _target_sql_events(events: list[tuple[Any, ...]], expected_norm: str) -> list[tuple[Any, ...]]:
    expected = _norm_sql(expected_norm)
    return [e for e in events if e[0] in {"execute", "executemany"}
            and isinstance(e[2], str) and _norm_sql(e[2]) == expected]


LOCKED_KINDS = frozenset({
    "init_schema", "backup", "transaction_enter", "transaction_exit",
    "write_enter", "write_exit", "execute", "executemany",
})


def _assert_single_lock_events(events: list[tuple[Any, ...]], lock_file: Path) -> None:
    kinds = [event[0] for event in events]
    assert kinds.count("lock_enter") == 1, events
    assert kinds.count("lock_held") == 1, events
    assert kinds.count("lock_exit") == 1, events
    lock_events = [event for event in events if event[0].startswith("lock_")]
    assert [e[1] for e in lock_events] == [False, True, False], lock_events
    for event in events:
        if event[0] in LOCKED_KINDS:
            assert event[1] is True, f"{event[0]} ran without writer lock: {event!r}"
        if event[0] == "confirm":
            assert event[1] is False, f"confirm must run before lock: {event!r}"
    assert not lock_file.exists(), "writer lock must be released on exit"


def _assert_no_write_events(events: list[tuple[Any, ...]], lock_file: Path) -> None:
    for event in events:
        assert event[0] not in LOCKED_KINDS and event[0] not in {
            "lock_enter", "lock_held", "lock_exit"}, event
    assert not lock_file.exists()


def _probe_readonly_connect(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    original = duckdb_store_module._store_connect

    def probe(database: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return original(database, *args, **kwargs)

    monkeypatch.setattr(duckdb_store_module, "_store_connect", probe)
    return calls


def _forbidden(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("write-capable helper must not run in default/dry-run plan")


def _event_store_factory(database_paths: DatabasePathSet, events: list[tuple[Any, ...]],
                         lock_file: Path):
    def factory(*, paths: DatabasePathSet) -> _EventStore:
        assert paths.duckdb_path == database_paths.duckdb_path
        return _EventStore(DuckDBStore(paths=paths), events, lock_file)

    return factory


# --------------------------------------------------------------------------- #
# baseline: scanner contract, CLI surface, original SQL/registry
# --------------------------------------------------------------------------- #
def test_scanner_baseline_all_four_scripts_are_clean_and_locked() -> None:
    targets = {
        "import_csmar.py": {"balance_sheet", "income_statement", "cash_flow", "dividends", "stock_meta"},
        "fix_core_tier1_misfill.py": {"balance_sheet"},
        "repair_share_capital.py": {"stock_meta"},
        "import_csmar_deducted_profit.py": {"income_statement"},
    }
    for name, tables in targets.items():
        findings = scan_script(SCRIPTS_DIR / name, root=SCRIPTS_DIR)
        assert findings, name
        assert {f.table for f in findings} == tables, (name, [f.describe() for f in findings])
        assert all(not f.violation for f in findings), [f.describe() for f in findings]
        assert all(f.has_lock for f in findings), [f.describe() for f in findings]
        assert all("lock:" in f.evidence for f in findings), [f.describe() for f in findings]
    csmar_findings = scan_script(SCRIPTS_DIR / "import_csmar.py", root=SCRIPTS_DIR)
    assert all(f.allowlisted for f in csmar_findings)
    # fix keeps its existing --yes protocol; repair adds canonical confirm_destructive.
    fix_findings = scan_script(SCRIPTS_DIR / "fix_core_tier1_misfill.py", root=SCRIPTS_DIR)
    assert all("confirm=yes" in f.evidence for f in fix_findings), [f.describe() for f in fix_findings]
    repair_findings = scan_script(SCRIPTS_DIR / "repair_share_capital.py", root=SCRIPTS_DIR)
    assert all("confirm_destructive" in f.evidence for f in repair_findings), [
        f.describe() for f in repair_findings]
    deducted_findings = scan_script(
        SCRIPTS_DIR / "import_csmar_deducted_profit.py", root=SCRIPTS_DIR)
    assert all("confirm=yes" in f.evidence for f in deducted_findings)


@pytest.mark.parametrize(
    ("script", "flags"),
    [
        ("import_csmar.py", ("--db", "--source", "--dry-run", "--tables", "--yes")),
        ("fix_core_tier1_misfill.py", ("--yes",)),
        ("repair_share_capital.py", ("--yes", "--dry-run")),
        ("import_csmar_deducted_profit.py", ("--source", "--yes")),
    ],
)
def test_cli_help_preserves_original_flags(script: str, flags: tuple[str, ...],
                                            capsys: pytest.CaptureFixture[str]) -> None:
    module = TARGETS[script]
    with pytest.raises(SystemExit) as excinfo:
        module.main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    for flag in flags:
        assert flag in out, f"{script} lost CLI flag {flag}: {out}"


def test_original_mapping_registry_and_constants_are_unchanged() -> None:
    assert len(csmar_import.BALANCE_SHEET_MAP) == 38
    assert len(csmar_import.INCOME_STATEMENT_MAP) == 25
    assert len(csmar_import.CASH_FLOW_MAP) == 16
    assert csmar_import.BALANCE_SHEET_MAP["A001101000"] == "monetary_funds"
    assert csmar_import.INCOME_STATEMENT_MAP["B002000101"] == "parent_net_profit"
    assert csmar_import.CASH_FLOW_MAP["C006000000"] == "cash_ending"
    assert set(csmar_import.KNOWN_TABLES) == set(EXPECTED_DELETE_INSERT)
    assert tier1.COLUMN == "core_tier1_capital_adequacy_ratio"
    assert deducted.FIELD == "deducted_net_profit"
    assert deducted.CSMAR_FIELD == "F020102"
    assert (deducted.WINDOW_START, deducted.WINDOW_END) == ("2007-01-01", "2025-03-31")
    assert _norm_sql(share_repair.PATCH_SQL) == _norm_sql(EXPECTED_REPAIR_UPDATE)
    assert share_repair.REMAINING_SQL.strip().startswith("SELECT COUNT(*) AS count FROM stock_meta")
    assert "is_listed IS TRUE" in share_repair.TARGET_SQL
    assert "COALESCE(NULLIF(share_patch" in share_repair.PATCH_SQL


def test_no_conflict_probe_substitutes_for_writer_lock() -> None:
    fix_source = (SCRIPTS_DIR / "fix_core_tier1_misfill.py").read_text(encoding="utf-8")
    fix_tree = ast.parse(fix_source)
    assert not any(
        isinstance(n, ast.Call)
        and ((isinstance(n.func, ast.Name) and n.func.id == "any_write_lock_active")
             or (isinstance(n.func, ast.Attribute) and n.func.attr == "any_write_lock_active"))
        for n in ast.walk(fix_tree)
    ), "fix must not substitute a probe call for exclusive_update"
    for name in TARGETS:
        source = (SCRIPTS_DIR / name).read_text(encoding="utf-8")
        tree = ast.parse(source)
        assert "exclusive_update(paths.duckdb_path)" in source, name
        assert "nullcontext" not in source and "no_lock" not in source.lower(), name
        assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == "exclusive_update" for n in ast.walk(tree)), name


# --------------------------------------------------------------------------- #
# fix_core_tier1_misfill.py
# --------------------------------------------------------------------------- #
TIER1_SEED = (
    ("600001", date(2024, 12, 31), "annual", 100.0, 50.0, 2.0, 1.5, 10.0),
    ("600002", date(2024, 12, 31), "annual", 60.0, 40.0, 1.5, 2.0, 9.0),
    ("600003", date(2024, 12, 31), "annual", 100.0, 20.0, None, None, 8.0),
)


def _seed_tier1(duck: DuckDBStore) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO balance_sheet (stock_code, report_date, report_type, total_liabilities, "
            "total_equity, core_tier1_capital_adequacy_ratio, tier1_capital_adequacy_ratio, "
            "capital_adequacy_ratio) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", TIER1_SEED)


def _tier1_rows(duck: DuckDBStore) -> list[tuple[Any, ...]]:
    with duck.read_connection() as conn:
        return conn.execute(
            "SELECT stock_code, core_tier1_capital_adequacy_ratio FROM balance_sheet "
            "ORDER BY stock_code").fetchall()


def _tier1_backup_paths(root: Path) -> list[Path]:
    planning = root / ".planning"
    if not planning.is_dir():
        return []
    return sorted(planning.glob(
        "maintenance-backup-core-tier1-null-*/balance_sheet_core_tier1.parquet"))


def test_fix_default_dry_run_plan_reads_only_and_never_writes(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_tier1(duckdb_store)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(tier1, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(tier1, "exclusive_update", _forbidden)
    monkeypatch.setattr(tier1, "project_root", _forbidden)
    monkeypatch.setattr(tier1, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    connect_calls = _probe_readonly_connect(monkeypatch)
    assert tier1.main([]) == 0
    out = capsys.readouterr().out
    assert "[DRY RUN] 将要置 NULL 的行数：2" in out, out
    assert "[BACKUP]" not in out and "[OK]" not in out
    assert connect_calls and all(call.get("read_only") is True for call in connect_calls), connect_calls
    _assert_no_write_events(events, lock_file)
    assert _tier1_rows(duckdb_store) == [
        ("600001", 2.0), ("600002", 1.5), ("600003", None)]
    assert _tier1_backup_paths(tmp_path) == []
    assert not _duck_write_lock(database_paths).exists()


def test_fix_explicit_yes_backs_up_first_then_updates_under_one_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_tier1(duckdb_store)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(tier1, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(tier1, "project_root", lambda: tmp_path)
    monkeypatch.setattr(tier1, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    _install_lock_spy(monkeypatch, tier1, database_paths, events, lock_file)
    assert tier1.main(["--yes"]) == 0
    out = capsys.readouterr().out
    assert "[BACKUP]" in out and "[OK]" in out and "2 -> 0" in out, out
    _assert_single_lock_events(events, lock_file)
    kinds = [e[0] for e in events]
    # Connection-agnostic transactional contract: the backup COPY and the target
    # DML must both run under the held writer lock and inside the same real
    # transaction (BEGIN/COMMIT), with COPY before the target DML.  A single
    # transaction connection or a dual backup helper + target transaction are
    # both acceptable as long as the cohort backup precedes the target write.
    assert kinds.index("lock_held") < kinds.index("transaction_enter")
    assert kinds.count("transaction_enter") == 1 and kinds.count("transaction_exit") == 1
    tx_enter = kinds.index("transaction_enter")
    tx_exit = kinds.index("transaction_exit")
    assert kinds.index("transaction_exit") < kinds.index("lock_exit")
    target = _target_sql_events(events, EXPECTED_TIER1_UPDATE)
    assert len(target) == 1, events
    assert target[0][1] is True
    copy_events = [e for e in events if e[0] == "execute"
                   and "COPY (select stock_code, report_date" in e[2]]
    assert len(copy_events) == 1 and copy_events[0][1] is True, events
    copy_index = events.index(copy_events[0])
    target_index = events.index(target[0])
    assert tx_enter < copy_index < target_index < tx_exit, (
        "backup COPY and target UPDATE must both be committed by the same transaction",
        events,
    )
    backups = _tier1_backup_paths(tmp_path)
    assert len(backups) == 1 and backups[0].is_file()
    assert _tier1_rows(duckdb_store) == [("600001", None), ("600002", None), ("600003", None)]
    assert not _duck_write_lock(database_paths).exists()


def test_fix_zero_candidates_never_locks_or_writes_even_with_yes(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    with duckdb_store.write_connection() as conn:
        conn.execute(
            "INSERT INTO balance_sheet (stock_code, report_date, report_type, total_liabilities, "
            "total_equity, core_tier1_capital_adequacy_ratio) VALUES ('600001', DATE '2024-12-31', "
            "'annual', 10, 5, NULL)")
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(tier1, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(tier1, "exclusive_update", _forbidden)
    monkeypatch.setattr(tier1, "project_root", _forbidden)
    assert tier1.main(["--yes"]) == 0
    out = capsys.readouterr().out
    assert "没有需要清理的行" in out
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()
    assert _tier1_backup_paths(tmp_path) == []


def test_fix_lock_conflict_and_invalid_path_fail_closed(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_tier1(duckdb_store)
    lock_file = _hold_update_lock(database_paths)
    monkeypatch.setattr(tier1, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(tier1, "project_root", _forbidden)
    before = _tier1_rows(duckdb_store)
    assert tier1.main(["--yes"]) == 3
    assert "写锁" in capsys.readouterr().err
    assert lock_file.exists(), "existing holder lock must not be removed"
    assert _tier1_rows(duckdb_store) == before
    lock_file.unlink()

    def reject() -> DatabasePathSet:
        raise PathIsolationError("not a formal maintenance path")

    monkeypatch.setattr(tier1, "require_formal_maintenance_paths", reject)
    assert tier1.main(["--yes"]) == 2
    assert _tier1_rows(duckdb_store) == before


# --------------------------------------------------------------------------- #
# repair_share_capital.py
# --------------------------------------------------------------------------- #
SHARE_SEED = (
    ("600001", "缺股本A", "SSE", True, 0, 0),
    ("000001", "缺股本B", "SZSE", True, None, 200_000_000),
    ("000002", "正常", "SZSE", True, 500_000_000, 400_000_000),
)


def _seed_share_meta(duck: DuckDBStore) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, is_listed, total_shares, "
            "circ_shares) VALUES (?, ?, ?, ?, ?, ?)", SHARE_SEED)


def _share_rows(duck: DuckDBStore) -> list[tuple[Any, ...]]:
    with duck.read_connection() as conn:
        return conn.execute(
            "SELECT stock_code, total_shares, circ_shares FROM stock_meta ORDER BY stock_code"
        ).fetchall()


def _mock_share_fetch(monkeypatch: pytest.MonkeyPatch, calls: list[str] | None = None,
                      module: Any = share_repair) -> None:
    def sse() -> dict[str, dict[str, float | None]]:
        if calls is not None:
            calls.append("sse")
        return {"600001": {"total_shares": 1_000_000_000.0, "circ_shares": 800_000_000.0}}

    def szse() -> dict[str, dict[str, float | None]]:
        if calls is not None:
            calls.append("szse")
        return {"000001": {"total_shares": 300_000_000.0, "circ_shares": 150_000_000.0}}

    monkeypatch.setattr(module, "_fetch_sse_shares", sse)
    monkeypatch.setattr(module, "_fetch_szse_bse_shares", szse)


def _parse_json_stdout(text: str) -> dict[str, Any]:
    return json.loads(text)


def test_repair_default_dry_run_plans_without_schema_lock_backup_or_write(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_share_meta(duckdb_store)
    lock_file = _update_lock(database_paths)
    calls: list[str] = []
    _mock_share_fetch(monkeypatch, calls)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(share_repair, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(share_repair, "backup_tables", _forbidden)
    monkeypatch.setattr(share_repair, "confirm_destructive", _forbidden)
    monkeypatch.setattr(share_repair, "exclusive_update", _forbidden)
    monkeypatch.setattr(builtins, "input",
                        lambda *a: (_ for _ in ()).throw(AssertionError("dry-run must not prompt")))
    monkeypatch.setattr(share_repair, "DuckDBStore", _event_store_factory(database_paths, [], lock_file))
    expected = [("000001", None, 200_000_000), ("000002", 500_000_000, 400_000_000),
                ("600001", 0, 0)]
    assert share_repair.main([]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    assert report["mode"] == "dry-run" and report["yes"] is False
    assert report["planned"] == 2 and report["written"] == 0 and report["updated"] == 0
    assert report["preview_planned"] == 2 and report["locked_candidates"] is None
    assert report["status"] == "dry_run_ready"
    assert calls == ["sse", "szse"]
    assert _share_rows(duckdb_store) == expected
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()
    # legacy --dry-run keeps read-only plan semantics
    assert share_repair.main(["--dry-run"]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    assert report["mode"] == "dry-run" and report["written"] == 0
    assert _share_rows(duckdb_store) == expected


def test_repair_explicit_yes_init_backup_update_single_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_share_meta(duckdb_store)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    _mock_share_fetch(monkeypatch)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, share_repair, database_paths, events, lock_file)
    real_confirm = _maintenance_safety.confirm_destructive

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", lock_file.exists(), yes))
        return real_confirm(yes)

    def init_spy(store: Any) -> None:
        events.append(("init_schema", lock_file.exists()))

    def backup_spy(store: Any, tables: list[str], *, tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        return database_paths.run_root / "fake-backup-share-capital"

    monkeypatch.setattr(share_repair, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(share_repair, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(share_repair, "backup_tables", backup_spy)
    monkeypatch.setattr(share_repair, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    assert share_repair.main(["--yes"]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    _assert_single_lock_events(events, lock_file)
    kinds = [e[0] for e in events]
    assert kinds.count("confirm") == 1 and events[kinds.index("confirm")][2] is True
    assert kinds.index("confirm") < kinds.index("lock_enter") < kinds.index("init_schema")
    assert kinds.index("init_schema") < kinds.index("backup")
    backup = next(e for e in events if e[0] == "backup")
    assert backup[2] == ["stock_meta"] and backup[3] == "repair-share-capital"
    target = _target_sql_events(events, EXPECTED_REPAIR_UPDATE)
    assert len(target) == 1 and target[0][1] is True, events
    assert events.index(backup) < events.index(target[0]), "backup must precede original UPDATE"
    tx_enters = [i for i, e in enumerate(events) if e[0] == "transaction_enter"]
    tx_exits = [i for i, e in enumerate(events) if e[0] == "transaction_exit"]
    assert tx_enters and tx_exits and tx_enters[0] < events.index(target[0]) < tx_exits[-1]
    assert report["mode"] == "write" and report["yes"] is True
    assert report["planned"] == 2 and report["written"] == 2 and report["updated"] == 2
    assert report["preview_planned"] == 2 and report["locked_candidates"] == 2
    assert report["eligible_matched"] == 2 and report["remaining_candidates"] == 0
    assert report["changed_rows"] == 2 and report["changed_fields"] == 4
    assert report["resolved_complete"] == 2
    assert report["schema_init_started"] is True and report["schema_init_ran"] is True
    assert report["backup_started"] is True and report["backup_completed"] is True
    assert report["target_update_committed"] is True
    assert report["status"] == "completed" and report["remaining_zero"] == 0
    assert _share_rows(duckdb_store) == [
        ("000001", 300_000_000, 150_000_000), ("000002", 500_000_000, 400_000_000),
        ("600001", 1_000_000_000, 800_000_000)]
    assert not _duck_write_lock(database_paths).exists()


def test_repair_yes_dry_run_conflict_explicitly_rejected(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_share_meta(duckdb_store)
    before = _share_rows(duckdb_store)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", _forbidden)
    monkeypatch.setattr(share_repair, "DuckDBStore", _forbidden)
    with pytest.raises(SystemExit) as excinfo:
        share_repair.main(["--yes", "--dry-run"])
    assert excinfo.value.code == 2
    assert "互斥" in capsys.readouterr().err
    assert _share_rows(duckdb_store) == before


def test_repair_no_candidates_and_failed_source_write_nothing(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    lock_file = _update_lock(database_paths)
    calls: list[str] = []
    _mock_share_fetch(monkeypatch, calls)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(share_repair, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(share_repair, "backup_tables", _forbidden)
    monkeypatch.setattr(share_repair, "confirm_destructive", _forbidden)
    monkeypatch.setattr(share_repair, "exclusive_update", _forbidden)
    assert share_repair.main([]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    assert report["status"] == "no_candidates" and report["planned"] == 0, report
    assert calls == []
    assert share_repair.main(["--yes"]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    assert report["mode"] == "write" and report["status"] == "no_candidates"
    assert report["written"] == 0
    assert not lock_file.exists()

    # seeded targets but empty source fetch -> zero patches, still no write
    _seed_share_meta(duckdb_store)
    monkeypatch.setattr(share_repair, "_fetch_sse_shares", lambda: {})
    monkeypatch.setattr(share_repair, "_fetch_szse_bse_shares", lambda: {})
    before = _share_rows(duckdb_store)
    assert share_repair.main(["--yes"]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    assert report["status"] == "no_candidates" and report["written"] == 0
    assert _share_rows(duckdb_store) == before
    assert not lock_file.exists()


def test_repair_confirmation_false_and_lock_conflict_fail_closed(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_share_meta(duckdb_store)
    before = _share_rows(duckdb_store)
    _mock_share_fetch(monkeypatch)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(share_repair, "confirm_destructive", lambda yes: False)
    monkeypatch.setattr(share_repair, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(share_repair, "backup_tables", _forbidden)
    monkeypatch.setattr(share_repair, "exclusive_update", _forbidden)
    assert share_repair.main(["--yes"]) == 2
    report = _parse_json_stdout(capsys.readouterr().out)
    assert report["status"] == "aborted_unconfirmed" and report["written"] == 0
    assert _share_rows(duckdb_store) == before
    assert not _update_lock(database_paths).exists()

    lock_file = _hold_update_lock(database_paths)
    events: list[tuple[Any, ...]] = []
    monkeypatch.setattr(share_repair, "confirm_destructive",
                        lambda yes: events.append(("confirm", lock_file.exists(), yes)) or True)
    monkeypatch.setattr(share_repair, "init_duckdb_schema",
                        lambda store: events.append(("init_schema", lock_file.exists())))
    monkeypatch.setattr(share_repair, "backup_tables",
                        lambda store, tables, *, tag: events.append(("backup", lock_file.exists())))
    _install_lock_spy(monkeypatch, share_repair, database_paths, events, lock_file)
    assert share_repair.main(["--yes"]) == 3
    assert _share_rows(duckdb_store) == before
    assert lock_file.exists()
    assert not any(e[0] in {"init_schema", "backup"} for e in events), events
    lock_file.unlink()


def test_repair_invalid_path_fails_closed(monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    def reject() -> DatabasePathSet:
        raise PathIsolationError("outside maintenance path")

    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", reject)
    monkeypatch.setattr(share_repair, "DuckDBStore", _forbidden)
    with pytest.raises(SystemExit) as excinfo:
        share_repair.main(["--yes"])
    assert excinfo.value.code == 2
    assert "outside maintenance path" in capsys.readouterr().err


def test_repair_lock_time_counts_survive_concurrent_fill_delete_and_partial_columns(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Lock-time eligible updates stay truthful across concurrent candidate changes."""
    _assert_isolated_temp(database_paths)
    seed = (
        ("600010", "并发填好", "SSE", True, 0, 0),
        ("600011", "并发删除", "SSE", True, None, 200_000_000),
        ("600012", "只补流通", "SSE", True, 0, None),
        ("600013", "只补总股本", "SSE", True, 0, 0),
        ("600014", "并发部分填", "SSE", True, 0, None),
        ("600015", "并发全填", "SSE", True, None, 200_000_000),
        ("600016", "并发同值", "SSE", True, 0, None),
        ("600017", "无源无补丁", "SSE", True, 0, None),
    )
    with duckdb_store.write_connection() as conn:
        conn.executemany(
            "INSERT INTO stock_meta (stock_code, name, exchange, is_listed, total_shares, circ_shares) "
            "VALUES (?, ?, ?, ?, ?, ?)", seed)
    source = {
        "600010": {"total_shares": 1_000_000_000.0, "circ_shares": 800_000_000.0},
        "600011": {"total_shares": 300_000_000.0, "circ_shares": 150_000_000.0},
        "600012": {"total_shares": None, "circ_shares": 150_000_000.0},
        "600013": {"total_shares": 200_000_000.0, "circ_shares": None},
        "600014": {"total_shares": 300_000_000.0, "circ_shares": 100_000_000.0},
        "600015": {"total_shares": 300_000_000.0, "circ_shares": 150_000_000.0},
        "600016": {"total_shares": 300_000_000.0, "circ_shares": None},
    }
    monkeypatch.setattr(share_repair, "_fetch_sse_shares", lambda: source)
    monkeypatch.setattr(share_repair, "_fetch_szse_bse_shares", lambda: {})
    real_fetch = share_repair._fetch_patches

    def fetch_then_concurrent_writes(
        targets: list[dict],
    ) -> tuple[list[tuple[str, float | None, float | None]], dict]:
        patches, info = real_fetch(targets)
        # Another writer acts after the preview plan but before our lock.
        with duckdb_store.write_connection() as conn:
            conn.execute(
                "UPDATE stock_meta SET total_shares = ?, circ_shares = ? WHERE stock_code = '600010'",
                [1_000_000_000.0, 800_000_000.0],
            )
            conn.execute("DELETE FROM stock_meta WHERE stock_code = '600011'")
            conn.execute(
                "UPDATE stock_meta SET total_shares = ? WHERE stock_code = '600014'",
                [300_000_000.0],
            )
            conn.execute(
                "UPDATE stock_meta SET total_shares = ? WHERE stock_code = '600015'",
                [300_000_000.0],
            )
            conn.execute(
                "UPDATE stock_meta SET total_shares = ? WHERE stock_code = '600016'",
                [300_000_000.0],
            )
        return patches, info

    monkeypatch.setattr(share_repair, "_fetch_patches", fetch_then_concurrent_writes)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, share_repair, database_paths, events, lock_file)
    monkeypatch.setattr(share_repair, "confirm_destructive", lambda yes: True)
    monkeypatch.setattr(
        share_repair, "init_duckdb_schema",
        lambda store: events.append(("init_schema", lock_file.exists())))
    monkeypatch.setattr(
        share_repair, "backup_tables",
        lambda store, tables, *, tag: events.append(
            ("backup", lock_file.exists(), list(tables), tag)) or database_paths.run_root)
    monkeypatch.setattr(
        share_repair, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    assert share_repair.main(["--yes"]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    _assert_single_lock_events(events, lock_file)
    # planned=7 is only the preview; inside the lock only 4 rows still match the
    # share_patch join/predicate and only 3 rows are actually changed.
    assert report["planned"] == 7 and report["preview_planned"] == 7
    assert report["locked_candidates"] == 4 and report["eligible_matched"] == 4
    # Actual changes are snapshot-vs-current diffs, not eligible-count deltas:
    # 600012/600013/600014 each changed one field; only 600014 is fully resolved.
    assert report["changed_rows"] == 3 and report["changed_fields"] == 3
    assert report["resolved_complete"] == 1
    assert report["updated"] == 3 and report["written"] == 3
    assert report["remaining_candidates"] == 3
    # Global remaining drops from 8 target rows to 4: 600011 was deleted and
    # 600017 has no source patch, so the global difference (4) is NOT updated (3).
    assert report["remaining_zero"] == 4
    assert report["updated"] != 8 - report["remaining_zero"], report
    assert report["status"] == "completed"
    assert report["schema_init_ran"] is True and report["backup_completed"] is True
    assert report["target_update_committed"] is True
    assert _share_rows(duckdb_store) == [
        ("600010", 1_000_000_000.0, 800_000_000.0),
        ("600012", 0.0, 150_000_000.0),
        ("600013", 200_000_000.0, 0.0),
        ("600014", 300_000_000.0, 100_000_000.0),
        ("600015", 300_000_000.0, 200_000_000.0),
        ("600016", 300_000_000.0, None),
        ("600017", 0.0, None),
    ]
    target = _target_sql_events(events, EXPECTED_REPAIR_UPDATE)
    assert len(target) == 1 and target[0][1] is True, events
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()


def test_repair_zero_candidates_at_lock_discloses_schema_and_backup(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    with duckdb_store.write_connection() as conn:
        conn.execute(
            "INSERT INTO stock_meta (stock_code, name, exchange, is_listed, total_shares, circ_shares) "
            "VALUES ('600020', '并发填好', 'SSE', TRUE, 0, NULL)")
    monkeypatch.setattr(
        share_repair, "_fetch_sse_shares",
        lambda: {"600020": {"total_shares": 100_000_000.0, "circ_shares": 80_000_000.0}})
    monkeypatch.setattr(share_repair, "_fetch_szse_bse_shares", lambda: {})
    real_fetch = share_repair._fetch_patches

    def fetch_then_fill(targets: list[dict]):
        patches, info = real_fetch(targets)
        with duckdb_store.write_connection() as conn:
            conn.execute(
                "UPDATE stock_meta SET total_shares = ?, circ_shares = ? WHERE stock_code = '600020'",
                [100_000_000.0, 80_000_000.0],
            )
        return patches, info

    monkeypatch.setattr(share_repair, "_fetch_patches", fetch_then_fill)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, share_repair, database_paths, events, lock_file)
    monkeypatch.setattr(share_repair, "confirm_destructive", lambda yes: True)
    monkeypatch.setattr(
        share_repair, "init_duckdb_schema",
        lambda store: events.append(("init_schema", lock_file.exists())))
    monkeypatch.setattr(
        share_repair, "backup_tables",
        lambda store, tables, *, tag: events.append(
            ("backup", lock_file.exists(), list(tables), tag)) or database_paths.run_root)
    monkeypatch.setattr(
        share_repair, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    assert share_repair.main(["--yes"]) == 0
    report = _parse_json_stdout(capsys.readouterr().out)
    _assert_single_lock_events(events, lock_file)
    assert report["planned"] == 1 and report["locked_candidates"] == 0
    assert report["eligible_matched"] == 0
    assert report["changed_rows"] == 0 and report["changed_fields"] == 0
    assert report["resolved_complete"] == 0
    assert report["updated"] == 0 and report["written"] == 0
    assert report["status"] == "no_candidates_at_lock"
    assert report["schema_init_ran"] is True and report["backup_completed"] is True
    assert report["target_update_committed"] is True
    assert _share_rows(duckdb_store) == [("600020", 100_000_000.0, 80_000_000.0)]
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()


def test_repair_backup_failure_releases_lock_propagates_and_discloses_schema_effect(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_share_meta(duckdb_store)
    before = _share_rows(duckdb_store)
    _mock_share_fetch(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(share_repair, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, share_repair, database_paths, events, lock_file)
    monkeypatch.setattr(share_repair, "confirm_destructive", lambda yes: True)
    monkeypatch.setattr(
        share_repair, "init_duckdb_schema",
        lambda store: events.append(("init_schema", lock_file.exists())))

    def failing_backup(store: Any, tables: list[str], *, tag: str) -> Any:
        events.append(("backup_fail", lock_file.exists(), list(tables), tag))
        raise RuntimeError("backup failed")

    monkeypatch.setattr(share_repair, "backup_tables", failing_backup)
    monkeypatch.setattr(
        share_repair, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    with pytest.raises(RuntimeError, match="backup failed"):
        share_repair.main(["--yes"])
    report = _parse_json_stdout(capsys.readouterr().out)
    # Failure is not reported as completed and does not erase the schema effect.
    assert report["status"] == "failed"
    assert report["schema_init_started"] is True and report["schema_init_ran"] is True
    assert report["backup_started"] is True and report["backup_completed"] is False
    assert report["target_update_committed"] is False
    assert report["planned"] == 2 and report["updated"] == 0 and report["written"] == 0
    _assert_single_lock_events(events, lock_file)
    assert any(e[0] == "init_schema" and e[1] is True for e in events), events
    assert any(e[0] == "backup_fail" and e[1] is True for e in events), events
    assert _share_rows(duckdb_store) == before
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()


# --------------------------------------------------------------------------- #
# import_csmar_deducted_profit.py
# --------------------------------------------------------------------------- #
DEDUCTED_TARGET_ROWS = (
    ("600001", date(2024, 6, 30), "semi_annual", None),
    ("600002", date(2024, 12, 31), "annual", None),
    ("600003", date(2024, 12, 31), "annual", 7.0),
)


def _seed_deducted(duck: DuckDBStore, rows: Any = DEDUCTED_TARGET_ROWS) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO income_statement (stock_code, report_date, report_type, "
            "deducted_net_profit) VALUES (?, ?, ?, ?)", rows)


def _deducted_rows(duck: DuckDBStore) -> list[tuple[Any, ...]]:
    with duck.read_connection() as conn:
        return conn.execute(
            "SELECT stock_code, report_date, deducted_net_profit FROM income_statement "
            "ORDER BY stock_code").fetchall()


def _mock_fi_t2(monkeypatch: pytest.MonkeyPatch, source: pd.DataFrame | None = None) -> pd.DataFrame:
    frame = source if source is not None else pd.DataFrame({
        "stock_code": ["600001", "600002", "600003", "900001"],
        "report_date": [date(2024, 6, 30), date(2024, 12, 31), date(2024, 12, 31), date(2024, 12, 31)],
        "F020102": [11.5, 22.5, 33.5, 44.5],
    })
    monkeypatch.setattr(deducted, "_load_fi_t2", lambda source_dir: frame)
    return frame


def _deducted_evidence_files(root: Path) -> list[Path]:
    directory = root / ".planning" / "2026-09-17-datapackage-research" / "evidence"
    return sorted(directory.glob("b1_deducted_profit_import_*.json")) if directory.is_dir() else []


class _FaultConn:
    """Proxy a real DuckDB connection, recording ops and injecting one SQL failure."""

    def __init__(self, raw: Any, events: list[tuple[Any, ...]], lock_file: Path,
                 fail_prefix: str = "") -> None:
        self._raw = raw
        self._events = events
        self._lock_file = lock_file
        self._fail_prefix = _norm_sql(fail_prefix) if fail_prefix else ""

    def execute(self, sql: str, params: Any = MISSING) -> Any:
        self._events.append(("execute", self._lock_file.exists(), sql))
        if self._fail_prefix and _norm_sql(sql).startswith(self._fail_prefix):
            self._events.append(("injected_failure", self._lock_file.exists(), sql))
            raise RuntimeError(f"injected failure after SQL prefix {self._fail_prefix!r}")
        if params is MISSING:
            return self._raw.execute(sql)
        return self._raw.execute(sql, params)

    def register(self, name: str, value: Any) -> Any:
        self._events.append(("register", name))
        return self._raw.register(name, value)

    def unregister(self, name: str) -> Any:
        self._events.append(("unregister", name))
        return self._raw.unregister(name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _FaultStore:
    """Real temp DuckDBStore + event/fault proxy for transaction failure tests."""

    def __init__(self, inner: DuckDBStore, events: list[tuple[Any, ...]], lock_file: Path,
                 fail_prefix: str = "") -> None:
        self._inner = inner
        self._events = events
        self._lock_file = lock_file
        self._fail_prefix = fail_prefix

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @contextlib.contextmanager
    def write_connection(self, *args: Any, **kwargs: Any):
        self._events.append(("write_enter", self._lock_file.exists()))
        try:
            with self._inner.write_connection(*args, **kwargs) as conn:
                yield _FaultConn(conn, self._events, self._lock_file)
        finally:
            self._events.append(("write_exit", self._lock_file.exists()))

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_file.exists()))
        try:
            with self._inner.transaction(*args, **kwargs) as conn:
                yield _FaultConn(conn, self._events, self._lock_file, self._fail_prefix)
        finally:
            self._events.append(("transaction_exit", self._lock_file.exists()))
def test_deducted_default_dry_run_plan_reads_only_and_never_writes(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_deducted(duckdb_store)
    _mock_fi_t2(monkeypatch)
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(deducted, "exclusive_update", _forbidden)
    monkeypatch.setattr(deducted, "_backup", _forbidden)
    monkeypatch.setattr(deducted, "_apply", _forbidden)
    monkeypatch.setattr(deducted, "guard_writable_or_exit", _forbidden)
    monkeypatch.setattr(deducted, "DuckDBStore", _event_store_factory(database_paths, [], lock_file))
    before = _deducted_rows(duckdb_store)
    assert deducted.main(["--source", str(tmp_path)]) == 0
    assert _deducted_rows(duckdb_store) == before
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()
    assert _deducted_evidence_files(tmp_path) == []


def test_deducted_explicit_yes_backup_and_apply_share_one_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_deducted(duckdb_store)
    _mock_fi_t2(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "PROJECT_ROOT", tmp_path)
    _install_lock_spy(monkeypatch, deducted, database_paths, events, lock_file)
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda path: False)
    monkeypatch.setattr(deducted, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    assert deducted.main(["--source", str(tmp_path), "--yes"]) == 0
    _assert_single_lock_events(events, lock_file)
    kinds = [e[0] for e in events]
    assert kinds.index("lock_held") < kinds.index("write_enter") < kinds.index("lock_exit")
    copy_events = [e for e in events if e[0] == "execute" and isinstance(e[2], str)
                   and e[2].startswith("COPY ")]
    assert sorted(e[2].split()[1] for e in copy_events) == [
        "fetch_batch", "income_statement", "source_audit"], copy_events
    assert all(e[1] is True for e in copy_events), copy_events
    target = [e for e in events if e[0] == "execute" and isinstance(e[2], str)
              and _norm_sql(e[2]).startswith(
                  "UPDATE INCOME_STATEMENT AS T SET DEDUCTED_NET_PROFIT = S.VALUE "
                  "FROM _STAGE_CSMAR_DEDUCTED_")
              and "AND T.DEDUCTED_NET_PROFIT IS NULL" in _norm_sql(e[2])]
    assert len(target) == 1 and target[0][1] is True, events
    assert max(events.index(e) for e in copy_events) < events.index(target[0])
    assert [e for e in events if e[0] == "write_enter" and e[1] is True]
    # Real transaction: UPDATE, fetch_batch and source_audit all run inside one
    # transaction_enter/transaction_exit pair (no autocommit write_connection).
    tx_enter = [i for i, e in enumerate(events) if e[0] == "transaction_enter"]
    tx_exit = [i for i, e in enumerate(events) if e[0] == "transaction_exit"]
    assert len(tx_enter) == 1 and len(tx_exit) == 1 and tx_enter[0] < tx_exit[0], events
    batch_target = [e for e in events if e[0] == "execute" and isinstance(e[2], str)
                    and _norm_sql(e[2]).startswith("INSERT INTO FETCH_BATCH")]
    lineage_target = [e for e in events if e[0] == "execute" and isinstance(e[2], str)
                      and _norm_sql(e[2]).startswith("INSERT INTO SOURCE_AUDIT")]
    assert len(batch_target) == 1 and len(lineage_target) == 1, events
    assert tx_enter[0] < events.index(target[0]) < events.index(batch_target[0]) < events.index(lineage_target[0]) < tx_exit[0]
    assert all(e[1] is True for e in events if e[0] in {"execute", "transaction_enter", "transaction_exit"})
    # data fields, metadata success row and lineage preserved
    assert _deducted_rows(duckdb_store) == [
        ("600001", date(2024, 6, 30), 11.5), ("600002", date(2024, 12, 31), 22.5),
        ("600003", date(2024, 12, 31), 7.0)]
    with duckdb_store.read_connection() as conn:
        batch_rows = conn.execute(
            "SELECT batch_id, data_type, source, adapter_version, fetch_time, raw_response_hash, "
            "row_count, report_date_range, confidence FROM fetch_batch").fetchall()
        audit_rows = conn.execute(
            "SELECT stock_code, field_name, report_date, value, source, fetch_batch_id, "
            "fetch_time, raw_response_hash, confidence, reason_code, api_version, "
            "effective_date, data_version, formula FROM source_audit ORDER BY stock_code").fetchall()
    assert len(batch_rows) == 1, batch_rows
    (batch_id, data_type, source, adapter_version, fetch_time, batch_hash, row_count,
     date_range, confidence) = batch_rows[0]
    assert (data_type, source, adapter_version, row_count, date_range, confidence) == (
        "income_statement", "csmar", "csmar-c17-fi_t2/1", 2, "2007-01-01~2025-03-31", "strict")
    assert batch_hash == hashlib.sha256(f"csmar:FI_T2.dta:{batch_id}".encode()).hexdigest()[:32]
    assert fetch_time is not None and getattr(fetch_time, "tzinfo", None) is None
    assert len(audit_rows) == 2
    assert [(r[0], r[1], r[3], r[4], r[8]) for r in audit_rows] == [
        ("600001", "deducted_net_profit", 11.5, "csmar", "strict"),
        ("600002", "deducted_net_profit", 22.5, "csmar", "strict"),
    ]
    for row in audit_rows:
        (code, field_name, report_date, value, row_source, row_batch, row_fetch_time,
         raw_hash, row_confidence, reason_code, api_version, effective_date,
         data_version, formula) = row
        assert field_name == deducted.FIELD and row_source == deducted.SOURCE_NAME
        assert row_batch == batch_id and row_fetch_time == fetch_time
        assert row_confidence == deducted.CONFIDENCE and reason_code is None
        # source_audit.data_version is VARCHAR in the current schema; the
        # original 14-field lineage insert writes 1 and reads back '1'.
        assert api_version == deducted.API_VERSION and int(data_version) == 1
        assert effective_date == report_date and formula == deducted.FORMULA_NOTE
        assert raw_hash == hashlib.sha256(
            f"csmar|FI_T2.dta|{code}|{report_date.isoformat()}".encode()).hexdigest()[:32]
    backups = sorted((tmp_path / ".planning").glob(
        "maintenance-backup-csmar-deducted-profit-*/income_statement.parquet"))
    assert len(backups) == 1 and backups[0].is_file()
    evidence = _deducted_evidence_files(tmp_path)
    assert len(evidence) == 1
    payload = json.loads(evidence[0].read_text(encoding="utf-8"))
    assert payload["candidate_rows"] == 2 and payload["rows_written"] == 2
    assert payload["lineage_rows"] == 2 and payload["batch_id"] == batch_id
    assert payload["backup_dir"] == str(backups[0].parents[0])
    assert payload["source_rows"] == 4
    assert not _duck_write_lock(database_paths).exists()


@pytest.mark.parametrize(("fault_prefix", "lineage_registered"), [
    ("INSERT INTO fetch_batch", False),
    ("INSERT INTO source_audit", True),
])
def test_deducted_mid_write_failure_rolls_back_update_batch_and_lineage(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, caplog: pytest.LogCaptureFixture, fault_prefix: str, lineage_registered: bool,
) -> None:
    """A real temp-DB midpoint failure after UPDATE must roll back all three writes."""
    _assert_isolated_temp(database_paths)
    _seed_deducted(duckdb_store)
    _mock_fi_t2(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda path: False)
    _install_lock_spy(monkeypatch, deducted, database_paths, events, lock_file)

    def factory(*, paths: DatabasePathSet) -> _FaultStore:
        assert paths.duckdb_path == database_paths.duckdb_path
        return _FaultStore(DuckDBStore(paths=paths), events, lock_file, fault_prefix)

    monkeypatch.setattr(deducted, "DuckDBStore", factory)
    before = _deducted_rows(duckdb_store)
    with caplog.at_level("INFO"), pytest.raises(RuntimeError, match="injected failure"):
        deducted.main(["--source", str(tmp_path), "--yes"])
    _assert_single_lock_events(events, lock_file)
    assert _deducted_rows(duckdb_store) == before, "the already-executed UPDATE must roll back"
    with duckdb_store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM fetch_batch").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM source_audit").fetchone()[0] == 0
        leftovers = conn.execute(
            "SELECT table_name AS name FROM duckdb_tables() "
            "WHERE table_name LIKE '_stage_csmar_deducted_%' "
            "OR table_name LIKE '_lineage_csmar_deducted_%' "
            "UNION ALL SELECT view_name AS name FROM duckdb_views() "
            "WHERE view_name LIKE '_stage_csmar_deducted_%' "
            "OR view_name LIKE '_lineage_csmar_deducted_%'"
        ).fetchall()
    assert leftovers == [], leftovers
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()
    assert _deducted_evidence_files(tmp_path) == []
    assert "写库完成" not in caplog.text
    # The UPDATE, batch and lineage statements are all inside one real transaction.
    update_idx = next(i for i, e in enumerate(events) if e[0] == "execute" and isinstance(e[2], str)
                      and _norm_sql(e[2]).startswith(
                          "UPDATE INCOME_STATEMENT AS T SET DEDUCTED_NET_PROFIT = S.VALUE "
                          "FROM _STAGE_CSMAR_DEDUCTED_"))
    batch_idx = next(i for i, e in enumerate(events) if e[0] == "execute" and isinstance(e[2], str)
                     and _norm_sql(e[2]).startswith("INSERT INTO FETCH_BATCH"))
    fail_idx = next(i for i, e in enumerate(events) if e[0] == "injected_failure")
    tx_enter = next(i for i, e in enumerate(events) if e[0] == "transaction_enter")
    tx_exit = max(i for i, e in enumerate(events) if e[0] == "transaction_exit")
    assert tx_enter < update_idx < batch_idx < fail_idx < tx_exit, events
    assert all(
        events[i][1] is True for i in range(tx_enter, tx_exit + 1)
        if events[i][0] in {"execute", "injected_failure", "transaction_enter", "transaction_exit"}
    )
    # Registered staging/lineage views are explicitly unregistered even on failure.
    registered = [e[1] for e in events if e[0] == "register"]
    unregistered = [e[1] for e in events if e[0] == "unregister"]
    assert len(registered) == (2 if lineage_registered else 1), events
    assert registered and all(name in unregistered for name in registered), events
    assert any(name.startswith("_stage_csmar_deducted_") for name in registered)
    assert any(name.startswith("_lineage_csmar_deducted_") for name in registered) is lineage_registered


def test_deducted_backup_failure_releases_lock_and_propagates(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_deducted(duckdb_store)
    _mock_fi_t2(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda path: False)
    _install_lock_spy(monkeypatch, deducted, database_paths, events, lock_file)

    def failing_backup(duck: DuckDBStore, tag: str) -> Path:
        events.append(("backup_fail", lock_file.exists(), tag))
        raise RuntimeError("backup failed")

    monkeypatch.setattr(deducted, "_backup", failing_backup)
    monkeypatch.setattr(deducted, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    before = _deducted_rows(duckdb_store)
    with caplog.at_level("INFO"), pytest.raises(RuntimeError, match="backup failed"):
        deducted.main(["--source", str(tmp_path), "--yes"])
    assert any(e[0] == "backup_fail" and e[1] is True for e in events), events
    assert _deducted_rows(duckdb_store) == before
    with duckdb_store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM fetch_batch").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM source_audit").fetchone()[0] == 0
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()
    assert _deducted_evidence_files(tmp_path) == []
    assert "写库完成" not in caplog.text


def test_deducted_no_candidate_and_source_failure_fail_closed(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_deducted(duckdb_store)
    lock_file = _update_lock(database_paths)
    # non-matching source -> empty plan
    _mock_fi_t2(monkeypatch, pd.DataFrame({
        "stock_code": ["900001"], "report_date": [date(2024, 12, 31)], "F020102": [44.5]}))
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(deducted, "exclusive_update", _forbidden)
    monkeypatch.setattr(deducted, "_backup", _forbidden)
    monkeypatch.setattr(deducted, "_apply", _forbidden)
    monkeypatch.setattr(deducted, "guard_writable_or_exit", _forbidden)
    expected = [
        ("600001", date(2024, 6, 30), None), ("600002", date(2024, 12, 31), None),
        ("600003", date(2024, 12, 31), 7.0)]
    assert deducted.main(["--source", str(tmp_path), "--yes"]) == 0
    assert _deducted_rows(duckdb_store) == expected
    assert not lock_file.exists()
    assert _deducted_evidence_files(tmp_path) == []

    # source failure: loader raises before any lock/backup/write
    def missing(source_dir: Path) -> pd.DataFrame:
        raise FileNotFoundError(f"找不到 CSMAR 源文件: {source_dir / 'FI_T2.dta'}")

    monkeypatch.setattr(deducted, "_load_fi_t2", missing)
    with pytest.raises(FileNotFoundError):
        deducted.main(["--source", str(tmp_path / "missing"), "--yes"])
    assert _deducted_rows(duckdb_store) == expected
    assert not lock_file.exists()
    assert _deducted_evidence_files(tmp_path) == []


def test_deducted_lock_conflict_is_enforced_by_real_lock_not_just_probe(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_deducted(duckdb_store)
    _mock_fi_t2(monkeypatch)
    lock_file = _hold_update_lock(database_paths)
    before = _deducted_rows(duckdb_store)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(deducted, "_backup", _forbidden)
    monkeypatch.setattr(deducted, "_apply", _forbidden)
    # probe detects the held lock and exits 3 before backups
    with pytest.raises(SystemExit) as excinfo:
        deducted.main(["--source", str(tmp_path), "--yes"])
    assert excinfo.value.code == 3
    assert _deducted_rows(duckdb_store) == before
    assert _deducted_evidence_files(tmp_path) == []
    assert lock_file.exists()
    # TOCTOU: probe lies (False) but the canonical writer lock still rejects
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda path: False)
    events: list[tuple[Any, ...]] = []
    _install_lock_spy(monkeypatch, deducted, database_paths, events, lock_file)
    with pytest.raises(SystemExit) as excinfo:
        deducted.main(["--source", str(tmp_path), "--yes"])
    assert excinfo.value.code == 3
    assert _deducted_rows(duckdb_store) == before
    assert not any(e[0] in {"write_enter", "execute"} for e in events), events
    assert lock_file.exists()
    lock_file.unlink()


def test_deducted_invalid_path_fails_closed(monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    def reject() -> DatabasePathSet:
        raise PathIsolationError("not formal")

    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", reject)
    with pytest.raises(SystemExit) as excinfo:
        deducted.main(["--yes"])
    assert excinfo.value.code == 2
    assert "not formal" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# import_csmar.py
# --------------------------------------------------------------------------- #
CSMAR_TABLES = ("stock_meta", "balance_sheet", "income_statement", "cash_flow", "dividends")
CSMAR_WRITE_TABLES = ("balance_sheet", "income_statement", "cash_flow", "dividends")


def _make_csmar_source(root: Path) -> Path:
    source = root / "csmar-source"
    for relative in (
        "资产负债表/FS_Combas.dta", "利润表/FS_Comins.dta",
        "现金流量表(直接法)/FS_Comscfd.dta", "股利分配/FI_T11.dta",
    ):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake-dta")
    return source


def _csmar_dta_frames(path: Path, empty: bool = False) -> pd.DataFrame:
    from scripts.import_csmar import BALANCE_SHEET_MAP, CASH_FLOW_MAP, INCOME_STATEMENT_MAP

    def base(columns: list[str]) -> pd.DataFrame:
        all_columns = ["Stkcd", "Accper", "Typrep", *columns]
        if empty:
            return pd.DataFrame({name: pd.Series(dtype=object) for name in all_columns})
        data: dict[str, list[Any]] = {
            "Stkcd": ["600001", "000001"],
            "Accper": ["2024-12-31", "2024-12-31"],
            "Typrep": ["A", "A"],
        }
        for column in columns:
            data[column] = [1.5, 2.5]
        return pd.DataFrame(data)

    if path.name == "FS_Combas.dta":
        frame = base([*BALANCE_SHEET_MAP.keys(), "ShortName"])
        if not empty:
            frame["ShortName"] = ["甲", "乙"]
        return frame
    if path.name == "FS_Comins.dta":
        return base([*INCOME_STATEMENT_MAP.keys()])
    if path.name == "FS_Comscfd.dta":
        return base([*CASH_FLOW_MAP.keys()])
    if path.name == "FI_T11.dta":
        frame = base(["F110101B"])
        if not empty:
            frame["F110101B"] = [0.5, 0.0]
        return frame
    raise AssertionError(f"unexpected dta: {path}")


def _mock_csmar_read_dta(monkeypatch: pytest.MonkeyPatch, *, empty: bool = False,
                         module: Any = csmar_import) -> None:
    monkeypatch.setattr(
        module, "_read_dta", lambda path, chunksize=100_000: _csmar_dta_frames(path, empty))


def _seed_csmar(duck: DuckDBStore) -> None:
    with duck.write_connection() as conn:
        conn.execute(
            "INSERT INTO balance_sheet (stock_code, report_date, report_type, total_assets) "
            "VALUES ('600009', DATE '2021-12-31', 'annual', 9.0)")
        conn.execute(
            "INSERT INTO stock_meta (stock_code, name, exchange) VALUES ('600009', '旧', 'SSE')")
        conn.execute(
            "INSERT INTO dividends (stock_code, ex_date, dividend_per_share) "
            "VALUES ('600009', DATE '2021-12-31', 0.5)")


def _csmar_counts(duck: DuckDBStore) -> dict[str, int]:
    counts: dict[str, int] = {}
    with duck.read_connection() as conn:
        for table in CSMAR_TABLES:
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return counts


def _dividends_rows(duck: DuckDBStore) -> list[tuple[Any, ...]]:
    with duck.read_connection() as conn:
        return conn.execute(
            "SELECT stock_code, dividend_per_share FROM dividends ORDER BY stock_code"
        ).fetchall()


def test_import_csmar_default_dry_run_plan_never_init_locks_backs_up_or_writes(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_csmar(duckdb_store)
    source = _make_csmar_source(tmp_path)
    _mock_csmar_read_dta(monkeypatch)
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(csmar_import, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(csmar_import, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(csmar_import, "backup_tables", _forbidden)
    monkeypatch.setattr(csmar_import, "confirm_destructive", _forbidden)
    monkeypatch.setattr(csmar_import, "exclusive_update", _forbidden)
    monkeypatch.setattr(csmar_import, "guard_writable_or_exit", _forbidden)
    monkeypatch.setattr(csmar_import, "DuckDBStore", _event_store_factory(database_paths, [], lock_file))
    before = _csmar_counts(duckdb_store)
    assert csmar_import.main(["--source", str(source)]) == 0
    assert _csmar_counts(duckdb_store) == before
    assert not lock_file.exists() and not _duck_write_lock(database_paths).exists()
    assert csmar_import.main(["--source", str(source), "--dry-run"]) == 0
    assert _csmar_counts(duckdb_store) == before
    for table in CSMAR_TABLES:
        expected = 1 if table == "dividends" else 2
        assert csmar_import._plan_table(table, source) == expected
    assert csmar_import._plan_table("not_a_table", source) == 0


def test_import_csmar_confirmed_yes_init_backup_and_transaction_under_one_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_csmar(duckdb_store)
    source = _make_csmar_source(tmp_path)
    _mock_csmar_read_dta(monkeypatch)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    real_confirm = _maintenance_safety.confirm_destructive
    monkeypatch.setattr(csmar_import, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, csmar_import, database_paths, events, lock_file)

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", lock_file.exists(), yes))
        return real_confirm(yes)

    def init_spy(store: Any) -> None:
        events.append(("init_schema", lock_file.exists()))

    def backup_spy(store: Any, tables: list[str], *, tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        return database_paths.run_root / "fake-backup-import-csmar"

    monkeypatch.setattr(csmar_import, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(csmar_import, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(csmar_import, "backup_tables", backup_spy)
    monkeypatch.setattr(csmar_import, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    # Happy control: dividends full-table reload matches the current schema
    # (8 columns), so the original DELETE/INSERT really executes in one
    # transaction under the single writer lock, after the backup.
    assert csmar_import.main([
        "--source", str(source), "--yes", "--tables", "dividends"]) == 0
    _assert_single_lock_events(events, lock_file)
    kinds = [e[0] for e in events]
    assert events[kinds.index("confirm")][2] is True
    assert kinds.index("confirm") < kinds.index("lock_enter") < kinds.index("lock_held")
    assert kinds.index("lock_held") < kinds.index("init_schema") < kinds.index("backup")
    assert kinds.index("backup") < kinds.index("transaction_enter")
    backup = next(e for e in events if e[0] == "backup")
    assert backup[2] == ["dividends"] and backup[3] == "import-csmar"
    delete_sql, insert_sql = EXPECTED_DELETE_INSERT["dividends"]
    deletes = _target_sql_events(events, _norm_sql(delete_sql))
    inserts = _target_sql_events(events, _norm_sql(insert_sql))
    assert len(deletes) == 1 and deletes[0][1] is True, events
    assert len(inserts) == 1 and inserts[0][1] is True, events
    assert events.index(backup) < events.index(deletes[0]) < events.index(inserts[0])
    assert kinds.index("transaction_enter") < events.index(deletes[0])
    assert events.index(inserts[0]) < kinds.index("transaction_exit")
    verify_reads = [e for e in events if e[0] == "execute" and isinstance(e[2], str)
                    and "SELECT MIN(report_date)" in e[2]]
    assert verify_reads and all(e[1] is True for e in verify_reads), events
    with duckdb_store.read_connection() as conn:
        codes = [r[0] for r in conn.execute(
            "SELECT stock_code FROM balance_sheet ORDER BY stock_code").fetchall()]
        meta_codes = [r[0] for r in conn.execute(
            "SELECT stock_code FROM stock_meta ORDER BY stock_code").fetchall()]
        income_codes = [r[0] for r in conn.execute(
            "SELECT stock_code FROM income_statement ORDER BY stock_code").fetchall()]
        div_rows = conn.execute(
            "SELECT stock_code, dividend_per_share FROM dividends ORDER BY stock_code").fetchall()
        cf_rows = conn.execute(
            "SELECT stock_code FROM cash_flow ORDER BY stock_code").fetchall()
    assert div_rows == [("600001", 0.5)], "dividends must be truly reloaded"
    assert codes == ["600009"]
    assert meta_codes == ["600009"]
    assert income_codes == []
    assert cf_rows == []
    assert not _duck_write_lock(database_paths).exists()

    # Explicit legacy failure/rollback case (unchanged legacy behavior): the
    # original balance_sheet INSERT SELECT * supplies 42 values while the
    # current schema has 55 columns.  Task-182 must not repair that SQL: the
    # Binder error propagates (not swallowed, no completed/verify path), the
    # single transaction rolls back the preceding DELETE, and the held lock is
    # released; rows stay untouched.
    failure_events: list[tuple[Any, ...]] = []
    _install_lock_spy(monkeypatch, csmar_import, database_paths, failure_events, lock_file)
    monkeypatch.setattr(
        csmar_import, "confirm_destructive",
        lambda yes: failure_events.append(("confirm", lock_file.exists(), yes)) or True)
    monkeypatch.setattr(
        csmar_import, "init_duckdb_schema",
        lambda store: failure_events.append(("init_schema", lock_file.exists())))
    monkeypatch.setattr(
        csmar_import, "backup_tables",
        lambda store, tables, *, tag: failure_events.append(
            ("backup", lock_file.exists(), list(tables), tag)) or database_paths.run_root)
    monkeypatch.setattr(
        csmar_import, "DuckDBStore",
        _event_store_factory(database_paths, failure_events, lock_file))
    before_failure = _csmar_counts(duckdb_store)
    with pytest.raises(Exception) as excinfo:
        csmar_import.main(["--source", str(source), "--yes", "--tables", "balance_sheet"])
    assert "binder" in type(excinfo.value).__name__.lower(), type(excinfo.value)
    assert "55" in str(excinfo.value) and "42" in str(excinfo.value), str(excinfo.value)
    fkinds = [e[0] for e in failure_events]
    assert fkinds.count("lock_enter") == 1 and fkinds.count("lock_held") == 1
    assert fkinds.count("lock_exit") == 1 and fkinds.count("transaction_enter") == 1
    assert fkinds.count("transaction_exit") == 1, failure_events
    fdelete_sql, finsert_sql = EXPECTED_DELETE_INSERT["balance_sheet"]
    fdeletes = _target_sql_events(failure_events, _norm_sql(fdelete_sql))
    finserts = _target_sql_events(failure_events, _norm_sql(finsert_sql))
    assert len(fdeletes) == 1 and len(finserts) == 1, failure_events
    assert all(e[1] is True for e in fdeletes + finserts), failure_events
    assert failure_events.index(fdeletes[0]) < failure_events.index(finserts[0])
    fbackup = next(e for e in failure_events if e[0] == "backup")
    assert fbackup[1] is True and fbackup[2] == ["balance_sheet"]
    assert failure_events.index(fbackup) < failure_events.index(fdeletes[0])
    assert fkinds.index("transaction_enter") < failure_events.index(fdeletes[0])
    assert failure_events.index(finserts[0]) < fkinds.index("transaction_exit")
    assert not any(e[0] == "execute" and isinstance(e[2], str)
                   and "SELECT MIN(report_date)" in e[2] for e in failure_events), (
        "legacy Binder failure must not reach verify/completed path")
    assert _csmar_counts(duckdb_store) == before_failure, "DELETE must roll back"
    assert not lock_file.exists(), "writer lock must be released after failure"
    assert not _duck_write_lock(database_paths).exists()


def test_import_csmar_zero_candidate_source_failure_and_conflict_flags(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_csmar(duckdb_store)
    lock_file = _update_lock(database_paths)
    source = _make_csmar_source(tmp_path)
    monkeypatch.setattr(csmar_import, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(csmar_import, "exclusive_update", _forbidden)
    monkeypatch.setattr(csmar_import, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(csmar_import, "backup_tables", _forbidden)
    monkeypatch.setattr(csmar_import, "confirm_destructive", _forbidden)
    before = _csmar_counts(duckdb_store)
    monkeypatch.setattr(csmar_import, "DuckDBStore", _forbidden)
    assert csmar_import.main(["--source", str(tmp_path / "missing")]) == 1
    assert csmar_import.main(["--source", str(tmp_path / "missing"), "--yes"]) == 1
    assert _csmar_counts(duckdb_store) == before
    assert csmar_import.main(["--source", str(source), "--yes", "--dry-run"]) == 2
    assert _csmar_counts(duckdb_store) == before
    monkeypatch.setattr(csmar_import, "DuckDBStore", _event_store_factory(database_paths, [], lock_file))
    _mock_csmar_read_dta(monkeypatch, empty=True)
    assert csmar_import.main(["--source", str(source), "--tables", "balance_sheet"]) == 0
    assert csmar_import._plan_table("balance_sheet", source) == 0
    assert _csmar_counts(duckdb_store) == before
    assert not lock_file.exists()


def test_import_csmar_confirmation_false_and_interactive_eof_fail_closed(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_csmar(duckdb_store)
    source = _make_csmar_source(tmp_path)
    _mock_csmar_read_dta(monkeypatch)
    before = _csmar_counts(duckdb_store)
    real_confirm = _maintenance_safety.confirm_destructive
    assert csmar_import.confirm_destructive is real_confirm
    monkeypatch.setattr(csmar_import, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(csmar_import, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(csmar_import, "backup_tables", _forbidden)
    monkeypatch.setattr(csmar_import, "exclusive_update", _forbidden)
    monkeypatch.setattr(builtins, "input", lambda *a: (_ for _ in ()).throw(EOFError()))
    assert real_confirm(False) is False
    monkeypatch.setattr(builtins, "input", lambda *a: "no")
    assert real_confirm(False) is False
    prompts: list[tuple[Any, ...]] = []
    monkeypatch.setattr(builtins, "input", lambda *a: prompts.append(a) or "yes")
    assert real_confirm(False) is True and len(prompts) == 1
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)

    def refusing_confirm(yes: bool) -> bool:
        events.append(("confirm", lock_file.exists(), yes))
        monkeypatch.setattr(builtins, "input", lambda *a: (_ for _ in ()).throw(EOFError()))
        return real_confirm(False)

    monkeypatch.setattr(csmar_import, "confirm_destructive", refusing_confirm)
    assert csmar_import.main(["--source", str(source), "--yes"]) == 2
    assert _csmar_counts(duckdb_store) == before
    assert events == [("confirm", False, True)], events
    assert not lock_file.exists()


def test_import_csmar_lock_conflict_and_invalid_path_fail_closed(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_csmar(duckdb_store)
    source = _make_csmar_source(tmp_path)
    _mock_csmar_read_dta(monkeypatch)
    before = _csmar_counts(duckdb_store)
    lock_file = _hold_update_lock(database_paths)
    events: list[tuple[Any, ...]] = []
    monkeypatch.setattr(csmar_import, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, csmar_import, database_paths, events, lock_file)
    monkeypatch.setattr(csmar_import, "confirm_destructive", lambda yes: True)
    monkeypatch.setattr(csmar_import, "init_duckdb_schema", _forbidden)
    monkeypatch.setattr(csmar_import, "backup_tables", _forbidden)
    assert csmar_import.main(["--source", str(source), "--yes"]) == 3
    assert _csmar_counts(duckdb_store) == before
    assert not any(e[0] in {"init_schema", "backup", "transaction_enter"} for e in events), events
    assert lock_file.exists(), "existing holder lock must not be removed"
    lock_file.unlink()

    def reject() -> DatabasePathSet:
        raise PathIsolationError("invalid csmar path")

    monkeypatch.setattr(csmar_import, "require_formal_maintenance_paths", reject)
    with pytest.raises(SystemExit) as excinfo:
        csmar_import.main(["--source", str(source), "--yes"])
    assert excinfo.value.code == 2
    assert "invalid csmar path" in capsys.readouterr().err
    assert _csmar_counts(duckdb_store) == before


# --------------------------------------------------------------------------- #
# mutation catalog: each single deletion/weakening must be rejected
# --------------------------------------------------------------------------- #
def _replace_once(source: str, old: str, new: str, prefix: tuple[str, str] | None = None) -> str:
    assert old in source, f"mutation anchor missing: {old[:60]!r}"
    mutated = source.replace(old, new, 1)
    assert mutated != source
    if prefix is not None:
        assert prefix[0] in mutated
        mutated = mutated.replace(prefix[0], prefix[1], 1)
    return mutated


def _mutations() -> list[tuple[str, str, str]]:
    """(name, script filename, mutated source) for single-guard deletions."""
    fix_src = (SCRIPTS_DIR / "fix_core_tier1_misfill.py").read_text(encoding="utf-8")
    repair_src = (SCRIPTS_DIR / "repair_share_capital.py").read_text(encoding="utf-8")
    deducted_src = (SCRIPTS_DIR / "import_csmar_deducted_profit.py").read_text(encoding="utf-8")
    csmar_src = (SCRIPTS_DIR / "import_csmar.py").read_text(encoding="utf-8")
    out: list[tuple[str, str, str]] = []

    def add(name: str, filename: str, source: str, old: str, new: str,
            prefix: tuple[str, str] | None = None) -> None:
        out.append((name, filename, _replace_once(source, old, new, prefix)))

    # ---- fix_core_tier1_misfill.py
    add("fix_no_lock", "fix_core_tier1_misfill.py", fix_src,
        "with exclusive_update(paths.duckdb_path):", "with contextlib.nullcontext():",
        prefix=("import argparse\n", "import argparse\nimport contextlib\n"))
    add("fix_wrong_lock_path", "fix_core_tier1_misfill.py", fix_src,
        "with exclusive_update(paths.duckdb_path):", "with exclusive_update(Path('other.duckdb')):")
    add("fix_dead_yes_guard", "fix_core_tier1_misfill.py", fix_src,
        '    if not args.yes:\n        print(f"\\n[DRY RUN]',
        '    if False:\n        print(f"\\n[DRY RUN]')
    add("fix_yes_default_true", "fix_core_tier1_misfill.py", fix_src,
        'action="store_true", default=False', 'action="store_true", default=True')
    add("fix_remove_yes_flag", "fix_core_tier1_misfill.py", fix_src,
        '    ap.add_argument("--yes", action="store_true", default=False, help="确认写库（默认 dry-run）")\n',
        "")

    # ---- repair_share_capital.py
    add("repair_no_lock", "repair_share_capital.py", repair_src,
        "with exclusive_update(paths.duckdb_path):", "with contextlib.nullcontext():",
        prefix=("import argparse\n", "import argparse\nimport contextlib\n"))
    add("repair_move_init_out", "repair_share_capital.py", repair_src,
        "        with exclusive_update(paths.duckdb_path):\n"
        "            progress[\"schema_init_started\"] = True\n"
        "            init_duckdb_schema(store)\n"
        "            progress[\"schema_init_ran\"] = True\n",
        "        progress[\"schema_init_started\"] = True\n"
        "        init_duckdb_schema(store)\n"
        "        progress[\"schema_init_ran\"] = True\n"
        "        with exclusive_update(paths.duckdb_path):\n")
    add("repair_move_backup_out", "repair_share_capital.py", repair_src,
        "        with exclusive_update(paths.duckdb_path):\n"
        "            progress[\"schema_init_started\"] = True\n"
        "            init_duckdb_schema(store)\n"
        "            progress[\"schema_init_ran\"] = True\n"
        "            progress[\"backup_started\"] = True\n"
        '            backup_tables(store, ["stock_meta"], tag="repair-share-capital")\n'
        "            progress[\"backup_completed\"] = True\n"
        "            apply_counts = _apply_repairs(store, patches)\n"
        "            progress[\"target_update_committed\"] = True\n"
        "            remaining = store.read_query(REMAINING_SQL)[0][\"count\"]\n",
        "        progress[\"backup_started\"] = True\n"
        '        backup_tables(store, ["stock_meta"], tag="repair-share-capital")\n'
        "        progress[\"backup_completed\"] = True\n"
        "        with exclusive_update(paths.duckdb_path):\n"
        "            progress[\"schema_init_started\"] = True\n"
        "            init_duckdb_schema(store)\n"
        "            progress[\"schema_init_ran\"] = True\n"
        "            apply_counts = _apply_repairs(store, patches)\n"
        "            progress[\"target_update_committed\"] = True\n"
        "            remaining = store.read_query(REMAINING_SQL)[0][\"count\"]\n")
    add("repair_dead_yes_guard", "repair_share_capital.py", repair_src,
        '    if not args.yes:\n        result = {', '    if False:\n        result = {')
    add("repair_dead_confirm", "repair_share_capital.py", repair_src,
        "    if not confirm_destructive(args.yes):", "    if False:")
    add("repair_yes_default_true", "repair_share_capital.py", repair_src,
        'parser.add_argument("--yes", action="store_true", default=False,',
        'parser.add_argument("--yes", action="store_true", default=True,')
    add("repair_remove_yes_flag", "repair_share_capital.py", repair_src,
        '    parser.add_argument("--yes", action="store_true", default=False, help="确认写库（缺省 = dry-run）")\n',
        "")

    # ---- import_csmar_deducted_profit.py
    add("deducted_move_backup_out", "import_csmar_deducted_profit.py", deducted_src,
        "    try:\n        with exclusive_update(paths.duckdb_path):\n            "
        'backup_dir = _backup(duck, "csmar-deducted-profit")\n            '
        "result = _apply(duck, plan, backup_dir)\n",
        '    backup_dir = _backup(duck, "csmar-deducted-profit")\n    try:\n        '
        "with exclusive_update(paths.duckdb_path):\n            "
        "result = _apply(duck, plan, backup_dir)\n")
    add("deducted_no_lock", "import_csmar_deducted_profit.py", deducted_src,
        "        with exclusive_update(paths.duckdb_path):", "        with contextlib.nullcontext():",
        prefix=("import argparse\n", "import argparse\nimport contextlib\n"))
    add("deducted_wrong_lock_path", "import_csmar_deducted_profit.py", deducted_src,
        "with exclusive_update(paths.duckdb_path):", "with exclusive_update(Path('other.duckdb')):")
    add("deducted_dead_yes_guard", "import_csmar_deducted_profit.py", deducted_src,
        '    if not args.yes:\n        logger.info("[DRY RUN]',
        '    if False:\n        logger.info("[DRY RUN]')
    add("deducted_yes_default_true", "import_csmar_deducted_profit.py", deducted_src,
        'ap.add_argument("--yes", action="store_true", default=False, help="确认写库（默认 dry-run）")',
        'ap.add_argument("--yes", action="store_true", default=True, help="确认写库（默认 dry-run）")')

    # ---- import_csmar.py
    add("csmar_no_lock", "import_csmar.py", csmar_src,
        "with exclusive_update(paths.duckdb_path):", "with contextlib.nullcontext():",
        prefix=("import argparse\n", "import argparse\nimport contextlib\n"))
    add("csmar_wrong_lock_path", "import_csmar.py", csmar_src,
        "with exclusive_update(paths.duckdb_path):", "with exclusive_update(Path('other.duckdb')):")
    add("csmar_move_init_out", "import_csmar.py", csmar_src,
        '        with exclusive_update(paths.duckdb_path):\n            logger.info("初始化 schema...")\n'
        "            init_duckdb_schema(store)\n"
        "            guard_writable_or_exit(store, tables, logger=logger)\n",
        '        logger.info("初始化 schema...")\n        init_duckdb_schema(store)\n'
        "        with exclusive_update(paths.duckdb_path):\n"
        "            guard_writable_or_exit(store, tables, logger=logger)\n")
    add("csmar_move_backup_out", "import_csmar.py", csmar_src,
        '        with exclusive_update(paths.duckdb_path):\n            logger.info("初始化 schema...")\n'
        "            init_duckdb_schema(store)\n"
        "            guard_writable_or_exit(store, tables, logger=logger)\n"
        '            backup_tables(store, tables, tag="import-csmar")\n',
        '        backup_tables(store, tables, tag="import-csmar")\n'
        "        with exclusive_update(paths.duckdb_path):\n"
        '            logger.info("初始化 schema...")\n'
        "            init_duckdb_schema(store)\n"
        "            guard_writable_or_exit(store, tables, logger=logger)\n")
    add("csmar_dead_yes_guard", "import_csmar.py", csmar_src,
        '    if not args.yes:\n        logger.info("模式: DRY RUN")',
        '    if False:\n        logger.info("模式: DRY RUN")')
    add("csmar_remove_confirm", "import_csmar.py", csmar_src,
        '    if not confirm_destructive(args.yes):\n        logger.error("[ABORT] 未获得确认，已终止。")\n'
        "        return 2\n",
        "")
    add("csmar_yes_default_true", "import_csmar.py", csmar_src,
        'parser.add_argument("--yes", action="store_true", default=False, help="确认写入正式数据库（默认 dry-run）")',
        'parser.add_argument("--yes", action="store_true", default=True, help="确认写入正式数据库（默认 dry-run）")')
    add("csmar_remove_yes_flag", "import_csmar.py", csmar_src,
        '    parser.add_argument("--yes", action="store_true", default=False, help="确认写入正式数据库（默认 dry-run）")\n',
        "")
    return out


MUTATIONS = _mutations()
# The scanner proves live confirm/lock gates; these two dead default-dry guards
# are semantically caught by the runtime default-plan test below instead (the
# confirm gate still fails closed for unknown operators, so the scanner cannot
# distinguish them).
SCANNER_ONLY_MUTATION_NAMES = frozenset({
    "fix_no_lock", "fix_wrong_lock_path", "fix_dead_yes_guard",
    "fix_yes_default_true", "fix_remove_yes_flag",
    "repair_no_lock", "repair_move_init_out", "repair_move_backup_out",
    "repair_dead_confirm", "repair_yes_default_true", "repair_remove_yes_flag",
    "deducted_move_backup_out", "deducted_no_lock", "deducted_wrong_lock_path",
    "deducted_dead_yes_guard", "deducted_yes_default_true",
    "csmar_no_lock", "csmar_wrong_lock_path", "csmar_move_init_out",
    "csmar_move_backup_out", "csmar_remove_confirm", "csmar_yes_default_true",
    "csmar_remove_yes_flag",
})
RUNTIME_ONLY_MUTATION_NAMES = frozenset({"repair_dead_yes_guard", "csmar_dead_yes_guard"})
RUNTIME_ONLY_MUTATIONS = RUNTIME_ONLY_MUTATION_NAMES
SCANNER_MUTATIONS = tuple(m for m in MUTATIONS if m[0] not in RUNTIME_ONLY_MUTATIONS)


@pytest.mark.parametrize("name,filename,source", SCANNER_MUTATIONS, ids=[m[0] for m in SCANNER_MUTATIONS])
def test_each_single_guard_deletion_is_rejected_by_scanner(
    name: str, filename: str, source: str, tmp_path: Path,
) -> None:
    target = tmp_path / filename
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=tmp_path)
    violations = [f for f in findings if f.violation]
    assert violations, f"scanner must reject mutation {name}: {[f.describe() for f in findings]}"


def test_mutation_catalog_is_non_trivial() -> None:
    names = [name for name, _f, _s in MUTATIONS]
    # Exact catalog, not a lower bound: deleting any semantic fixture or
    # shrinking/skipping the parametrized run must not turn this green.
    assert len(names) == len(set(names)) == 25
    assert frozenset(names) == SCANNER_ONLY_MUTATION_NAMES | RUNTIME_ONLY_MUTATION_NAMES
    assert len(SCANNER_ONLY_MUTATION_NAMES) == 23
    assert len(RUNTIME_ONLY_MUTATION_NAMES) == 2
    assert frozenset(m[0] for m in SCANNER_MUTATIONS) == SCANNER_ONLY_MUTATION_NAMES
    assert SCANNER_ONLY_MUTATION_NAMES.isdisjoint(RUNTIME_ONLY_MUTATION_NAMES)



def _load_mutant(source: str, tmp_path: Path, name: str) -> Any:
    path = tmp_path / "scripts" / f"{name}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    module = types.ModuleType(f"_maintenance_cli_mutant_{name}")
    module.__file__ = str(path)
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


def test_dead_default_dry_guard_mutations_write_under_default_plan_at_runtime(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path,
) -> None:
    """Deleting the default dry-run guard makes default main() perform a write."""
    sources = {name: src for name, _file, src in MUTATIONS}
    _assert_isolated_temp(database_paths)
    # repair: dead "if not args.yes" -> default call reaches write path and writes
    _seed_share_meta(duckdb_store)
    mutant = _load_mutant(sources["repair_dead_yes_guard"], tmp_path / "repair", "repair_dead")
    _mock_share_fetch(monkeypatch, module=mutant)
    ctx: list[tuple[Any, ...]] = []
    monkeypatch.setattr(mutant, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(
        mutant, "confirm_destructive",
        lambda yes: ctx.append(("confirm", yes)) or True)
    monkeypatch.setattr(mutant, "init_duckdb_schema", lambda store: ctx.append(("init",)))
    monkeypatch.setattr(
        mutant, "backup_tables", lambda store, tables, *, tag: ctx.append(("backup", list(tables))))
    assert mutant.main([]) == 0
    assert ctx == [("confirm", False), ("init",), ("backup", ["stock_meta"])], ctx
    assert _share_rows(duckdb_store)[-1] == ("600001", 1_000_000_000, 800_000_000), (
        "dead dry-run guard must be caught: default call actually wrote rows")
    assert not _update_lock(database_paths).exists()
    assert not _duck_write_lock(database_paths).exists()
    # csmar: dead "if not args.yes" -> default call reaches write path and writes
    _seed_csmar(duckdb_store)
    source = _make_csmar_source(tmp_path)
    mutant = _load_mutant(sources["csmar_dead_yes_guard"], tmp_path / "csmar", "csmar_dead")
    _mock_csmar_read_dta(monkeypatch, module=mutant)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(mutant, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(
        mutant, "confirm_destructive",
        lambda yes: events.append(("confirm", lock_file.exists(), yes)) or True)
    monkeypatch.setattr(
        mutant, "init_duckdb_schema",
        lambda store: events.append(("init_schema", lock_file.exists())))
    monkeypatch.setattr(
        mutant, "backup_tables",
        lambda store, tables, *, tag: events.append(
            ("backup", lock_file.exists(), list(tables), tag)) or database_paths.run_root)
    monkeypatch.setattr(
        mutant, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    before_rows = _dividends_rows(duckdb_store)
    assert before_rows == [("600009", 0.5)]
    # dividends matches the current schema, so the default call must *really*
    # write rows (not merely abort on the legacy Binder error) if the guard is gone.
    assert mutant.main(["--source", str(source), "--tables", "dividends"]) == 0
    assert [e for e in events if e[0] == "confirm"] == [("confirm", False, False)], events
    assert _dividends_rows(duckdb_store) == [("600001", 0.5)], (
        "dead dry-run guard must be caught: default call actually wrote rows", events)
    write_sqls = [e[2] for e in events if e[0] == "execute" and isinstance(e[2], str)]
    assert any(_norm_sql(sql) == "DELETE FROM DIVIDENDS" for sql in write_sqls), events
    assert any(_norm_sql(sql) == "INSERT INTO DIVIDENDS SELECT * FROM INSERT_DF"
               for sql in write_sqls), events
    assert all(e[1] is True for e in events if e[0] in LOCKED_KINDS), events
    assert not _update_lock(database_paths).exists()
    assert not _duck_write_lock(database_paths).exists()
