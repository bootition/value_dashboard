"""Task-188 regression: dividend script guards, writer-lock boundary and source semantics.

Only isolated pytest temp DuckDB roots are used. Formal database paths are
monkeypatched to the fixture-validated temp DatabasePathSet; backups write to a
temp project_root (never the repository .planning); real helper functions
(exclusive_update, backup_tables, init_duckdb_schema, duck.transaction) are
wrapped by recording spies, never replaced with bare lock=True assertions.

Task-195: the single-line old-default repair mutant is never executed in this
pytest process; it runs only in a private scratch-project copy under tmp_path
via a bounded system-python child (real PathPolicy, temp DuckDB/SQLite, lock,
backup and transaction), while the parent asserts process/path separation.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    DatabasePathSet,
    PathIsolationError,
    VdEnv,
    canonicalize_path,
    shared_data_roots,
)
from scripts import _maintenance_safety  # noqa: E402
from scripts import apply_dividend_history as apply_mod  # noqa: E402
from scripts import repair_dividend_announcement_dates as repair_mod  # noqa: E402
from scripts.verify_no_dangerous_maintenance import scan_script  # noqa: E402

MISSING = object()

UPDATE_ANNOUNCEMENT_SQL = (
    "UPDATE dividends SET announcement_date = ? "
    "WHERE stock_code = ? AND ex_date = ? AND announcement_date IS NULL"
)
APPLY_UPDATE_SQL = (
    "UPDATE dividends SET dividend_per_share = COALESCE(?, dividend_per_share), "
    "announcement_date = COALESCE(announcement_date, ?), "
    "stock_dividend = COALESCE(stock_dividend, ?), transfer_share = COALESCE(transfer_share, ?) "
    "WHERE stock_code = ? AND ex_date = ?"
)


def _norm_sql(sql: str) -> str:
    return " ".join(sql.split()).upper()


def _assert_isolated_temp(paths: DatabasePathSet) -> Path:
    root = canonicalize_path(paths.duckdb_path.parent)
    assert paths.env is VdEnv.TEST
    assert root == canonicalize_path(paths.run_root) and root.is_dir()
    project = canonicalize_path(PROJECT_ROOT)
    assert root != project and project not in root.parents, f"refusing non-temp root: {root}"
    return root


def _is_within(path: str | Path, root: str | Path) -> bool:
    """True when ``path`` equals ``root`` or lives below it (canonicalized)."""
    resolved = canonicalize_path(path)
    resolved_root = canonicalize_path(root)
    return resolved == resolved_root or resolved_root in resolved.parents


def _update_lock(paths: DatabasePathSet) -> Path:
    return paths.duckdb_path.parent / ".value-dashboard.update.lock"


def _hold_update_lock(paths: DatabasePathSet) -> Path:
    lock = _update_lock(paths)
    lock.write_text(f"pid={os.getpid()}\ntime={time.time()}\n", encoding="ascii")
    return lock


def _forbidden(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("write-capable helper must not run in default/read-only plan")


def _last_json(text: str) -> dict[str, Any]:
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.lstrip().startswith("{")]
    assert starts, f"no JSON report in stdout: {text!r}"
    for start in reversed(starts):
        try:
            return json.loads("\n".join(lines[start:]))
        except ValueError:
            continue
    raise AssertionError(f"cannot parse JSON report from stdout: {text!r}")


class _ReadOnlyStore:
    """Read-only facade: any write/lock/init path raises in default preview mode."""

    def __init__(self, inner: DuckDBStore) -> None:
        self._inner = inner

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        return self._inner.read_query(sql, params)

    def read_connection(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.read_connection(*args, **kwargs)

    def transaction(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("transaction() must not run in read-only preview")

    def write_connection(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("write_connection() must not run in read-only preview")

    def write_query(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("write_query() must not run in read-only preview")

    def execute_script(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("execute_script() must not run in read-only preview")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _read_only_factory(paths: DatabasePathSet, real_store: type[DuckDBStore]):
    def factory(*, paths: DatabasePathSet) -> _ReadOnlyStore:
        assert paths.duckdb_path == paths.duckdb_path
        return _ReadOnlyStore(real_store(paths=paths))

    return factory


class _EventConn:
    def __init__(self, raw: Any, events: list[tuple[Any, ...]], lock_file: Path, execute_hook: Any = None) -> None:
        self._raw = raw
        self._events = events
        self._lock_file = lock_file
        self._execute_hook = execute_hook

    def execute(self, sql: str, params: Any = MISSING) -> Any:
        lock = self._lock_file.exists()
        self._events.append(("execute", lock, sql, None if params is MISSING else params))
        result = self._raw.execute(sql) if params is MISSING else self._raw.execute(sql, params)
        if self._execute_hook is not None:
            self._execute_hook(sql, params, lock)
        return result

    def executemany(self, sql: str, params: Any = MISSING) -> Any:
        lock = self._lock_file.exists()
        self._events.append(("executemany", lock, sql, None if params is MISSING else params))
        return self._raw.executemany(sql) if params is MISSING else self._raw.executemany(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _EventStore:
    """Wrap a real temp DuckDBStore and record every SQL/transaction plus live lock state."""

    def __init__(self, inner: DuckDBStore, events: list[tuple[Any, ...]], lock_file: Path, execute_hook: Any = None) -> None:
        self._inner = inner
        self._events = events
        self._lock_file = lock_file
        self._execute_hook = execute_hook

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        self._events.append(("read_query", self._lock_file.exists(), sql))
        return self._inner.read_query(sql, params)

    def execute_script(self, script: str) -> None:
        self._events.append(("execute_script", self._lock_file.exists(), script))
        return self._inner.execute_script(script)

    def write_query(self, sql: str, params: list[Any] | None = None) -> None:
        self._events.append(("write_query", self._lock_file.exists(), sql, params))
        return self._inner.write_query(sql, params)

    @contextlib.contextmanager
    def write_connection(self, *args: Any, **kwargs: Any):
        self._events.append(("write_enter", self._lock_file.exists()))
        try:
            with self._inner.write_connection(*args, **kwargs) as conn:
                yield _EventConn(conn, self._events, self._lock_file, self._execute_hook)
        finally:
            self._events.append(("write_exit", self._lock_file.exists()))

    @contextlib.contextmanager
    def transaction(self, *args: Any, **kwargs: Any):
        self._events.append(("transaction_enter", self._lock_file.exists()))
        try:
            with self._inner.transaction(*args, **kwargs) as conn:
                yield _EventConn(conn, self._events, self._lock_file, self._execute_hook)
        finally:
            self._events.append(("transaction_exit", self._lock_file.exists()))


def _event_store_factory(expected: DatabasePathSet, events: list[tuple[Any, ...]], lock_file: Path, execute_hook: Any = None):
    def factory(*, paths: DatabasePathSet) -> _EventStore:
        assert paths.duckdb_path == expected.duckdb_path
        return _EventStore(DuckDBStore(paths=paths), events, lock_file, execute_hook)

    return factory


def _install_lock_spy(monkeypatch: pytest.MonkeyPatch, module: Any, expected: DatabasePathSet, events: list[tuple[Any, ...]], lock_file: Path) -> None:
    real_lock = module.exclusive_update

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


def _lock_events_problems(events: list[tuple[Any, ...]], lock_file: Path) -> list[str]:
    problems: list[str] = []
    kinds = [event[0] for event in events]
    for kind in ("lock_enter", "lock_held", "lock_exit"):
        if kinds.count(kind) != 1:
            problems.append(f"expected one {kind}, got {kinds.count(kind)}")
    lock_events = [event for event in events if event[0].startswith("lock_")]
    if [event[1] for event in lock_events] != [False, True, False]:
        problems.append(f"lock sequence flags wrong: {lock_events}")
    locked_kinds = {
        "execute", "executemany", "transaction_enter", "transaction_exit",
        "write_enter", "write_exit", "execute_script", "init_schema", "backup",
    }
    for event in events:
        if event[0] in locked_kinds and event[1] is not True:
            problems.append(f"{event[0]} ran without writer lock: {event!r}")
    if lock_file.exists():
        problems.append("writer lock must be released")
    return problems


def _assert_locked(events: list[tuple[Any, ...]], lock_file: Path) -> None:
    problems = _lock_events_problems(events, lock_file)
    assert not problems, problems


def _events(events: list[tuple[Any, ...]], kind: str, *, sql_part: str | None = None) -> list[tuple[Any, ...]]:
    rows = [event for event in events if event[0] == kind]
    if sql_part is not None:
        rows = [event for event in rows if isinstance(event[2], str) and sql_part.upper() in _norm_sql(event[2])]
    return rows


def _seed_dividends(duck: DuckDBStore, rows: list[tuple[str, str, str | None, float | None]]) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO dividends (stock_code, ex_date, announcement_date, dividend_per_share) "
            "VALUES (?, CAST(? AS DATE), CAST(? AS DATE), ?)",
            rows,
        )


def _seed_quarantine(duck: DuckDBStore, rows: list[tuple[str, str, float | None]]) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO dividends_quarantine (stock_code, ex_date, dividend_per_share, quarantine_reason, quarantined_at) "
            "VALUES (?, CAST(? AS DATE), ?, 'unverified_period_end_placeholder', CURRENT_TIMESTAMP)",
            rows,
        )


def _dividend_rows(duck: DuckDBStore) -> list[tuple[Any, ...]]:
    rows = duck.read_query(
        "SELECT stock_code, CAST(ex_date AS VARCHAR) ex, CAST(announcement_date AS VARCHAR) ann, dividend_per_share "
        "FROM dividends ORDER BY stock_code, ex_date"
    )
    return [(r["stock_code"], r["ex"], r["ann"], r["dividend_per_share"]) for r in rows]


def _count(duck: DuckDBStore, table: str) -> int:
    return int(duck.read_query(f"SELECT COUNT(*) AS count FROM {table}")[0]["count"])


def _write_events(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1) scanner + original SQL contract
# --------------------------------------------------------------------------- #
def test_scoped_scanner_finds_no_violations_for_both_scripts() -> None:
    for name, table in (
        ("apply_dividend_history.py", "dividends"),
        ("repair_dividend_announcement_dates.py", "dividends"),
    ):
        findings = scan_script(SCRIPTS_DIR / name, root=SCRIPTS_DIR)
        assert findings, name
        assert all(f.table == table for f in findings), [f.describe() for f in findings]
        assert all(not f.violation for f in findings), [f.describe() for f in findings]
        assert all(f.has_lock and f.has_guard and f.has_where for f in findings), [f.describe() for f in findings]
        assert all("lock:" in f.evidence for f in findings), [f.describe() for f in findings]
    apply_findings = scan_script(SCRIPTS_DIR / "apply_dividend_history.py", root=SCRIPTS_DIR)
    assert all("confirm=yes" in f.evidence for f in apply_findings)
    repair_findings = scan_script(SCRIPTS_DIR / "repair_dividend_announcement_dates.py", root=SCRIPTS_DIR)
    assert all("confirm=confirm_destructive,yes" in f.evidence for f in repair_findings)
    assert _norm_sql(repair_mod.UPDATE_ANNOUNCEMENT_SQL) == _norm_sql(UPDATE_ANNOUNCEMENT_SQL)
    assert _norm_sql(APPLY_UPDATE_SQL) in _norm_sql(apply_mod._UPDATE_DIVIDEND)
    assert repair_mod.BACKUP_TABLES == (
        "dividends", "raw_response_archive", "raw_response_archive_valid_hash",
        "raw_response_archive_partitions", "fetch_batch", "source_audit",
    )


# --------------------------------------------------------------------------- #
# 2) apply_dividend_history: default plan, locked backup + single transaction
# --------------------------------------------------------------------------- #
def _apply_events_path(tmp_path: Path, *, with_update: bool = True) -> Path:
    events = [
        {"stock_code": "600713", "ex_date": "2025-06-30", "cash_per_10": 1.7},
        {"stock_code": "600519", "ex_date": "2024-06-19", "cash_per_10": 238.82},
    ]
    path = tmp_path / "apply-events.jsonl"
    _write_events(path, events)
    _write_events(apply_mod.coverage_path_for(path), [
        {"stock_code": "600713", "status": "ok"},
        {"stock_code": "600519", "status": "ok"},
    ])
    if not with_update:
        _write_events(path, [events[0]])
    return path


def test_apply_default_is_read_only_plan_without_lock_backup_or_write(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_quarantine(duckdb_store, [("600713", "2025-06-30", 0.17)])
    _seed_dividends(duckdb_store, [("600519", "2024-06-19", None, 23.0)])
    before_d = _dividend_rows(duckdb_store)
    before_q = _count(duckdb_store, "dividends_quarantine")
    events_path = _apply_events_path(tmp_path)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(apply_mod, "resolve_and_validate_paths", lambda: database_paths)
    monkeypatch.setattr(apply_mod, "DuckDBStore", _read_only_factory(database_paths, DuckDBStore))
    monkeypatch.setattr(apply_mod, "exclusive_update", _forbidden)
    monkeypatch.setattr(_maintenance_safety, "backup_tables", _forbidden)
    assert apply_mod.main(["--in", str(events_path)]) == 0
    out = capsys.readouterr().out
    assert "只读 dry-run" in out and "未写库" in out
    assert _dividend_rows(duckdb_store) == before_d
    assert _count(duckdb_store, "dividends_quarantine") == before_q
    assert not lock_file.exists()
    assert events == []


def test_apply_yes_backup_copy_and_transaction_inside_one_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_quarantine(duckdb_store, [("600713", "2025-06-30", 0.17)])
    _seed_dividends(duckdb_store, [("600519", "2024-06-19", None, 23.0)])
    events_path = _apply_events_path(tmp_path)
    evidence_path = tmp_path / "apply-evidence.json"
    temp_project = database_paths.run_root / "project-root"
    temp_project.mkdir()
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", temp_project)
    real_backup = _maintenance_safety.backup_tables
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)

    def backup_spy(duck: Any, tables: list[str], tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        return real_backup(duck, tables, tag)

    monkeypatch.setattr(_maintenance_safety, "backup_tables", backup_spy)
    monkeypatch.setattr(apply_mod, "resolve_and_validate_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, apply_mod, database_paths, events, lock_file)
    monkeypatch.setattr(apply_mod, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    assert apply_mod.main(["--in", str(events_path), "--yes", "--evidence-out", str(evidence_path)]) == 0
    capsys.readouterr()
    _assert_locked(events, lock_file)
    backup = _events(events, "backup")
    assert len(backup) == 1 and backup[0][2] == ["dividends", "dividends_quarantine"] and backup[0][3] == "dividend"
    copies = _events(events, "execute", sql_part="COPY dividends")
    assert {_norm_sql(e[2]).split()[1] for e in copies} == {"DIVIDENDS", "DIVIDENDS_QUARANTINE"}, copies
    target_writes = [e for e in events if e[0] in {"execute", "executemany"} and isinstance(e[2], str)
                     and _norm_sql(e[2]).startswith(("INSERT INTO DIVIDENDS", "UPDATE DIVIDENDS", "DELETE FROM DIVIDENDS"))]
    assert target_writes, events
    first_copy = events.index(copies[0])
    first_target = min(events.index(e) for e in target_writes)
    assert first_copy < first_target, "real COPY backup must precede target writes"
    assert any(e[0] == "transaction_enter" for e in events)
    updates = _events(events, "execute", sql_part="UPDATE DIVIDENDS SET")
    assert updates and all(e[1] is True for e in updates)
    assert any(e[0] == "execute" and _norm_sql(e[2]) == _norm_sql(apply_mod._UPDATE_DIVIDEND) for e in events)
    # real parquet backups exist under the temp project root
    parquet = sorted(temp_project.glob(".planning/maintenance-backup-dividend-*/"))
    assert parquet and (parquet[0] / "dividends.parquet").exists() and (parquet[0] / "dividends_quarantine.parquet").exists()
    rows = dict(((r[0], r[1]), r) for r in _dividend_rows(duckdb_store))
    assert rows[("600713", "2025-06-30")][2] is None and rows[("600713", "2025-06-30")][3] == pytest.approx(0.17)
    assert rows[("600519", "2024-06-19")][3] == pytest.approx(23.882)
    assert _count(duckdb_store, "dividends_quarantine") == 0
    payload = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "write" and Path(payload["backup_dir"]).name == parquet[0].name
    assert payload["written"]["dividend_inserted"] == 1 and payload["written"]["dividend_updated"] == 1
    assert payload["counts"]["quarantine_reconciles"] is True


def test_apply_midwrite_failure_rolls_back_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_quarantine(duckdb_store, [("600713", "2025-06-30", 0.17)])
    events_path = _apply_events_path(tmp_path, with_update=False)
    temp_project = database_paths.run_root / "project-root"
    temp_project.mkdir()
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", temp_project)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    seen = {"inserts": 0}

    def hook(sql: str, params: Any, lock: bool) -> None:
        if _norm_sql(sql).startswith("INSERT INTO DIVIDENDS"):
            seen["inserts"] += 1
            if seen["inserts"] == 1:
                raise RuntimeError("injected insert failure")

    monkeypatch.setattr(apply_mod, "resolve_and_validate_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, apply_mod, database_paths, events, lock_file)
    monkeypatch.setattr(apply_mod, "DuckDBStore", _event_store_factory(database_paths, events, lock_file, hook))
    with pytest.raises(RuntimeError, match="injected insert failure"):
        apply_mod.main(["--in", str(events_path), "--yes"])
    assert "写库失败" in capsys.readouterr().out
    assert _count(duckdb_store, "dividends") == 0 and _count(duckdb_store, "dividends_quarantine") == 1
    _assert_locked(events, lock_file)
    assert any(e[0] == "execute" and e[1] is True for e in events)


def test_apply_lock_conflict_aborts_without_write_or_backup(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_quarantine(duckdb_store, [("600713", "2025-06-30", 0.17)])
    events_path = _apply_events_path(tmp_path, with_update=False)
    before_d = _dividend_rows(duckdb_store)
    lock_file = _hold_update_lock(database_paths)
    events: list[tuple[Any, ...]] = []
    monkeypatch.setattr(apply_mod, "resolve_and_validate_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, apply_mod, database_paths, events, lock_file)
    monkeypatch.setattr(apply_mod, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    monkeypatch.setattr(_maintenance_safety, "backup_tables", _forbidden)
    try:
        assert apply_mod.main(["--in", str(events_path), "--yes"]) == 3
    finally:
        assert lock_file.exists()
        lock_file.unlink()
    assert _dividend_rows(duckdb_store) == before_d and _count(duckdb_store, "dividends_quarantine") == 1
    assert not any(e[0] == "execute" and e[1] is True for e in events), events
    assert "ABORT" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# 3) repair_dividend_announcement_dates: plan, lock, source priority, lineage
# --------------------------------------------------------------------------- #
def _cninfo_frame(*pairs: tuple[str, str]) -> pd.DataFrame:
    return pd.DataFrame([{"除权日": ex, "实施方案公告日期": ann} for ex, ann in pairs])


def _eastmoney_frame(*pairs: tuple[str, str]) -> pd.DataFrame:
    rows = []
    for ex, ann in pairs:
        row: list[Any] = [None] * 19
        row[16] = ex
        row[18] = ann
        rows.append(row)
    return pd.DataFrame(rows)


def _ths_frame(*pairs: tuple[str, str]) -> pd.DataFrame:
    rows = []
    for ex, ann in pairs:
        row: list[Any] = [None] * 7
        row[3] = ann
        row[6] = ex
        rows.append(row)
    return pd.DataFrame(rows)


def _mock_sources(monkeypatch: pytest.MonkeyPatch, calls: dict[str, list[str]]) -> None:
    def fake_cninfo(symbol: str) -> pd.DataFrame:
        calls["cninfo"].append(symbol)
        if symbol in {"600001", "600002", "600003", "600004", "600008"}:
            return _cninfo_frame(("2024-06-30", "2024-05-01" if symbol != "600002" else "2024-04-20"))
        return _cninfo_frame()

    def fake_eastmoney(symbol: str) -> pd.DataFrame:
        calls["eastmoney"].append(symbol)
        return _eastmoney_frame(("2024-12-31", "2024-11-01")) if symbol == "600001" else pd.DataFrame()

    def fake_ths(symbol: str) -> pd.DataFrame:
        calls["ths"].append(symbol)
        return _ths_frame(("2025-07-01", "2025-06-01")) if symbol == "600001" else pd.DataFrame()

    monkeypatch.setattr(repair_mod.ak, "stock_dividend_cninfo", fake_cninfo)
    monkeypatch.setattr(repair_mod.ak, "stock_fhps_detail_em", fake_eastmoney)
    monkeypatch.setattr(repair_mod.ak, "stock_fhps_detail_ths", fake_ths)


def _seed_repair_targets(duck: DuckDBStore) -> None:
    _seed_dividends(duck, [
        ("600001", "2024-06-30", None, 0.5),
        ("600001", "2024-12-31", None, 0.4),
        ("600001", "2025-06-30", None, 0.3),
        ("600001", "2025-12-31", None, 0.2),
        ("600001", "2023-06-30", "2023-05-01", 0.1),
        ("600002", "2024-06-30", None, 0.6),
    ])


def test_repair_default_and_dry_run_are_read_only_plans(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_repair_targets(duckdb_store)
    before = _dividend_rows(duckdb_store)
    calls: dict[str, list[str]] = {"cninfo": [], "eastmoney": [], "ths": []}
    _mock_sources(monkeypatch, calls)
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(repair_mod, "DuckDBStore", _read_only_factory(database_paths, DuckDBStore))
    for name in ("init_duckdb_schema", "backup_tables", "confirm_destructive", "exclusive_update"):
        monkeypatch.setattr(repair_mod, name, _forbidden)
    monkeypatch.setattr(repair_mod, "DataInitializer", _forbidden)
    monkeypatch.setattr(repair_mod, "SQLiteStore", _forbidden)
    assert repair_mod.main([]) == 0
    report = _last_json(capsys.readouterr().out)
    assert report["mode"] == "dry-run" and report["yes"] is False and report["updated"] == 0
    assert report["status"] == "dry_run_ready" and report["planned_updates"] == 4
    assert report["fetched_by_source"] == {"cninfo": 2, "eastmoney_f10": 1, "ths": 1}
    assert report["applied_rows"] == 0 and report["attempted_rows"] == 0
    assert report["schema_init_ran"] is False and report["backup_completed"] is False
    assert _dividend_rows(duckdb_store) == before and not lock_file.exists()
    assert calls["eastmoney"] == ["600001"]
    assert calls["ths"] == ["600001"]
    # legacy --dry-run keeps read-only preview; error-isolated source errors do not write
    assert repair_mod.main(["--dry-run"]) == 0
    report = _last_json(capsys.readouterr().out)
    assert report["mode"] == "dry-run" and report["updated"] == 0
    assert _dividend_rows(duckdb_store) == before and not lock_file.exists()


def test_repair_conflict_invalid_path_and_unconfirmed_fail_closed(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_repair_targets(duckdb_store)
    before = _dividend_rows(duckdb_store)
    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", _forbidden)
    monkeypatch.setattr(repair_mod, "DuckDBStore", _forbidden)
    with pytest.raises(SystemExit) as excinfo:
        repair_mod.main(["--yes", "--dry-run"])
    assert excinfo.value.code == 2 and "互斥" in capsys.readouterr().err
    assert _dividend_rows(duckdb_store) == before

    def reject() -> DatabasePathSet:
        raise PathIsolationError("outside maintenance path")

    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", reject)
    with pytest.raises(SystemExit) as excinfo:
        repair_mod.main(["--yes"])
    assert excinfo.value.code == 2 and "outside maintenance path" in capsys.readouterr().err

    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(repair_mod, "DuckDBStore", lambda *, paths: _ReadOnlyStore(DuckDBStore(paths=paths)))
    for name in ("init_duckdb_schema", "backup_tables", "exclusive_update"):
        monkeypatch.setattr(repair_mod, name, _forbidden)
    monkeypatch.setattr(repair_mod, "confirm_destructive", lambda yes: False)
    assert repair_mod.main(["--yes"]) == 2
    report = _last_json(capsys.readouterr().out)
    assert report["status"] == "aborted_unconfirmed" and report["updated"] == 0
    assert _dividend_rows(duckdb_store) == before and not _update_lock(database_paths).exists()


def test_repair_yes_init_backup_source_priority_and_lineage_under_one_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    sqlite_store: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_repair_targets(duckdb_store)
    calls: dict[str, list[str]] = {"cninfo": [], "eastmoney": [], "ths": []}
    _mock_sources(monkeypatch, calls)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    temp_project = database_paths.run_root / "project-root"
    temp_project.mkdir()
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", temp_project)
    real_backup = _maintenance_safety.backup_tables
    real_init = repair_mod.init_duckdb_schema
    real_confirm = repair_mod.confirm_destructive

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm", lock_file.exists(), yes))
        return real_confirm(yes)

    def init_spy(store: Any) -> None:
        events.append(("init_schema", lock_file.exists()))
        real_init(store)

    def backup_spy(store: Any, tables: list[str], tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        return real_backup(store, tables, tag)

    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(repair_mod, "confirm_destructive", confirm_spy)
    monkeypatch.setattr(repair_mod, "init_duckdb_schema", init_spy)
    monkeypatch.setattr(repair_mod, "backup_tables", backup_spy)
    _install_lock_spy(monkeypatch, repair_mod, database_paths, events, lock_file)
    monkeypatch.setattr(repair_mod, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    assert repair_mod.main(["--yes"]) == 0
    report = _last_json(capsys.readouterr().out)
    _assert_locked(events, lock_file)
    kinds = [e[0] for e in events]
    assert kinds.count("confirm") == 1 and events[kinds.index("confirm")][1] is False
    assert kinds.index("confirm") < kinds.index("lock_enter") < kinds.index("init_schema") < kinds.index("backup")
    backup = _events(events, "backup")[0]
    assert backup[2] == list(repair_mod.BACKUP_TABLES) and backup[3] == "repair-dividend-announcement-dates"
    copies = _events(events, "execute", sql_part="COPY ")
    assert {_norm_sql(e[2]).split()[1] for e in copies} == {table.upper() for table in repair_mod.BACKUP_TABLES}
    target_updates = [e for e in events if e[0] == "execute" and _norm_sql(e[2]) == _norm_sql(UPDATE_ANNOUNCEMENT_SQL)]
    assert len(target_updates) == 4 and all(e[1] is True for e in target_updates), target_updates
    expected_params = [
        ["2024-05-01", "600001", "2024-06-30"],
        ["2024-11-01", "600001", "2024-12-31"],
        ["2025-06-01", "600001", "2025-06-30"],
        ["2024-04-20", "600002", "2024-06-30"],
    ]
    assert [e[3] for e in target_updates] == expected_params, target_updates
    first_target = min(events.index(e) for e in target_updates)
    assert max(events.index(e) for e in copies) < first_target, "backup must precede target UPDATEs"
    assert any(e[0] == "transaction_enter" and e[1] is True for e in events)
    assert any(e[0] == "transaction_exit" and e[1] is True for e in events)
    assert calls["eastmoney"] == ["600001"] and calls["ths"] == ["600001"]
    rows = {((r[0], r[1])): r for r in _dividend_rows(duckdb_store)}
    assert rows[("600001", "2024-06-30")][2] == "2024-05-01"
    assert rows[("600001", "2024-12-31")][2] == "2024-11-01"
    assert rows[("600001", "2025-06-30")][2] == "2025-06-01"
    assert rows[("600002", "2024-06-30")][2] == "2024-04-20"
    assert rows[("600001", "2025-12-31")][2] is None  # unmatched stays NULL
    assert rows[("600001", "2023-06-30")][2] == "2023-05-01"  # non-NULL never overwritten
    # lineage: one fetch_batch per committed source batch + matching raw/audit rows
    assert _count(duckdb_store, "fetch_batch") == 4
    audit_rows = duckdb_store.read_query(
        "SELECT stock_code, field_name, CAST(report_date AS VARCHAR) rd, source FROM source_audit ORDER BY stock_code, rd"
    )
    # THS rows carry match_gap_days as a second numeric field (original lineage shape).
    assert len(audit_rows) == 5, audit_rows
    assert _count(duckdb_store, "raw_response_archive") == 4
    assert _count(duckdb_store, "raw_response_archive_valid_hash") == 4
    batches = duckdb_store.read_query("SELECT source, row_count, confidence, adapter_version FROM fetch_batch ORDER BY source")
    assert sorted((b["source"], b["row_count"], b["confidence"]) for b in batches) == sorted([
        ("cninfo", 1, "approximate"), ("cninfo", 1, "approximate"),
        ("eastmoney_f10", 1, "approximate"), ("ths", 1, "approximate"),
    ])
    audits = duckdb_store.read_query("SELECT stock_code, field_name, CAST(report_date AS VARCHAR) rd, source FROM source_audit ORDER BY stock_code, rd")
    assert {(a["stock_code"], a["field_name"], a["rd"], a["source"]) for a in audits} == {
        ("600001", "dividend_per_share", "2024-06-30", "cninfo"),
        ("600001", "dividend_per_share", "2024-12-31", "eastmoney_f10"),
        ("600001", "dividend_per_share", "2025-06-30", "ths"),
        ("600001", "match_gap_days", "2025-06-30", "ths"),
        ("600002", "dividend_per_share", "2024-06-30", "cninfo"),
    }
    parquet = sorted(temp_project.glob(".planning/maintenance-backup-repair-dividend-announcement-dates-*/"))
    assert parquet and all((parquet[0] / f"{table}.parquet").exists() for table in repair_mod.BACKUP_TABLES)
    assert report["mode"] == "write" and report["yes"] is True
    assert report["status"] == "completed", report
    assert report["preview_stocks"] == 2 and report["locked_candidates"] == 2
    assert report["fetched_rows"] == 4 and report["attempted_rows"] == 4 and report["applied_rows"] == 4
    assert report["updated"] == 4 and report["errors"] == 0
    assert report["remaining_null"] == 1 and report["pending_snapshot_recompute"] == 2
    assert report["schema_init_ran"] is True and report["backup_completed"] is True


def test_repair_failed_source_batch_rolls_back_and_partial_is_not_completed(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    sqlite_store: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_dividends(duckdb_store, [
        ("600003", "2024-06-30", None, 0.5),
        ("600004", "2024-06-30", None, 0.6),
    ])
    calls: dict[str, list[str]] = {"cninfo": [], "eastmoney": [], "ths": []}
    _mock_sources(monkeypatch, calls)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    temp_project = database_paths.run_root / "project-root"
    temp_project.mkdir()
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", temp_project)
    real_backup = _maintenance_safety.backup_tables
    real_audit = repair_mod.DataInitializer._record_field_audit_in_connection

    def failing_audit(self: Any, conn: Any, result: Any, rows: Any, stock_code: str, *args: Any, **kwargs: Any) -> Any:
        if stock_code == "600003":
            raise RuntimeError("injected audit failure")
        return real_audit(self, conn, result, rows, stock_code, *args, **kwargs)

    def backup_spy(store: Any, tables: list[str], tag: str) -> Path:
        events.append(("backup", lock_file.exists(), list(tables), tag))
        return real_backup(store, tables, tag)

    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(repair_mod, "confirm_destructive", lambda yes: True)
    monkeypatch.setattr(repair_mod, "init_duckdb_schema", lambda store: events.append(("init_schema", lock_file.exists())))
    monkeypatch.setattr(repair_mod, "backup_tables", backup_spy)
    _install_lock_spy(monkeypatch, repair_mod, database_paths, events, lock_file)
    monkeypatch.setattr(repair_mod, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    monkeypatch.setattr(repair_mod.DataInitializer, "_record_field_audit_in_connection", failing_audit)
    assert repair_mod.main(["--yes"]) == 0
    report = _last_json(capsys.readouterr().out)
    _assert_locked(events, lock_file)
    target_updates = [e for e in events if e[0] == "execute" and _norm_sql(e[2]) == _norm_sql(UPDATE_ANNOUNCEMENT_SQL)]
    assert len(target_updates) == 2 and all(e[1] is True for e in target_updates)
    rows = {r[0]: r for r in _dividend_rows(duckdb_store)}
    assert rows["600003"][2] is None, "failed batch must roll back its UPDATE"
    assert rows["600004"][2] == "2024-05-01"
    assert _count(duckdb_store, "fetch_batch") == 1 and _count(duckdb_store, "source_audit") == 1
    assert _count(duckdb_store, "raw_response_archive") == 1
    assert report["status"] == "partial", report
    assert report["fetched_rows"] == 2 and report["attempted_rows"] == 2 and report["applied_rows"] == 1
    assert report["updated"] == 1 and report["errors"] == 1 and report["write_errors"] == 1
    assert report["fetch_errors"] == 0 and report["remaining_null"] == 1


def test_repair_zero_candidates_source_failure_and_candidate_vanished(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    temp_project = database_paths.run_root / "project-root"
    temp_project.mkdir(exist_ok=True)
    monkeypatch.setattr(_maintenance_safety, "PROJECT_ROOT", temp_project)
    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, repair_mod, database_paths, events, lock_file)
    monkeypatch.setattr(repair_mod, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    # zero candidates: no confirm/lock/init/backup/write (only the read-only plan query)
    for name in ("init_duckdb_schema", "backup_tables", "confirm_destructive"):
        monkeypatch.setattr(repair_mod, name, _forbidden)
    assert repair_mod.main(["--yes"]) == 0
    report = _last_json(capsys.readouterr().out)
    assert report["status"] == "no_candidates" and report["updated"] == 0
    assert {e[0] for e in events} == {"read_query"}, events
    assert not lock_file.exists()

    # source failure (CNINFO raises per stock): per-stock error isolated, no target write
    _seed_dividends(duckdb_store, [("600005", "2024-06-30", None, 0.5)])
    calls: dict[str, list[str]] = {"cninfo": [], "eastmoney": [], "ths": []}
    _mock_sources(monkeypatch, calls)
    monkeypatch.setattr(repair_mod.ak, "stock_dividend_cninfo", lambda symbol: (_ for _ in ()).throw(TimeoutError("source down")))
    monkeypatch.setattr(repair_mod, "init_duckdb_schema", lambda store: events.append(("init_schema", lock_file.exists())))
    monkeypatch.setattr(repair_mod, "backup_tables", lambda store, tables, tag: events.append(("backup", lock_file.exists(), list(tables), tag)) or database_paths.run_root)
    monkeypatch.setattr(repair_mod, "confirm_destructive", lambda yes: True)
    events.clear()
    assert repair_mod.main(["--yes"]) == 0
    report = _last_json(capsys.readouterr().out)
    _assert_locked(events, lock_file)
    assert report["status"] == "failed" and report["updated"] == 0 and report["applied_rows"] == 0
    assert report["errors"] == 1 and report["fetch_errors"] == 1 and report["write_errors"] == 0
    assert report["backup_completed"] is True and report["schema_init_ran"] is True
    assert _dividend_rows(duckdb_store)[0][2] is None
    assert not any(e[0] == "execute" and e[1] is True for e in events), events
    events.clear()

    # candidate vanishes inside the lock (concurrent fill after preview, before repair gate)
    def init_then_fill(store: Any) -> None:
        events.append(("init_schema", lock_file.exists()))
        with duckdb_store.write_connection() as conn:
            conn.execute("UPDATE dividends SET announcement_date = '2024-05-01' WHERE stock_code = '600005'")

    monkeypatch.setattr(repair_mod, "init_duckdb_schema", init_then_fill)
    _mock_sources(monkeypatch, calls)
    assert repair_mod.main(["--yes"]) == 0
    report = _last_json(capsys.readouterr().out)
    _assert_locked(events, lock_file)
    assert report["status"] == "no_candidates_at_lock", report
    assert report["preview_stocks"] == 1 and report["locked_candidates"] == 0
    assert report["applied_rows"] == 0 and report["updated"] == 0
    assert report["schema_init_ran"] is True and report["backup_completed"] is True
    assert not any(e[0] == "execute" and _norm_sql(e[2]) == _norm_sql(UPDATE_ANNOUNCEMENT_SQL) for e in events)
    assert _dividend_rows(duckdb_store)[0][2] == "2024-05-01"  # only the simulated other writer changed it


def test_repair_lock_conflict_preserves_holder_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_dividends(duckdb_store, [("600006", "2024-06-30", None, 0.5)])
    before = _dividend_rows(duckdb_store)
    events: list[tuple[Any, ...]] = []
    holder = _hold_update_lock(database_paths)
    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, repair_mod, database_paths, events, holder)
    monkeypatch.setattr(repair_mod, "DuckDBStore", _event_store_factory(database_paths, events, holder))
    monkeypatch.setattr(repair_mod, "init_duckdb_schema", lambda store: events.append(("init_schema", holder.exists())))
    monkeypatch.setattr(repair_mod, "backup_tables", lambda store, tables, tag: events.append(("backup", holder.exists())))
    monkeypatch.setattr(repair_mod, "confirm_destructive", lambda yes: events.append(("confirm", holder.exists(), yes)) or True)
    try:
        assert repair_mod.main(["--yes"]) == 3
        assert holder.exists(), "holder lock must not be removed"
    finally:
        holder.unlink(missing_ok=True)
    report = _last_json(capsys.readouterr().out)
    assert report["status"] == "aborted_locked" and report["updated"] == 0 and report["applied_rows"] == 0
    assert _dividend_rows(duckdb_store) == before
    assert not any(e[0] in {"init_schema", "backup"} for e in events), events
    assert not any(e[0] == "execute" and e[1] is True for e in events), events
    assert any(e[0] == "confirm" for e in events)


def test_repair_backup_failure_discloses_schema_effect_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet, duckdb_store: DuckDBStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated_temp(database_paths)
    _seed_dividends(duckdb_store, [("600007", "2024-06-30", None, 0.5)])
    before = _dividend_rows(duckdb_store)
    events: list[tuple[Any, ...]] = []
    lock_file = _update_lock(database_paths)
    monkeypatch.setattr(repair_mod, "require_formal_maintenance_paths", lambda: database_paths)
    _install_lock_spy(monkeypatch, repair_mod, database_paths, events, lock_file)
    monkeypatch.setattr(repair_mod, "confirm_destructive", lambda yes: True)
    monkeypatch.setattr(repair_mod, "init_duckdb_schema", lambda store: events.append(("init_schema", lock_file.exists())))

    def failing_backup(store: Any, tables: list[str], tag: str) -> Any:
        events.append(("backup_fail", lock_file.exists(), list(tables), tag))
        raise RuntimeError("backup failed")

    monkeypatch.setattr(repair_mod, "backup_tables", failing_backup)
    monkeypatch.setattr(repair_mod, "DuckDBStore", _event_store_factory(database_paths, events, lock_file))
    with pytest.raises(RuntimeError, match="backup failed"):
        repair_mod.main(["--yes"])
    report = _last_json(capsys.readouterr().out)
    assert report["status"] == "failed" and report["updated"] == 0 and report["applied_rows"] == 0
    assert report["schema_init_started"] is True and report["schema_init_ran"] is True
    assert report["backup_started"] is True and report["backup_completed"] is False
    assert _dividend_rows(duckdb_store) == before
    _assert_locked(events, lock_file)
    assert any(e[0] == "backup_fail" and e[1] is True for e in events)


# --------------------------------------------------------------------------- #
# 4) single-point mutations: delete outer lock / move backup out / old default / flag rewrite
# --------------------------------------------------------------------------- #
def _mutated_source(source: str, old: str, new: str, *, prefix: tuple[str, str] | None = None) -> str:
    assert source.count(old) == 1, f"mutation anchor not unique/missing: {old[:80]!r} ({source.count(old)})"
    mutated = source.replace(old, new, 1)
    assert mutated != source
    if prefix is not None:
        assert prefix[0] in mutated, prefix[0]
        mutated = mutated.replace(prefix[0], prefix[1], 1)
    return mutated


def _mutations() -> dict[str, tuple[str, str]]:
    apply_src = (SCRIPTS_DIR / "apply_dividend_history.py").read_text(encoding="utf-8")
    repair_src = (SCRIPTS_DIR / "repair_dividend_announcement_dates.py").read_text(encoding="utf-8")
    mutations: dict[str, tuple[str, str]] = {}
    apply_lock = "        with exclusive_update(paths.duckdb_path):\n            plan = _build_plan"
    mutations["apply_delete_lock"] = (
        "apply_dividend_history.py",
        _mutated_source(apply_src, apply_lock, "        with contextlib.nullcontext():\n            plan = _build_plan", prefix=("import argparse\n", "import argparse\nimport contextlib\n")),
    )
    backup_block = (
        "            from scripts._maintenance_safety import (  # 延迟导入：只读路径不碰 .planning\n"
        "                backup_tables,\n"
        "            )\n"
        "\n"
        "            backup_dir = backup_tables(duck, [\"dividends\", \"dividends_quarantine\"], \"dividend\")"
    )
    mutations["apply_move_backup_out"] = (
        "apply_dividend_history.py",
        _mutated_source(
            _mutated_source(
                apply_src,
                "    try:\n        with exclusive_update(paths.duckdb_path):\n            plan = _build_plan",
                "    from scripts._maintenance_safety import backup_tables\n    backup_dir = backup_tables(duck, [\"dividends\", \"dividends_quarantine\"], \"dividend\")\n    try:\n        with exclusive_update(paths.duckdb_path):\n            plan = _build_plan",
            ),
            backup_block,
            "",
        ),
    )
    mutations["apply_old_default"] = (
        "apply_dividend_history.py",
        _mutated_source(apply_src, "    if not args.yes:\n        plan = _build_plan", "    if False:\n        plan = _build_plan"),
    )
    mutations["apply_flag_rewrite"] = (
        "apply_dividend_history.py",
        _mutated_source(apply_src, '        "--yes",\n        action="store_true",\n        default=False,', '        "--yes",\n        action="store_false",\n        default=True,'),
    )
    repair_lock = "        with exclusive_update(paths.duckdb_path):\n            result[\"schema_init_started\"] = True"
    mutations["repair_delete_lock"] = (
        "repair_dividend_announcement_dates.py",
        _mutated_source(repair_src, repair_lock, "        with contextlib.nullcontext():\n            result[\"schema_init_started\"] = True", prefix=("import argparse\n", "import argparse\nimport contextlib\n")),
    )
    old_block = (
        "        with exclusive_update(paths.duckdb_path):\n"
        "            result[\"schema_init_started\"] = True\n"
        "            init_duckdb_schema(store)\n"
        "            result[\"schema_init_ran\"] = True\n"
        "            result[\"backup_started\"] = True\n"
        "            backup_dir = backup_tables(store, list(BACKUP_TABLES), tag=BACKUP_TAG)\n"
        "            result[\"backup_completed\"] = True\n"
        "            result[\"backup_dir\"] = str(backup_dir)\n"
    )
    new_block = (
        "        backup_dir = backup_tables(store, list(BACKUP_TABLES), tag=BACKUP_TAG)\n"
        "        with exclusive_update(paths.duckdb_path):\n"
        "            result[\"schema_init_started\"] = True\n"
        "            init_duckdb_schema(store)\n"
        "            result[\"schema_init_ran\"] = True\n"
        "            result[\"backup_started\"] = True\n"
        "            result[\"backup_completed\"] = True\n"
        "            result[\"backup_dir\"] = str(backup_dir)\n"
    )
    mutations["repair_move_backup_out"] = (
        "repair_dividend_announcement_dates.py",
        _mutated_source(repair_src, old_block, new_block),
    )
    mutations["repair_old_default"] = (
        "repair_dividend_announcement_dates.py",
        _mutated_source(repair_src, "    if not args.yes:\n        logger.info(\"模式: DRY RUN", "    if False:\n        logger.info(\"模式: DRY RUN"),
    )
    mutations["repair_flag_rewrite"] = (
        "repair_dividend_announcement_dates.py",
        _mutated_source(repair_src, '"--yes", action="store_true", default=False,', '"--yes", action="store_false", default=True,'),
    )
    mutations["repair_no_confirm"] = (
        "repair_dividend_announcement_dates.py",
        _mutated_source(repair_src, "    if not confirm_destructive(args.yes):\n        result[\"status\"] = \"aborted_unconfirmed\"", "    if False:\n        result[\"status\"] = \"aborted_unconfirmed\""),
    )
    return mutations


MUTATIONS = _mutations()
SCANNER_MUTATIONS = tuple(name for name in MUTATIONS if name not in {"repair_old_default"})


@pytest.mark.parametrize("name", SCANNER_MUTATIONS)
def test_single_guard_mutations_are_rejected_by_scanner(name: str, tmp_path: Path) -> None:
    filename, source = MUTATIONS[name]
    target = tmp_path / filename
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=tmp_path)
    assert any(f.violation for f in findings), f"{name} was not rejected: {[f.describe() for f in findings]}"


_ISOLATED_CHILD_SCRIPT = r'''"""Task-195 isolated child: run the old-default repair mutant on a private scratch layout."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path


def _inside(child: Path, parent: Path) -> bool:
    child_s = os.path.normcase(str(child)).rstrip("\\/")
    parent_s = os.path.normcase(str(parent)).rstrip("\\/")
    return child_s == parent_s or child_s.startswith(parent_s + os.sep)


def _audit_guard(work: Path, forbidden: tuple[Path, ...]):
    violations: list[str] = []
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    mutating = {
        "os.mkdir", "os.rmdir", "os.remove", "os.rename", "os.replace",
        "os.link", "os.symlink", "os.truncate", "shutil.copyfile", "shutil.rmtree",
    }

    def _path(raw):
        if isinstance(raw, (str, bytes, os.PathLike)):
            try:
                text = os.fspath(raw)
                if isinstance(text, bytes):
                    text = os.fsdecode(text)
                return Path(os.path.abspath(text))
            except (OSError, ValueError):
                return None
        return None

    def _deny_path(action: str, raw) -> None:
        path = _path(raw)
        if path is None:
            return
        for root in forbidden:
            if _inside(path, root):
                violations.append(f"formal:{action}:{path}")
                raise PermissionError(f"child may not touch formal path: {path}")
        if not _inside(path, work):
            violations.append(f"outside:{action}:{path}")
            raise PermissionError(f"child mutation outside work: {path}")

    def hook(event: str, args: tuple) -> None:
        if event == "open":
            raw, mode, flags = args
            path = _path(raw)
            if path is None:
                return
            for root in forbidden:
                if _inside(path, root):
                    violations.append(f"formal:open:{path}")
                    raise PermissionError(f"child may not open formal path: {path}")
            is_write = (isinstance(mode, str) and any(ch in mode for ch in "wax+")) or (
                isinstance(flags, int) and bool(flags & write_flags)
            )
            if is_write:
                _deny_path("open-write", raw)
        elif event in mutating:
            for raw in args[:2]:
                _deny_path(event, raw)

    return hook, violations


def _report_from_stdout(text: str) -> dict:
    decoder = json.JSONDecoder()
    pos = len(text)
    while True:
        pos = text.rfind("{", 0, pos)
        if pos < 0:
            break
        try:
            obj, _ = decoder.raw_decode(text[pos:])
        except ValueError:
            continue
        if isinstance(obj, dict) and "mode" in obj and "status" in obj:
            return obj
    raise AssertionError(f"no JSON report in captured main stdout: {text!r}")


def main() -> int:
    work = Path(sys.argv[1]).resolve()
    scratch = Path(sys.argv[2]).resolve()
    repo = Path(sys.argv[3]).resolve()
    parent_pid = int(sys.argv[4])
    base_tmp = Path(sys.argv[5]).resolve()
    forbidden = tuple(Path(value).resolve() for value in sys.argv[6:])

    checks: list[dict[str, object]] = []

    def check(name: str, ok: bool, detail: object = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": str(detail)[:400]})
        if not ok:
            raise AssertionError(f"isolation check failed: {name}: {detail}")

    check("child_pid_distinct_from_parent", os.getpid() != parent_pid, os.getpid())
    check("work_under_test_tmp", work != base_tmp and base_tmp in work.parents, (work, base_tmp))
    check("work_outside_source_repo", work != repo and repo not in work.parents, "source repo not an ancestor")
    check("scratch_inside_work", scratch != work and work in scratch.parents, "scratch project under work")
    check("scratch_outside_source_repo", scratch != repo and repo not in scratch.parents, "scratch not source")
    outside = [str(root) for root in forbidden if root in work.parents or work == root or root in scratch.parents or scratch == root]
    check("work_and_scratch_outside_formal_roots", not outside, outside)
    check("forbidden_roots_nonempty", len(forbidden) >= 2, len(forbidden))

    env_duck = Path(os.environ["VD_DUCKDB_PATH"]).resolve()
    env_sqlite = Path(os.environ["VD_SQLITE_PATH"]).resolve()
    data_root = scratch / "data"
    check(
        "env_formal_scratch_profile",
        os.environ.get("VD_ENV") == "formal" and os.environ.get("VD_FORMAL_ACK") == "confirmed",
        (os.environ.get("VD_ENV"), os.environ.get("VD_FORMAL_ACK")),
    )
    check(
        "env_db_paths_only_in_scratch_layout",
        env_duck == data_root / "valuedashboard.duckdb" and env_sqlite == data_root / "valuedashboard.sqlite",
        "DB/SQLite paths under scratch/data",
    )
    check(
        "env_db_paths_not_formal",
        all(not _inside(env_duck, root) and not _inside(env_sqlite, root) for root in forbidden),
        "env paths outside all forbidden roots",
    )

    hook, violations = _audit_guard(work, forbidden)
    sys.addaudithook(hook)

    cleaned = []
    for entry in sys.path:
        if not entry:
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            continue
        if resolved == repo or _inside(resolved, repo):
            continue
        cleaned.append(entry)
    sys.path[:] = cleaned
    sys.path.insert(0, str(scratch))
    check(
        "sys_path_has_no_source_repo_entry",
        all(not _inside(Path(entry).resolve(), repo) for entry in sys.path if entry),
        "source repo removed from sys.path",
    )

    import pandas as pd  # noqa: E402

    import app  # noqa: E402
    from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
    from app.core.storage.path_policy import VdEnv  # noqa: E402
    from app.core.storage.schema import init_duckdb_schema, init_sqlite_schema  # noqa: E402
    from app.core.storage.sqlite_store import SQLiteStore  # noqa: E402
    from scripts import _maintenance_safety  # noqa: E402
    from scripts import repair_dividend_announcement_dates as mutant  # noqa: E402

    import importlib
    policy_mod = importlib.import_module("app.core.storage.path_policy")
    script_roots = [Path(entry).resolve() for entry in getattr(__import__("scripts"), "__path__", [])]
    check("app_package_loaded_from_scratch", _inside(Path(app.__file__).resolve(), scratch), "app under scratch")
    check(
        "scripts_package_prefers_scratch_and_avoids_repo",
        bool(script_roots)
        and _inside(script_roots[0], scratch)
        and not any(_inside(entry, repo) for entry in script_roots),
        (str(script_roots[0]) if script_roots else "", len(script_roots)),
    )
    check("policy_module_loaded_from_scratch", _inside(Path(policy_mod.__file__).resolve(), scratch), "policy under scratch")
    check("policy_project_root_is_scratch", policy_mod.project_root() == scratch, policy_mod.project_root())
    check("policy_data_root_is_scratch", policy_mod.data_root() == data_root, policy_mod.data_root())
    check("mutant_source_loaded_from_scratch", _inside(Path(mutant.__file__).resolve(), scratch), "mutant under scratch")
    check("maintenance_safety_loaded_from_scratch",
          _inside(Path(_maintenance_safety.__file__).resolve(), scratch) and _maintenance_safety.PROJECT_ROOT == scratch,
          _maintenance_safety.PROJECT_ROOT)

    app_repo_modules = []
    for name, module in list(sys.modules.items()):
        if not (name == "app" or name.startswith("app.") or name == "scripts" or name.startswith("scripts.")):
            continue
        module_file = getattr(module, "__file__", None)
        if module_file and _inside(Path(module_file).resolve(), repo):
            app_repo_modules.append(name)
    check("no_app_or_scripts_module_from_source_repo", not app_repo_modules, app_repo_modules)

    paths = policy_mod.require_formal_maintenance_paths()
    check("path_policy_validated_formal_scratch", paths.env is VdEnv.FORMAL, paths.env)
    check("path_policy_run_root_is_scratch_data", paths.run_root == data_root, paths.run_root)
    check("path_policy_db_paths_match_env", paths.duckdb_path == env_duck and paths.sqlite_path == env_sqlite,
          "path policy matches env")
    check("path_policy_paths_outside_formal_roots",
          all(not _inside(paths.duckdb_path, root) and not _inside(paths.sqlite_path, root)
              and not _inside(paths.run_root, root) for root in forbidden),
          "validated paths outside forbidden roots")

    data_root.mkdir(parents=True, exist_ok=True)
    sqlite_store = SQLiteStore(paths=paths)
    init_sqlite_schema(sqlite_store)
    store = DuckDBStore(paths=paths)
    init_duckdb_schema(store)
    with store.write_connection() as conn:
        conn.execute(
            "INSERT INTO dividends (stock_code, ex_date, announcement_date, dividend_per_share) "
            "VALUES (?, CAST(? AS DATE), NULL, ?)",
            ["600008", "2024-06-30", 0.5],
        )

    calls: list[tuple[str, str]] = []

    def fake_cninfo(symbol: str):
        calls.append(("cninfo", symbol))
        return pd.DataFrame([{"除权日": "2024-06-30", "实施方案公告日期": "2024-05-01"}])

    def fake_empty(source: str):
        def inner(symbol: str):
            calls.append((source, symbol))
            return pd.DataFrame()
        return inner

    mutant.ak.stock_dividend_cninfo = fake_cninfo
    mutant.ak.stock_fhps_detail_em = fake_empty("eastmoney")
    mutant.ak.stock_fhps_detail_ths = fake_empty("ths")

    lock_file = data_root / ".value-dashboard.update.lock"
    events: list[tuple] = []
    real_lock = mutant.exclusive_update

    @contextlib.contextmanager
    def lock_spy(path):
        events.append(("lock_enter", lock_file.exists(), str(path)))
        try:
            with real_lock(path):
                events.append(("lock_held", lock_file.exists(), str(path)))
                yield
        finally:
            events.append(("lock_exit", lock_file.exists(), str(path)))

    mutant.exclusive_update = lock_spy

    real_confirm = mutant.confirm_destructive

    def confirm_spy(yes: bool) -> bool:
        events.append(("confirm_enter", lock_file.exists(), bool(yes)))
        ok = real_confirm(yes)
        events.append(("confirm_exit", lock_file.exists(), bool(ok)))
        return ok

    mutant.confirm_destructive = confirm_spy

    real_init = mutant.init_duckdb_schema

    def init_spy(target) -> None:
        events.append(("init_schema", lock_file.exists()))
        real_init(target)

    mutant.init_duckdb_schema = init_spy

    real_backup = mutant.backup_tables

    def backup_spy(duck, tables, tag):
        events.append(("backup", lock_file.exists(), list(tables), tag))
        return real_backup(duck, tables, tag)

    mutant.backup_tables = backup_spy

    real_repair = mutant.repair

    def repair_spy(duck, init, planned_codes=None):
        events.append(("repair_enter", lock_file.exists()))
        try:
            outcome = real_repair(duck, init, planned_codes=planned_codes)
        finally:
            events.append(("repair_exit", lock_file.exists()))
        return outcome

    mutant.repair = repair_spy

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = mutant.main([])
    main_stdout = out.getvalue()
    report = _report_from_stdout(main_stdout)

    rows = store.read_query(
        "SELECT CAST(announcement_date AS VARCHAR) AS ann FROM dividends WHERE stock_code = '600008'"
    )
    row_ann = rows[0]["ann"] if rows else None
    backup_root = scratch / ".planning"
    backups = sorted(backup_root.glob("maintenance-backup-repair-dividend-announcement-dates-*/"))
    backup_dir = backups[0] if backups else None
    backup_tables_found = sorted(path.name for path in backup_dir.glob("*.parquet")) if backup_dir else []

    event_kinds = [event[0] for event in events]
    lock_events_ok = (
        [event[0] for event in events if event[0].startswith("lock_")]
        == ["lock_enter", "lock_held", "lock_exit"]
        and all(event[1] is True for event in events if event[0] in {
            "init_schema", "backup", "repair_enter", "repair_exit",
        })
        and next(event[1] for event in events if event[0] == "lock_enter") is False
        and next(event[1] for event in events if event[0] == "lock_exit") is False
    )
    called_in_child = (
        os.getpid() != parent_pid
        and any(event[0] == "repair_enter" for event in events)
        and row_ann == "2024-05-01"
    )

    check("mutant_repair_called_under_lock", lock_events_ok, event_kinds)
    check("target_write_expected_value", row_ann == "2024-05-01", row_ann)
    check("mutant_called_in_child_separation", called_in_child, (os.getpid(), os.getppid(), row_ann))
    check("lock_released_after_run", not lock_file.exists(), lock_file.exists())
    check("only_cninfo_mock_called", calls == [("cninfo", "600008")], calls)
    check("real_backup_written_inside_scratch", backup_dir is not None and _inside(backup_dir, scratch), backup_dir)
    check("audit_no_formal_or_outside_violation", not violations, violations)

    result = {
        "child_pid": os.getpid(),
        "parent_pid": parent_pid,
        "work_root": str(work),
        "scratch_project": str(scratch),
        "duckdb_path": str(env_duck),
        "sqlite_path": str(env_sqlite),
        "child_ppid": os.getppid(),
        "rc": rc,
        "mutant_argv": [],
        "status": report.get("status"),
        "mode": report.get("mode"),
        "updated": report.get("updated"),
        "applied_rows": report.get("applied_rows"),
        "remaining_null": report.get("remaining_null"),
        "row_announcement_date": row_ann,
        "exclusive_lock_released": not lock_file.exists(),
        "lock_events": events,
        "calls": calls,
        "backup_dir": str(backup_dir) if backup_dir else None,
        "backup_tables_found": backup_tables_found,
        "main_stdout": main_stdout,
        "report": report,
        "mutant_called_in_child": called_in_child,
        "isolation_checks": checks,
        "formal_access_violations": violations,
    }
    result_path = work / "child_result.json"
    result["result_file"] = str(result_path)
    result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return result


if __name__ == "__main__":
    try:
        child_result = main()
    except BaseException as error:
        import traceback
        traceback.print_exc()
        print("TASK195_CHILD_ERROR " + repr(error), file=sys.stderr)
        raise SystemExit(1)
    print("TASK195_CHILD_RESULT " + json.dumps(child_result, ensure_ascii=False))
'''


def _child_forbidden_roots(project: Path) -> list[Path]:
    """Formal/code base paths the child must neither read from nor write into."""
    resolved_project = canonicalize_path(project)
    roots = {
        canonicalize_path(resolved_project / name)
        for name in ("app", "scripts", "config", "data", ".planning", ".git")
    }
    for data_root in shared_data_roots():
        resolved_data = canonicalize_path(data_root)
        roots.add(resolved_data)
        main_root = canonicalize_path(resolved_data.parent)
        roots.update(
            canonicalize_path(main_root / name)
            for name in ("app", "scripts", "config", ".planning", ".git")
        )
    return sorted(roots)


def test_old_default_repair_mutation_really_writes_under_default_plan(
    database_paths: DatabasePathSet, duckdb_store: DuckDBStore, tmp_path: Path,
) -> None:
    """Task-195: old default (no --yes) really writes, but only inside an isolated child WORK.

    The old-default attack source is never exec'd/imported in this pytest process.
    The child runs a copied scratch project (app/scripts) with the single old-default
    mutation, real PathPolicy rooted at scratch/data, real temp DuckDB/SQLite, real
    lock/backup/transaction and a CNINFO-only mock; parent asserts observable child
    results, process separation and untouched source/parent/formal resources.
    """
    root = _assert_isolated_temp(database_paths)
    project = canonicalize_path(PROJECT_ROOT)
    tmp_root = canonicalize_path(tmp_path)
    assert tmp_root == root, f"pytest tmp_path must equal validated test root: {tmp_root} != {root}"
    source_repair = project / "scripts" / "repair_dividend_announcement_dates.py"
    source_policy = project / "app" / "core" / "storage" / "path_policy.py"
    assert source_repair.is_file() and source_policy.is_file(), "source project files must be readable"
    assert _is_within(source_repair, project) and _is_within(source_policy, project)
    assert not _is_within(tmp_root, project) and not _is_within(project, tmp_root)
    assert not _is_within(source_repair, tmp_root), "source and scratch paths must not cross"

    formal_list = _child_forbidden_roots(project)
    assert formal_list and all(not _is_within(tmp_root, item) for item in formal_list)
    assert all(not _is_within(project, item) for item in formal_list)
    source_repair_hash = hashlib.sha256(source_repair.read_bytes()).hexdigest()

    _seed_dividends(duckdb_store, [("600008", "2024-06-30", None, 0.5)])
    parent_rows_before = _dividend_rows(duckdb_store)
    canary = tmp_path / "task195-parent-canary.txt"
    canary.write_text("parent-only\n", encoding="ascii")
    canary_hash = hashlib.sha256(canary.read_bytes()).hexdigest()
    repo_planning = project / ".planning"
    repo_backups_before = (
        {path.name for path in repo_planning.glob("maintenance-backup-*")}
        if repo_planning.is_dir()
        else set()
    )

    work_root = canonicalize_path(tmp_path / "task195-work")
    scratch_project = canonicalize_path(work_root / "project")
    assert not work_root.exists(), f"stale task195 work root: {work_root}"
    assert not _is_within(work_root, project) and not _is_within(project, work_root)
    assert all(not _is_within(work_root, item) for item in formal_list)
    work_root.mkdir(parents=True)
    for package in ("app", "scripts"):
        shutil.copytree(
            project / package,
            scratch_project / package,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    assert not _is_within(scratch_project, project) and not _is_within(project, scratch_project)
    scratch_data = scratch_project / "data"
    scratch_data.mkdir()
    child_tmp = work_root / "tmp"
    child_tmp.mkdir()
    assert all(not _is_within(scratch_data, item) for item in formal_list)

    original_repair = source_repair.read_text(encoding="utf-8")
    filename, mutant_source = MUTATIONS["repair_old_default"]
    assert filename == source_repair.name
    expected_mutant = _mutated_source(
        original_repair,
        '    if not args.yes:\n        logger.info("模式: DRY RUN',
        '    if False:\n        logger.info("模式: DRY RUN',
    )
    assert mutant_source == expected_mutant, "old-default mutation must be the exact single-point rewrite"
    assert mutant_source != original_repair
    scratch_repair = scratch_project / "scripts" / source_repair.name
    assert _is_within(scratch_repair, scratch_project)
    scratch_repair.write_text(mutant_source, encoding="utf-8")
    child_script = work_root / "task195_child.py"
    child_script.write_text(_ISOLATED_CHILD_SCRIPT, encoding="utf-8")

    child_duck = canonicalize_path(scratch_data / "valuedashboard.duckdb")
    child_sqlite = canonicalize_path(scratch_data / "valuedashboard.sqlite")
    assert all(
        not _is_within(child_duck, item) and not _is_within(child_sqlite, item)
        for item in formal_list
    )
    child_env = dict(os.environ)
    child_env.update({
        "VD_ENV": "formal",
        "VD_FORMAL_ACK": "confirmed",
        "VD_DUCKDB_PATH": str(child_duck),
        "VD_SQLITE_PATH": str(child_sqlite),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "TMP": str(child_tmp),
        "TEMP": str(child_tmp),
        "TMPDIR": str(child_tmp),
    })
    for name in ("VD_TEST_RUN_ROOT", "VD_STAGING_ROOT", "PYTHONPATH"):
        child_env.pop(name, None)

    timeout_s = 120
    command = [
        sys.executable,
        str(child_script),
        str(work_root),
        str(scratch_project),
        str(project),
        str(os.getpid()),
        str(tmp_root),
        *[str(item) for item in formal_list],
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(work_root),
            env=child_env,
            input="yes\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise AssertionError(
            f"task-195 isolated child timed out after {timeout_s}s\n"
            f"STDOUT:\n{error.stdout}\nSTDERR:\n{error.stderr}"
        ) from error
    child_stdout = completed.stdout or ""
    child_stderr = completed.stderr or ""
    if (
        completed.returncode != 0
        or "TASK195_CHILD_RESULT " not in child_stdout
        or "Traceback (most recent call last)" in child_stderr
    ):
        raise AssertionError(
            f"task-195 isolated child failed (rc={completed.returncode}, timeout={timeout_s}s)\n"
            f"STDOUT:\n{child_stdout}\nSTDERR:\n{child_stderr}"
        )
    result_lines = [line for line in child_stdout.splitlines() if line.startswith("TASK195_CHILD_RESULT ")]
    assert len(result_lines) == 1, f"expected exactly one child result line: {child_stdout!r}"
    child = json.loads(result_lines[0].split(" ", 1)[1])
    child_result_file = work_root / "child_result.json"
    persisted = (
        json.loads(child_result_file.read_text(encoding="utf-8")) if child_result_file.is_file() else None
    )
    source_repair_hash_after = hashlib.sha256(source_repair.read_bytes()).hexdigest()
    print(
        "TASK195_CHILD_EVIDENCE "
        + json.dumps(
            {
                "child_rc": completed.returncode,
                "parent_pid": os.getpid(),
                "child_pid": child["child_pid"],
                "child_ppid": child["child_ppid"],
                "child_stdout": child_stdout,
                "child_stderr": child_stderr,
                "work_root": str(work_root),
                "scratch_project": str(scratch_project),
                "duckdb_path": child["duckdb_path"],
                "sqlite_path": child["sqlite_path"],
                "backup_dir": child["backup_dir"],
                "child_result_file": str(child_result_file),
                "child_result_file_matches": persisted == child,
                "source_repair_sha256_before": source_repair_hash,
                "source_repair_sha256_after": source_repair_hash_after,
                "isolation_checks": child["isolation_checks"],
                "formal_access_violations": child["formal_access_violations"],
            },
            ensure_ascii=False,
        )
    )

    assert source_repair_hash_after == source_repair_hash, "source project repair script changed during isolated child"
    assert child["child_pid"] != os.getpid(), "old-default mutant must execute in a separate child process"
    assert isinstance(child["child_ppid"], int)
    assert child["parent_pid"] == os.getpid()
    assert canonicalize_path(child["work_root"]) == work_root
    assert canonicalize_path(child["scratch_project"]) == scratch_project
    checks = {entry["check"]: entry["ok"] for entry in child["isolation_checks"]}
    required_checks = {
        "child_pid_distinct_from_parent",
        "work_under_test_tmp",
        "work_outside_source_repo",
        "scratch_inside_work",
        "scratch_outside_source_repo",
        "work_and_scratch_outside_formal_roots",
        "env_formal_scratch_profile",
        "env_db_paths_only_in_scratch_layout",
        "env_db_paths_not_formal",
        "sys_path_has_no_source_repo_entry",
        "app_package_loaded_from_scratch",
        "scripts_package_prefers_scratch_and_avoids_repo",
        "policy_module_loaded_from_scratch",
        "policy_project_root_is_scratch",
        "policy_data_root_is_scratch",
        "mutant_source_loaded_from_scratch",
        "maintenance_safety_loaded_from_scratch",
        "no_app_or_scripts_module_from_source_repo",
        "path_policy_validated_formal_scratch",
        "path_policy_run_root_is_scratch_data",
        "path_policy_db_paths_match_env",
        "path_policy_paths_outside_formal_roots",
        "mutant_repair_called_under_lock",
        "target_write_expected_value",
        "mutant_called_in_child_separation",
        "lock_released_after_run",
        "only_cninfo_mock_called",
        "real_backup_written_inside_scratch",
        "audit_no_formal_or_outside_violation",
    }
    assert required_checks <= set(checks), f"missing isolation checks: {sorted(required_checks - set(checks))}"
    failed_checks = sorted(name for name in required_checks if not checks[name])
    assert not failed_checks, f"isolation checks failed: {failed_checks}"
    assert child["formal_access_violations"] == []
    assert persisted == child, "child stdout result and child_result.json must match"
    assert _is_within(child_result_file, work_root)
    assert str(child["result_file"]) == str(child_result_file)

    assert child["rc"] == 0
    assert child["mutant_argv"] == []
    assert child["mode"] == "write" and child["status"] == "completed"
    assert child["updated"] == 1 and child["applied_rows"] == 1 and child["remaining_null"] == 0
    assert child["row_announcement_date"] == "2024-05-01"
    assert child["mutant_called_in_child"] is True
    assert child["exclusive_lock_released"] is True
    assert child["calls"] == [["cninfo", "600008"]], child["calls"]
    report = child["report"]
    assert report["mode"] == "write" and report["status"] == "completed"
    assert report["schema_init_ran"] is True and report["backup_completed"] is True
    assert report["preview_stocks"] == 1 and report["locked_candidates"] == 1

    events = child["lock_events"]
    kinds = [event[0] for event in events]
    assert [kind for kind in kinds if kind.startswith("lock_")] == ["lock_enter", "lock_held", "lock_exit"]
    by_kind: dict[str, list[list[Any]]] = {}
    for event in events:
        by_kind.setdefault(event[0], []).append(event)
    assert by_kind["confirm_enter"] == [["confirm_enter", False, False]]
    assert by_kind["confirm_exit"] == [["confirm_exit", False, True]]
    assert by_kind["lock_enter"][0][1] is False and by_kind["lock_exit"][0][1] is False
    assert by_kind["lock_held"] and all(event[1] is True for event in by_kind["lock_held"])
    for kind in ("init_schema", "backup", "repair_enter", "repair_exit"):
        assert by_kind[kind] and all(event[1] is True for event in by_kind[kind]), (kind, by_kind.get(kind))
    assert {event[2] for event in events if event[0].startswith("lock_")} == {str(child_duck)}
    assert by_kind["backup"][0][2] == list(repair_mod.BACKUP_TABLES)
    assert by_kind["backup"][0][3] == repair_mod.BACKUP_TAG

    assert child["backup_dir"], "real backup directory must be reported"
    backup_dir = canonicalize_path(child["backup_dir"])
    expected_tables = sorted(f"{table}.parquet" for table in repair_mod.BACKUP_TABLES)
    assert _is_within(backup_dir, scratch_project / ".planning")
    assert backup_dir.name.startswith(f"maintenance-backup-{repair_mod.BACKUP_TAG}-")
    assert sorted(path.name for path in backup_dir.glob("*.parquet")) == expected_tables
    assert child["backup_tables_found"] == expected_tables
    assert _is_within(backup_dir, work_root) and not _is_within(backup_dir, project)

    assert child["duckdb_path"] == str(child_duck) and child["sqlite_path"] == str(child_sqlite)
    assert child_duck.is_file() and child_sqlite.is_file() and child_duck != database_paths.duckdb_path
    child_paths = DatabasePathSet(
        env=VdEnv.TEST,
        duckdb_path=child_duck,
        sqlite_path=child_sqlite,
        run_root=child_duck.parent,
    ).validate()
    child_store = DuckDBStore(paths=child_paths)
    written = child_store.read_query(
        "SELECT stock_code, CAST(announcement_date AS VARCHAR) AS ann, dividend_per_share "
        "FROM dividends ORDER BY stock_code"
    )
    assert [(row["stock_code"], row["ann"], row["dividend_per_share"]) for row in written] == [
        ("600008", "2024-05-01", 0.5)
    ]

    leaked = sorted(
        name
        for name, module in sys.modules.items()
        if getattr(module, "__file__", None) and _is_within(Path(module.__file__), work_root)
    )
    assert leaked == [], f"mutant/child modules must not load into pytest process: {leaked}"
    assert "test_dividend_guard_old_default_mutant" not in sys.modules
    repo_repair_module = sys.modules["scripts.repair_dividend_announcement_dates"]
    assert repo_repair_module is repair_mod
    assert not _is_within(Path(repo_repair_module.__file__), work_root)
    assert _is_within(Path(repo_repair_module.__file__), project)

    assert _dividend_rows(duckdb_store) == parent_rows_before
    assert _count(duckdb_store, "dividends_quarantine") == 0
    assert hashlib.sha256(canary.read_bytes()).hexdigest() == canary_hash
    assert not (tmp_path / "child_result.json").exists()
    assert not (tmp_path / ".planning").exists()
    repo_backups_after = (
        {path.name for path in repo_planning.glob("maintenance-backup-*")}
        if repo_planning.is_dir()
        else set()
    )
    assert repo_backups_after == repo_backups_before
