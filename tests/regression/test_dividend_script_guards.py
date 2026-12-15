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

Task-199: the isolated child preserves the active Python runtime even when the
venv prefix lives inside a canonical checkout, removes editable import hooks
and source roots in the child only, verifies app/scripts origins on scratch,
and gates result_file inside work before reading it. Native DuckDB/SQLite opens
are outside Python audit-hook visibility and are covered by bounded observed
checks only (PathPolicy endpoints, scratch rows, parent canary and before/after
formal DB endpoint stat snapshots).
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


_ISOLATED_CHILD_SCRIPT = r'''"""Task-195/199 isolated child: run the old-default repair mutant on a private scratch layout."""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import io
import json
import os
import site
import sys
import sysconfig
from pathlib import Path


def _inside(child: Path, parent: Path) -> bool:
    child_s = os.path.normcase(str(child)).rstrip("\\/")
    parent_s = os.path.normcase(str(parent)).rstrip("\\/")
    return child_s == parent_s or child_s.startswith(parent_s + os.sep)


def _runtime_roots() -> list[Path]:
    """Active Python runtime roots that must stay importable, even inside a checkout."""
    candidates: list[str] = [sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix]
    try:
        candidates.extend(site.getsitepackages())
    except Exception:  # pragma: no cover - defensive for odd embedded interpreters
        pass
    try:
        candidates.append(site.getusersitepackages())
    except Exception:  # pragma: no cover
        pass
    try:
        sysconfig_paths = sysconfig.get_paths()
        for key in ("purelib", "platlib", "stdlib", "platstdlib", "scripts", "include", "data"):
            value = sysconfig_paths.get(key)
            if value:
                candidates.append(value)
    except Exception:  # pragma: no cover
        pass
    roots: list[Path] = []
    for candidate in candidates:
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _in_roots(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _editable_label(obj: object) -> str:
    module = getattr(obj, "__module__", "") or getattr(type(obj), "__module__", "")
    qualname = getattr(obj, "__qualname__", "") or getattr(type(obj), "__name__", "") or getattr(obj, "__name__", "")
    return f"{module}.{qualname}".lower()


def _strip_editable_import_hooks() -> dict[str, object]:
    """Remove editable finders/path hooks from this child only (scoped private copy)."""
    finders_before = [_editable_label(finder) for finder in sys.meta_path]
    removed_finders: list[str] = []
    kept_finders = []
    for finder in list(sys.meta_path):
        label = _editable_label(finder)
        if "editable" in label or "editable" in repr(finder).lower():
            removed_finders.append(label)
            continue
        kept_finders.append(finder)
    sys.meta_path[:] = kept_finders
    hooks_before = [_editable_label(hook) for hook in sys.path_hooks]
    removed_hooks: list[str] = []
    kept_hooks = []
    for hook in list(sys.path_hooks):
        if "editable" in _editable_label(hook) or "editable" in repr(hook).lower():
            removed_hooks.append(_editable_label(hook))
            continue
        kept_hooks.append(hook)
    sys.path_hooks[:] = kept_hooks
    removed_cache: list[str] = []
    for key in list(sys.path_importer_cache):
        if "editable" in str(key).lower():
            removed_cache.append(str(key))
            sys.path_importer_cache.pop(key, None)
    return {
        "finders_before": finders_before,
        "removed_finders": removed_finders,
        "hooks_before": hooks_before,
        "removed_path_hooks": removed_hooks,
        "removed_importer_cache": removed_cache,
    }


def _canonical_source_root(path: Path) -> bool:
    try:
        return (path / "app" / "core" / "storage" / "path_policy.py").is_file() or (
            path / "scripts" / "repair_dividend_announcement_dates.py"
        ).is_file()
    except OSError:
        return False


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


def _package_origins(prefix: str):
    files: list[str] = []
    paths: dict[str, list[str]] = {}
    for name, module in list(sys.modules.items()):
        if not (name == prefix or name.startswith(prefix + ".")):
            continue
        module_file = getattr(module, "__file__", None)
        if module_file:
            files.append(os.path.abspath(module_file))
        module_path = getattr(module, "__path__", None)
        if module_path is not None:
            try:
                entries = [os.path.abspath(entry) for entry in module_path]
            except TypeError:
                entries = []
            if entries:
                paths[name] = entries
    return files, paths


def main() -> int:
    work = Path(sys.argv[1]).resolve()
    scratch = Path(sys.argv[2]).resolve()
    target_repo = Path(sys.argv[3]).resolve()
    parent_pid = int(sys.argv[4])
    base_tmp = Path(sys.argv[5]).resolve()
    source_repo = Path(sys.argv[6]).resolve()
    forbidden = tuple(Path(value).resolve() for value in sys.argv[7:])

    checks: list[dict[str, object]] = []

    def check(name: str, ok: bool, detail: object = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": str(detail)[:600]})
        if not ok:
            raise AssertionError(f"isolation check failed: {name}: {detail}")

    repo_roots: list[Path] = []
    for candidate in (target_repo, source_repo):
        if candidate not in repo_roots:
            repo_roots.append(candidate)
    source_roots: list[Path] = []
    for repo_root in repo_roots:
        for candidate in (repo_root, repo_root / "app", repo_root / "scripts"):
            if candidate not in source_roots:
                source_roots.append(candidate)

    check("child_pid_distinct_from_parent", os.getpid() != parent_pid, os.getpid())
    check("work_under_test_tmp", work != base_tmp and base_tmp in work.parents, (work, base_tmp))
    check("work_outside_source_repo", all(work != repo and repo not in work.parents for repo in repo_roots), "work outside every source repo")
    check("scratch_inside_work", scratch != work and work in scratch.parents, "scratch project under work")
    check("scratch_outside_source_repo", all(scratch != repo and repo not in scratch.parents for repo in repo_roots), "scratch outside every source repo")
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

    runtime_roots = _runtime_roots()
    raw_path = list(sys.path)
    # Any other checkout/source root reachable from sys.path is a source root, not runtime.
    for entry in raw_path:
        if not entry or entry.startswith("__editable__"):
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            continue
        if _in_roots(resolved, runtime_roots):
            continue
        if _canonical_source_root(resolved) and resolved not in source_roots:
            source_roots.append(resolved)
    editable_removed = _strip_editable_import_hooks()
    cleaned: list[str] = []
    removed_entries: list[dict[str, str]] = []
    raw_runtime_entries: list[dict[str, str]] = []
    preserved_runtime_entries: list[dict[str, str]] = []
    for entry in raw_path:
        if not entry:
            continue
        if entry.startswith("__editable__") or entry.endswith("__path_hook__"):
            removed_entries.append({"entry": entry, "reason": "editable_placeholder"})
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            removed_entries.append({"entry": entry, "reason": "unresolvable"})
            continue
        in_runtime = _in_roots(resolved, runtime_roots)
        if in_runtime:
            raw_runtime_entries.append({"entry": entry, "resolved": str(resolved)})
        in_source = any(resolved == source or source in resolved.parents for source in source_roots)
        if in_source and not in_runtime:
            removed_entries.append({"entry": entry, "reason": "source_root"})
            continue
        cleaned.append(entry)
        if in_runtime:
            preserved_runtime_entries.append({"entry": entry, "resolved": str(resolved)})
    sys.path[:] = cleaned
    sys.path.insert(0, str(scratch))
    importlib.invalidate_caches()

    cleaned_resolved = []
    for entry in sys.path:
        if not entry:
            continue
        try:
            cleaned_resolved.append(Path(entry).resolve())
        except OSError:
            continue
    active_site_packages: list[Path] = []
    for candidate in list(site.getsitepackages()):
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            continue
        if resolved.exists() and resolved not in active_site_packages:
            active_site_packages.append(resolved)
    prefix_resolved = Path(sys.prefix).resolve()
    check(
        "editable_import_hooks_removed",
        all("editable" not in _editable_label(finder) and "editable" not in repr(finder).lower() for finder in sys.meta_path)
        and all("editable" not in _editable_label(hook) for hook in sys.path_hooks)
        and all("editable" not in str(key).lower() for key in sys.path_importer_cache),
        editable_removed,
    )
    check(
        "runtime_entries_preserved",
        bool(raw_runtime_entries) and len(preserved_runtime_entries) == len(raw_runtime_entries),
        {"raw": len(raw_runtime_entries), "preserved": len(preserved_runtime_entries), "runtime_roots": [str(root) for root in runtime_roots]},
    )
    check(
        "active_site_packages_preserved",
        bool(active_site_packages)
        and any(prefix_resolved == entry or prefix_resolved in entry.parents for entry in cleaned_resolved)
        and all(any(entry == package or package in entry.parents for entry in cleaned_resolved) for package in active_site_packages),
        {"site_packages": [str(package) for package in active_site_packages], "prefix": str(prefix_resolved)},
    )
    source_path_entries = []
    for entry in sys.path:
        if not entry:
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            continue
        if _in_roots(resolved, runtime_roots):
            continue
        if any(resolved == source or source in resolved.parents for source in source_roots):
            source_path_entries.append(entry)
    check(
        "sys_path_has_no_source_repo_entry",
        not source_path_entries,
        {"source_entries": source_path_entries, "removed": removed_entries},
    )

    # Previous task-195 filter (any resolved sys.path entry under the target repo) would drop active runtime.
    legacy_dropped = []
    for entry in raw_path:
        if not entry:
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            continue
        if resolved == target_repo or _inside(resolved, target_repo):
            legacy_dropped.append({"entry": entry, "resolved": str(resolved), "in_runtime": _in_roots(resolved, runtime_roots)})
    legacy_dropped_runtime = [item for item in legacy_dropped if item["in_runtime"]]

    import pandas as pd  # noqa: E402

    import app  # noqa: E402
    import scripts  # noqa: E402
    from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
    from app.core.storage.path_policy import VdEnv  # noqa: E402
    from app.core.storage.schema import init_duckdb_schema, init_sqlite_schema  # noqa: E402
    from app.core.storage.sqlite_store import SQLiteStore  # noqa: E402
    from scripts import _maintenance_safety  # noqa: E402
    from scripts import repair_dividend_announcement_dates as mutant  # noqa: E402

    policy_mod = importlib.import_module("app.core.storage.path_policy")
    pandas_origin = Path(pd.__file__).resolve()
    pandas_runtime = _in_roots(pandas_origin, runtime_roots)
    legacy_dropped_pandas_entries = [
        item for item in legacy_dropped
        if _inside(pandas_origin, Path(item["resolved"])) or Path(item["resolved"]) == pandas_origin
    ]
    check(
        "pandas_imported_from_active_runtime",
        pandas_origin.is_file() and pandas_runtime and all(_in_roots(package, runtime_roots) or package in active_site_packages for package in active_site_packages),
        {"pandas_file": str(pandas_origin), "pandas_version": pd.__version__},
    )

    app_spec_origin = getattr(getattr(app, "__spec__", None), "origin", None)
    app_path_raw = [Path(entry).resolve() for entry in getattr(app, "__path__", [])]
    check("app_package_loaded_from_scratch", _inside(Path(app.__file__).resolve(), scratch), "app under scratch")
    check(
        "app_spec_origin_from_scratch",
        app_spec_origin is not None and _inside(Path(app_spec_origin).resolve(), scratch)
        and all(_inside(entry, scratch) for entry in app_path_raw),
        {"spec_origin": app_spec_origin, "app_path": [str(entry) for entry in app_path_raw]},
    )
    scratch_scripts = (scratch / "scripts").resolve()
    script_roots_raw = [Path(entry).resolve() for entry in getattr(scripts, "__path__", [])]
    script_roots_unique: list[Path] = []
    for root in script_roots_raw:
        if root not in script_roots_unique:
            script_roots_unique.append(root)
    script_allowed_runtime: list[Path] = []
    script_unexpected: list[Path] = []
    for root in script_roots_unique:
        if root == scratch_scripts or scratch_scripts in root.parents:
            continue
        if root.name == "scripts" and _in_roots(root, runtime_roots):
            script_allowed_runtime.append(root)
            continue
        script_unexpected.append(root)
    script_duplicates = [root for root in script_roots_raw if script_roots_raw.count(root) > 1]
    script_duplicates = list(dict.fromkeys(script_duplicates))
    check(
        "scripts_package_prefers_scratch_and_avoids_repo",
        bool(script_roots_raw)
        and script_roots_raw[0] == scratch_scripts
        and scratch_scripts in script_roots_unique
        and not script_unexpected
        and not any(
            _inside(root, source) and not _in_roots(root, runtime_roots)
            for root in script_roots_unique for source in source_roots
        ),
        {"unique_roots": [str(root) for root in script_roots_unique], "allowed_runtime_scripts_roots": [str(root) for root in script_allowed_runtime],
         "duplicate_roots": [str(root) for root in script_duplicates]},
    )
    check("policy_module_loaded_from_scratch", _inside(Path(policy_mod.__file__).resolve(), scratch), "policy under scratch")
    check("policy_project_root_is_scratch", policy_mod.project_root() == scratch, policy_mod.project_root())
    check("policy_data_root_is_scratch", policy_mod.data_root() == data_root, policy_mod.data_root())
    check("mutant_source_loaded_from_scratch", _inside(Path(mutant.__file__).resolve(), scratch), "mutant under scratch")
    check("maintenance_safety_loaded_from_scratch",
          _inside(Path(_maintenance_safety.__file__).resolve(), scratch) and _maintenance_safety.PROJECT_ROOT == scratch,
          _maintenance_safety.PROJECT_ROOT)

    source_only_probes: dict[str, dict[str, object]] = {}
    for probe_name in ("_pytest_policy", "conftest"):
        source_marker = source_repo / f"{probe_name}.py"
        if not source_marker.is_file():
            continue
        try:
            spec = importlib.util.find_spec(probe_name)
        except (ImportError, AttributeError, ValueError) as error:
            spec = None
            source_only_probes[probe_name] = {"source_module": str(source_marker), "spec_found": False, "error": repr(error)}
            continue
        source_only_probes[probe_name] = {
            "source_module": str(source_marker),
            "spec_found": spec is not None,
            "origin": getattr(spec, "origin", None) if spec is not None else None,
        }
    check(
        "no_source_only_module_importable",
        bool(source_only_probes) and all(not item["spec_found"] for item in source_only_probes.values()),
        source_only_probes,
    )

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

    app_files, app_paths = _package_origins("app")
    script_files, script_paths = _package_origins("scripts")
    app_source_leaks = [file for file in app_files + [entry for entries in app_paths.values() for entry in entries] if not _inside(Path(file), scratch)]
    script_source_leaks = [file for file in script_files if not _inside(Path(file), scratch)]
    module_source_leaks: list[str] = []
    for package_name, files in (("app", app_files), ("scripts", script_files)):
        for file in files:
            if any(_inside(Path(file), repo) for repo in repo_roots):
                module_source_leaks.append(f"{package_name}:{file}")
    check("app_actual_modules_from_scratch", not app_source_leaks, {"files": len(app_files), "paths": len(app_paths), "leaks": app_source_leaks})
    check("scripts_actual_modules_from_scratch", not script_source_leaks, {"files": len(script_files), "leaks": script_source_leaks})
    check("no_app_or_scripts_module_from_source_repo", not module_source_leaks, module_source_leaks)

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
        "target_repo": str(target_repo),
        "source_repo": str(source_repo),
        "repo_roots": [str(root) for root in repo_roots],
        "source_roots": [str(root) for root in source_roots],
        "runtime_roots": [str(root) for root in runtime_roots],
        "active_site_packages": [str(package) for package in active_site_packages],
        "sys_prefix_resolved": str(prefix_resolved),
        "runtime_inside_target_repo": prefix_resolved == target_repo or target_repo in prefix_resolved.parents,
        "runtime_inside_any_source_repo": any(prefix_resolved == repo or repo in prefix_resolved.parents for repo in repo_roots),
        "target_repo_has_source_layout": (target_repo / "app" / "__init__.py").is_file() and (target_repo / "scripts" / "repair_dividend_announcement_dates.py").is_file(),
        "raw_sys_path": raw_path,
        "cleaned_sys_path": sys.path,
        "removed_sys_path_entries": removed_entries,
        "runtime_entries_total": len(raw_runtime_entries),
        "runtime_entries_preserved": len(preserved_runtime_entries),
        "editable_import_hooks_removed": editable_removed,
        "meta_path_after": [_editable_label(finder) for finder in sys.meta_path],
        "pandas_file": str(pandas_origin),
        "pandas_version": pd.__version__,
        "pandas_inside_runtime": pandas_runtime,
        "app_file": str(Path(app.__file__).resolve()),
        "app_spec_origin": app_spec_origin,
        "app_path": [str(entry) for entry in app_path_raw],
        "scripts_namespace_raw_roots": [str(root) for root in script_roots_raw],
        "scripts_namespace_unique_roots": [str(root) for root in script_roots_unique],
        "scripts_namespace_allowed_runtime_roots": [str(root) for root in script_allowed_runtime],
        "scripts_namespace_duplicate_roots": [str(root) for root in script_duplicates],
        "app_actual_files_count": len(app_files),
        "scripts_actual_files_count": len(script_files),
        "source_only_probe": source_only_probes,
        "legacy_filter_dropped_entries": legacy_dropped,
        "legacy_filter_would_drop_runtime": bool(legacy_dropped_runtime),
        "legacy_filter_would_drop_pandas_entry": bool(legacy_dropped_pandas_entries),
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
        "audit_scope": "python_audit_hook_only; native DuckDB/SQLite file opens are not observable by sys.addaudithook",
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


_NATIVE_OPEN_CAVEAT = (
    "Python sys.addaudithook observes Python-level open/os operations only; native DuckDB/SQLite "
    "file opens execute inside extension libraries and are not intercepted. Formal-DB safety here is "
    "bounded observed evidence (child env/PathPolicy endpoints are scratch-only, child report/rows are "
    "read from the scratch DB, parent before/after stat snapshots of formal DB endpoints are unchanged, "
    "and parent canary/project backups are untouched), not proof over all native opens."
)


def _child_forbidden_roots(*projects: Path) -> list[Path]:
    """Formal/code base paths the child must neither read from nor write into."""
    roots: set[Path] = set()
    for project in projects:
        resolved_project = canonicalize_path(project)
        roots.update(
            canonicalize_path(resolved_project / name)
            for name in ("app", "scripts", "config", "data", ".planning", ".git")
        )
    for data_root in shared_data_roots():
        resolved_data = canonicalize_path(data_root)
        roots.add(resolved_data)
        main_root = canonicalize_path(resolved_data.parent)
        roots.update(
            canonicalize_path(main_root / name)
            for name in ("app", "scripts", "config", ".planning", ".git")
        )
    return sorted(roots)


def _formal_db_endpoints(*projects: Path) -> list[Path]:
    """Native DB/SQLite endpoint files whose stat snapshots bracket each child run."""
    data_roots = {canonicalize_path(project / "data") for project in projects}
    for data_root in shared_data_roots():
        data_roots.add(canonicalize_path(data_root))
    names = (
        "valuedashboard.duckdb",
        "valuedashboard.duckdb.wal",
        "valuedashboard.duckdb.tmp",
        "valuedashboard.sqlite",
        "valuedashboard.sqlite-wal",
        "valuedashboard.sqlite-shm",
    )
    return sorted({canonicalize_path(root / name) for root in data_roots for name in names})


def _endpoint_snapshot(endpoints: list[Path]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for endpoint in endpoints:
        try:
            info = endpoint.stat()
        except FileNotFoundError:
            snapshot[str(endpoint)] = None
        else:
            snapshot[str(endpoint)] = {
                "size": info.st_size,
                "mtime_ns": info.st_mtime_ns,
                "ctime_ns": info.st_ctime_ns,
                "ino": info.st_ino,
            }
    return snapshot


def _tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    files = sorted(
        path for path in root.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix not in {".pyc", ".pyo"}
        and (root.name != "app" or path.relative_to(root).parts[:2] != ("web", "static"))
    )
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _source_copy_ignore(directory: str, names: list[str]) -> set[str]:
    """Skip caches and volatile frontend build artifacts (another session may rebuild them)."""
    directory_path = Path(directory)
    ignored = {
        name for name in names
        if name == "__pycache__"
        or name.endswith((".pyc", ".pyo"))
        or (directory_path.name == "static" and directory_path.parent.name == "web")
    }
    return ignored


def _canonical_runtime_repo() -> tuple[Path, Path | None]:
    """Repo root that physically owns the active resolved runtime prefix (canonical layout)."""
    prefix = canonicalize_path(sys.prefix)
    candidate = prefix.parent if prefix.name == ".venv" else None
    if candidate is not None and (candidate / "app" / "__init__.py").is_file() and (
        candidate / "scripts" / "repair_dividend_announcement_dates.py"
    ).is_file():
        python = candidate / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        return candidate, python if python.is_file() else None
    venv_python = canonicalize_path(PROJECT_ROOT) / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if venv_python.is_file() and (PROJECT_ROOT / "app" / "__init__.py").is_file():
        return canonicalize_path(PROJECT_ROOT), venv_python
    return prefix.parent, None


def _run_isolated_child_target(
    *,
    tmp_path: Path,
    work_name: str,
    target_repo: Path,
    source_repo: Path,
    python_exe: str,
    forbidden: list[Path],
    endpoints: list[Path],
    timeout_s: int = 120,
) -> dict[str, Any]:
    """Copy fresh app/scripts into a private work root, run the old-default child, verify result gating."""
    project = canonicalize_path(PROJECT_ROOT)
    tmp_root = canonicalize_path(tmp_path)
    work_root = canonicalize_path(tmp_path / work_name)
    assert not work_root.exists(), f"stale task195 work root: {work_root}"
    assert all(not _is_within(work_root, repo) and work_root != repo for repo in (project, target_repo, source_repo))
    assert all(not _is_within(work_root, item) and work_root != item for item in forbidden)
    assert all(not _is_within(work_root, endpoint) and work_root != endpoint for endpoint in endpoints)
    source_repair = project / "scripts" / "repair_dividend_announcement_dates.py"
    source_policy = project / "app" / "core" / "storage" / "path_policy.py"
    assert source_repair.is_file() and source_policy.is_file(), "source project files must be readable"
    assert _is_within(source_repair, project) and _is_within(source_policy, project)
    assert not _is_within(tmp_root, project) and not _is_within(project, tmp_root)
    assert not _is_within(source_repair, tmp_root), "source and scratch paths must not cross"
    source_repair_hash = hashlib.sha256(source_repair.read_bytes()).hexdigest()
    source_tree_before = {"app": _tree_sha256(project / "app"), "scripts": _tree_sha256(project / "scripts")}
    endpoint_snapshots_before = _endpoint_snapshot(endpoints)
    work_root.mkdir(parents=True)
    scratch_project = canonicalize_path(work_root / "project")
    assert not _is_within(scratch_project, project) and not _is_within(project, scratch_project)
    for package in ("app", "scripts"):
        shutil.copytree(
            project / package,
            scratch_project / package,
            ignore=_source_copy_ignore,
        )
    scratch_data = scratch_project / "data"
    scratch_data.mkdir()
    child_tmp = work_root / "tmp"
    child_tmp.mkdir()
    assert all(not _is_within(scratch_data, item) for item in forbidden)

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
        for item in forbidden
    )
    assert all(child_duck != endpoint and child_sqlite != endpoint for endpoint in endpoints)
    child_env = {key: value for key, value in os.environ.items() if not key.startswith("VD_")}
    for name in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONUSERBASE"):
        child_env.pop(name, None)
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
    assert sorted(key for key in child_env if key.startswith("VD_")) == [
        "VD_DUCKDB_PATH", "VD_ENV", "VD_FORMAL_ACK", "VD_SQLITE_PATH",
    ]
    assert child_env["VD_ENV"] == "formal" and child_env["VD_FORMAL_ACK"] == "confirmed"
    assert canonicalize_path(child_env["VD_DUCKDB_PATH"]) == child_duck
    assert canonicalize_path(child_env["VD_SQLITE_PATH"]) == child_sqlite
    assert all(
        not _is_within(canonicalize_path(child_env[key]), item)
        for key in ("VD_DUCKDB_PATH", "VD_SQLITE_PATH") for item in forbidden
    )

    command = [
        python_exe,
        str(child_script),
        str(work_root),
        str(scratch_project),
        str(canonicalize_path(target_repo)),
        str(os.getpid()),
        str(tmp_root),
        str(canonicalize_path(source_repo)),
        *[str(item) for item in forbidden],
    ]
    started = time.monotonic()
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
            f"{work_name} isolated child timed out after {timeout_s}s\n"
            f"STDOUT:\n{error.stdout}\nSTDERR:\n{error.stderr}"
        ) from error
    duration_s = round(time.monotonic() - started, 3)
    child_stdout = completed.stdout or ""
    child_stderr = completed.stderr or ""
    source_tree_after = {"app": _tree_sha256(project / "app"), "scripts": _tree_sha256(project / "scripts")}
    endpoint_snapshots_after = _endpoint_snapshot(endpoints)
    if (
        completed.returncode != 0
        or "TASK195_CHILD_RESULT " not in child_stdout
        or "Traceback (most recent call last)" in child_stderr
    ):
        raise AssertionError(
            f"{work_name} isolated child failed (rc={completed.returncode}, duration={duration_s}s, timeout={timeout_s}s)\n"
            f"STDOUT:\n{child_stdout}\nSTDERR:\n{child_stderr}"
        )
    assert source_tree_after == source_tree_before, f"source project tree changed during isolated child: {work_name}"
    source_repair_hash_after = hashlib.sha256(source_repair.read_bytes()).hexdigest()
    assert source_repair_hash_after == source_repair_hash, "source project repair script changed during isolated child"
    assert endpoint_snapshots_after == endpoint_snapshots_before, (
        f"formal DB endpoint stat changed during child: {work_name}"
    )
    result_lines = [line for line in child_stdout.splitlines() if line.startswith("TASK195_CHILD_RESULT ")]
    assert len(result_lines) == 1, f"expected exactly one child result line: {child_stdout!r}"
    child = json.loads(result_lines[0].split(" ", 1)[1])
    # F3: gate the persisted result path inside work BEFORE reading child_result.json.
    claimed = child.get("result_file")
    assert isinstance(claimed, str) and claimed, "child must report result_file"
    claimed_path = Path(claimed)
    assert claimed_path.is_absolute(), f"result_file must be absolute: {claimed!r}"
    resolved_claimed = canonicalize_path(claimed_path)
    child_result_file = canonicalize_path(work_root / "child_result.json")
    assert _is_within(resolved_claimed, work_root), f"result_file must resolve inside work root: {resolved_claimed}"
    assert resolved_claimed == child_result_file, f"result_file must be work/child_result.json: {resolved_claimed}"
    assert not claimed_path.is_symlink() and not child_result_file.is_symlink(), "child result file must not be a symlink"
    assert child_result_file.is_file(), f"missing child result file: {child_result_file}"
    persisted = json.loads(child_result_file.read_text(encoding="utf-8"))
    assert persisted == child, "child stdout result and child_result.json must match"
    return {
        "name": work_name,
        "python": python_exe,
        "target_repo": canonicalize_path(target_repo),
        "source_repo": canonicalize_path(source_repo),
        "work_root": work_root,
        "scratch_project": scratch_project,
        "scratch_data": scratch_data,
        "child_tmp": child_tmp,
        "child_script": child_script,
        "child_result_file": child_result_file,
        "child_result_path_checked_inside_work_before_read": True,
        "child": child,
        "persisted": persisted,
        "child_stdout": child_stdout,
        "child_stderr": child_stderr,
        "child_rc": completed.returncode,
        "duration_s": duration_s,
        "timeout_s": timeout_s,
        "child_duck": child_duck,
        "child_sqlite": child_sqlite,
        "child_env": {key: child_env[key] for key in sorted(child_env) if key.startswith("VD_") or key in {"TMP", "TEMP", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING"}},
        "source_repair_sha256_before": source_repair_hash,
        "source_repair_sha256_after": source_repair_hash_after,
        "source_tree_sha256_before": source_tree_before,
        "source_tree_sha256_after": source_tree_after,
        "native_endpoints": [str(endpoint) for endpoint in endpoints],
        "endpoint_snapshots_before": endpoint_snapshots_before,
        "endpoint_snapshots_after": endpoint_snapshots_after,
    }


def _assert_isolated_write_outcome(run: dict[str, Any]) -> None:
    child = run["child"]
    work_root = run["work_root"]
    scratch_project = run["scratch_project"]
    child_duck = run["child_duck"]
    child_sqlite = run["child_sqlite"]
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
        "editable_import_hooks_removed",
        "runtime_entries_preserved",
        "active_site_packages_preserved",
        "pandas_imported_from_active_runtime",
        "app_spec_origin_from_scratch",
        "no_source_only_module_importable",
        "app_actual_modules_from_scratch",
        "scripts_actual_modules_from_scratch",
    }
    assert required_checks <= set(checks), f"missing isolation checks: {sorted(required_checks - set(checks))}"
    failed_checks = sorted(name for name in required_checks if not checks[name])
    assert not failed_checks, f"isolation checks failed: {failed_checks}"
    assert child["formal_access_violations"] == []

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
    assert _is_within(backup_dir, work_root)
    assert not _is_within(backup_dir, Path(run["target_repo"])) and not _is_within(backup_dir, Path(run["source_repo"]))

    assert child["duckdb_path"] == str(child_duck) and child["sqlite_path"] == str(child_sqlite)
    assert child_duck.is_file() and child_sqlite.is_file()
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


def _portability_evidence(run: dict[str, Any]) -> dict[str, Any]:
    child = run["child"]
    return {
        "target_name": run["name"],
        "python": run["python"],
        "target_repo": str(run["target_repo"]),
        "source_repo": str(run["source_repo"]),
        "target_repo_has_source_layout": child["target_repo_has_source_layout"],
        "runtime_inside_target_repo": child["runtime_inside_target_repo"],
        "runtime_inside_any_source_repo": child["runtime_inside_any_source_repo"],
        "sys_prefix_resolved": child["sys_prefix_resolved"],
        "runtime_roots": child["runtime_roots"],
        "active_site_packages": child["active_site_packages"],
        "runtime_entries_total": child["runtime_entries_total"],
        "runtime_entries_preserved": child["runtime_entries_preserved"],
        "pandas_file": child["pandas_file"],
        "pandas_version": child["pandas_version"],
        "pandas_inside_runtime": child["pandas_inside_runtime"],
        "legacy_filter_would_drop_runtime": child["legacy_filter_would_drop_runtime"],
        "legacy_filter_would_drop_pandas_entry": child["legacy_filter_would_drop_pandas_entry"],
        "legacy_filter_dropped_entries": child["legacy_filter_dropped_entries"],
        "editable_import_hooks_removed": child["editable_import_hooks_removed"],
        "meta_path_after": child["meta_path_after"],
        "scripts_namespace_unique_roots": child["scripts_namespace_unique_roots"],
        "scripts_namespace_allowed_runtime_roots": child["scripts_namespace_allowed_runtime_roots"],
        "scripts_namespace_duplicate_roots": child["scripts_namespace_duplicate_roots"],
        "source_only_probe": child["source_only_probe"],
        "app_actual_files_count": child["app_actual_files_count"],
        "scripts_actual_files_count": child["scripts_actual_files_count"],
        "removed_sys_path_entries": child["removed_sys_path_entries"],
        "child_pid": child["child_pid"],
        "parent_pid": child["parent_pid"],
        "child_rc": run["child_rc"],
        "child_duration_s": run["duration_s"],
        "timeout_s": run["timeout_s"],
        "child_result_file": str(run["child_result_file"]),
        "child_result_path_checked_inside_work_before_read": run["child_result_path_checked_inside_work_before_read"],
        "child_result_file_matches": run["persisted"] == child,
        "source_tree_sha256_before": run["source_tree_sha256_before"],
        "source_tree_sha256_after": run["source_tree_sha256_after"],
        "source_repair_sha256_before": run["source_repair_sha256_before"],
        "source_repair_sha256_after": run["source_repair_sha256_after"],
        "native_endpoint_snapshots_before": run["endpoint_snapshots_before"],
        "native_endpoint_snapshots_after": run["endpoint_snapshots_after"],
        "formal_access_violations": child["formal_access_violations"],
        "isolation_checks_all_true": all(entry["ok"] for entry in child["isolation_checks"]),
        "isolation_check_count": len(child["isolation_checks"]),
    }


def test_old_default_repair_mutation_really_writes_under_default_plan(
    database_paths: DatabasePathSet, duckdb_store: DuckDBStore, tmp_path: Path,
) -> None:
    """Task-195: old default (no --yes) really writes, but only inside an isolated child WORK.

    The old-default attack source is never exec'd/imported in this pytest process.
    The child runs a copied scratch project (app/scripts) with the single old-default
    mutation, real PathPolicy rooted at scratch/data, real temp DuckDB/SQLite, real
    lock/backup/transaction and a CNINFO-only mock; parent asserts observable child
    results, process separation and untouched source/parent/formal resources.
    Task-199: the child filter preserves the active runtime even when it lives inside
    the checkout, removes editable import hooks and source roots, and gates result_file
    inside work before reading it; native DB opens are covered only by bounded observed checks.
    """
    root = _assert_isolated_temp(database_paths)
    project = canonicalize_path(PROJECT_ROOT)
    tmp_root = canonicalize_path(tmp_path)
    assert tmp_root == root, f"pytest tmp_path must equal validated test root: {tmp_root} != {root}"
    formal_list = _child_forbidden_roots(project)
    assert formal_list and all(not _is_within(tmp_root, item) for item in formal_list)
    assert all(not _is_within(project, item) for item in formal_list)
    endpoints = _formal_db_endpoints(project)
    assert endpoints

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

    run = _run_isolated_child_target(
        tmp_path=tmp_path,
        work_name="task195-work",
        target_repo=project,
        source_repo=project,
        python_exe=sys.executable,
        forbidden=formal_list,
        endpoints=endpoints,
    )
    work_root = run["work_root"]
    scratch_project = run["scratch_project"]
    child = run["child"]
    persisted = run["persisted"]
    child_result_file = run["child_result_file"]
    child_stdout = run["child_stdout"]
    child_stderr = run["child_stderr"]
    child_duck = run["child_duck"]
    assert child_duck != database_paths.duckdb_path
    assert _is_within(child_result_file, work_root)
    assert str(child["result_file"]) == str(child_result_file)
    print(
        "TASK195_CHILD_EVIDENCE "
        + json.dumps(
            {
                "child_rc": run["child_rc"],
                "parent_pid": os.getpid(),
                "child_pid": child["child_pid"],
                "child_ppid": child["child_ppid"],
                "child_stdout": child_stdout,
                "child_stderr": child_stderr,
                "child_duration_s": run["duration_s"],
                "timeout_s": run["timeout_s"],
                "work_root": str(work_root),
                "scratch_project": str(scratch_project),
                "duckdb_path": child["duckdb_path"],
                "sqlite_path": child["sqlite_path"],
                "backup_dir": child["backup_dir"],
                "child_result_file": str(child_result_file),
                "child_result_path_checked_inside_work_before_read": run["child_result_path_checked_inside_work_before_read"],
                "child_result_file_matches": persisted == child,
                "source_repair_sha256_before": run["source_repair_sha256_before"],
                "source_repair_sha256_after": run["source_repair_sha256_after"],
                "source_tree_sha256_before": run["source_tree_sha256_before"],
                "source_tree_sha256_after": run["source_tree_sha256_after"],
                "native_endpoint_snapshots_before": run["endpoint_snapshots_before"],
                "native_endpoint_snapshots_after": run["endpoint_snapshots_after"],
                "native_open_caveat": _NATIVE_OPEN_CAVEAT,
                "runtime_inside_target_repo": child["runtime_inside_target_repo"],
                "runtime_entries_total": child["runtime_entries_total"],
                "runtime_entries_preserved": child["runtime_entries_preserved"],
                "pandas_file": child["pandas_file"],
                "pandas_version": child["pandas_version"],
                "pandas_inside_runtime": child["pandas_inside_runtime"],
                "legacy_filter_would_drop_runtime": child["legacy_filter_would_drop_runtime"],
                "editable_import_hooks_removed": child["editable_import_hooks_removed"],
                "scripts_namespace_unique_roots": child["scripts_namespace_unique_roots"],
                "scripts_namespace_allowed_runtime_roots": child["scripts_namespace_allowed_runtime_roots"],
                "source_only_probe": child["source_only_probe"],
                "isolation_checks": child["isolation_checks"],
                "formal_access_violations": child["formal_access_violations"],
            },
            ensure_ascii=False,
        )
    )

    _assert_isolated_write_outcome(run)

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


def test_isolated_child_portability_canonical_runtime_and_source_root_targets(
    database_paths: DatabasePathSet, duckdb_store: DuckDBStore, tmp_path: Path,
) -> None:
    """Task-199: two isolated-child targets — canonical runtime-in-repo and source-root-only.

    Target 1 uses the real repo root that physically owns the active resolved runtime
    prefix (main checkout in a linked worktree; PROJECT_ROOT in a fresh clone). The old
    task-195 filter resolved every sys.path entry under that root and dropped the venv,
    so `import pandas` failed; the new filter must preserve active runtime paths while
    removing source roots and editable hooks, import pandas from the runtime via __file__,
    and keep app/scripts modules on the fresh scratch copy.
    Target 2 copies app/scripts/_pytest_policy.py into a temp source-root repo while the
    active runtime lives outside it; it proves source-root removal, no source-only module
    fallback, and bounded scripts namespace roots without treating runtime as repo source.
    """
    root = _assert_isolated_temp(database_paths)
    project = canonicalize_path(PROJECT_ROOT)
    tmp_root = canonicalize_path(tmp_path)
    assert tmp_root == root, f"pytest tmp_path must equal validated test root: {tmp_root} != {root}"
    canonical_repo, canonical_python = _canonical_runtime_repo()
    assert (canonical_repo / "app" / "__init__.py").is_file() and (
        canonical_repo / "scripts" / "repair_dividend_announcement_dates.py"
    ).is_file(), f"canonical runtime-owner repo root must contain checkout sources: {canonical_repo}"
    assert canonicalize_path(sys.prefix) == canonicalize_path(canonical_repo / ".venv") or _is_within(
        canonicalize_path(sys.prefix), canonical_repo
    )

    _seed_dividends(duckdb_store, [("600008", "2024-06-30", None, 0.5)])
    parent_rows_before = _dividend_rows(duckdb_store)
    canary = tmp_path / "task199-parent-canary.txt"
    canary.write_text("parent-only\n", encoding="ascii")
    canary_hash = hashlib.sha256(canary.read_bytes()).hexdigest()
    repo_planning = project / ".planning"
    repo_backups_before = (
        {path.name for path in repo_planning.glob("maintenance-backup-*")}
        if repo_planning.is_dir()
        else set()
    )

    target1_forbidden = _child_forbidden_roots(canonical_repo, project)
    target1_endpoints = _formal_db_endpoints(canonical_repo, project)
    assert target1_endpoints
    run_canonical = _run_isolated_child_target(
        tmp_path=tmp_path,
        work_name="task199-canonical-work",
        target_repo=canonical_repo,
        source_repo=project,
        python_exe=str(canonical_python) if canonical_python is not None else sys.executable,
        forbidden=target1_forbidden,
        endpoints=target1_endpoints,
    )
    child_canonical = run_canonical["child"]
    _assert_isolated_write_outcome(run_canonical)
    assert child_canonical["target_repo_has_source_layout"] is True
    assert child_canonical["runtime_inside_target_repo"] is True
    assert child_canonical["runtime_inside_any_source_repo"] is True
    assert child_canonical["runtime_entries_total"] > 0
    assert child_canonical["runtime_entries_preserved"] == child_canonical["runtime_entries_total"]
    assert child_canonical["legacy_filter_would_drop_runtime"] is True, (
        "prior task-195 filter must reject root runtime for this target (regression witness)"
    )
    assert child_canonical["legacy_filter_would_drop_pandas_entry"] is True
    assert child_canonical["pandas_inside_runtime"] is True
    assert child_canonical["pandas_version"]
    pandas_path = canonicalize_path(child_canonical["pandas_file"])
    assert pandas_path.is_file(), f"pandas __file__ must exist: {pandas_path}"
    assert any(_is_within(pandas_path, Path(rt)) for rt in child_canonical["runtime_roots"]), (
        pandas_path, child_canonical["runtime_roots"]
    )
    active_sites = [canonicalize_path(item) for item in child_canonical["active_site_packages"]]
    assert active_sites and any(_is_within(site, canonical_repo) for site in active_sites), active_sites
    assert all(any(_is_within(site, Path(rt)) for rt in child_canonical["runtime_roots"]) for site in active_sites), active_sites
    removed = child_canonical["editable_import_hooks_removed"]
    if any("editable" in name for name in removed["finders_before"]):
        assert removed["removed_finders"], "editable finder must be removed from child meta_path"
    assert all("editable" not in name for name in child_canonical["meta_path_after"])
    assert all(not item["spec_found"] for item in child_canonical["source_only_probe"].values())
    assert child_canonical["source_only_probe"]
    scratch_scripts = canonicalize_path(run_canonical["scratch_project"] / "scripts")
    unique_script_roots = [canonicalize_path(item) for item in child_canonical["scripts_namespace_unique_roots"]]
    allowed_script_roots = [canonicalize_path(item) for item in child_canonical["scripts_namespace_allowed_runtime_roots"]]
    assert unique_script_roots and unique_script_roots[0] == scratch_scripts and scratch_scripts in unique_script_roots
    assert all(root_item == scratch_scripts or root_item in allowed_script_roots for root_item in unique_script_roots)
    assert all(
        root_item.name == "scripts" and any(_is_within(root_item, Path(rt)) for rt in child_canonical["runtime_roots"])
        for root_item in allowed_script_roots
    ), allowed_script_roots
    assert all(
        canonicalize_path(item) == scratch_scripts
        for item in child_canonical["scripts_namespace_duplicate_roots"]
    )
    assert child_canonical["formal_access_violations"] == []

    temp_repo = canonicalize_path(tmp_path / "task199-source-repo")
    assert not temp_repo.exists()
    temp_repo.mkdir()
    for package in ("app", "scripts"):
        shutil.copytree(
            project / package,
            temp_repo / package,
            ignore=_source_copy_ignore,
        )
    for probe_file in ("_pytest_policy.py", "conftest.py"):
        if (project / probe_file).is_file():
            shutil.copy2(project / probe_file, temp_repo / probe_file)
    target2_forbidden = _child_forbidden_roots(temp_repo, project)
    target2_endpoints = _formal_db_endpoints(temp_repo, project)
    run_source_root = _run_isolated_child_target(
        tmp_path=tmp_path,
        work_name="task199-source-root-work",
        target_repo=temp_repo,
        source_repo=project,
        python_exe=sys.executable,
        forbidden=target2_forbidden,
        endpoints=target2_endpoints,
    )
    child_source = run_source_root["child"]
    _assert_isolated_write_outcome(run_source_root)
    assert child_source["target_repo_has_source_layout"] is True
    assert child_source["runtime_inside_target_repo"] is False
    assert child_source["runtime_entries_total"] > 0
    assert child_source["runtime_entries_preserved"] == child_source["runtime_entries_total"]
    assert child_source["legacy_filter_would_drop_runtime"] is False
    assert child_source["pandas_inside_runtime"] is True
    assert canonicalize_path(child_source["pandas_file"]).is_file()
    assert all(not item["spec_found"] for item in child_source["source_only_probe"].values())
    assert any(
        item["source_module"].endswith("_pytest_policy.py")
        for item in child_source["source_only_probe"].values()
    ), child_source["source_only_probe"]
    assert child_source["scripts_namespace_unique_roots"][0] and all(
        canonicalize_path(item) == canonicalize_path(run_source_root["scratch_project"] / "scripts")
        for item in child_source["scripts_namespace_duplicate_roots"]
    )
    assert child_source["formal_access_violations"] == []

    assert run_canonical["source_tree_sha256_before"] == run_canonical["source_tree_sha256_after"]
    assert run_source_root["source_tree_sha256_before"] == run_source_root["source_tree_sha256_after"]
    assert run_canonical["source_tree_sha256_before"] == run_source_root["source_tree_sha256_before"]

    print(
        "TASK199_PORTABILITY_EVIDENCE "
        + json.dumps(
            {
                "native_open_caveat": _NATIVE_OPEN_CAVEAT,
                "audit_scope": "python_audit_hook_only",
                "canonical_repo": str(canonical_repo),
                "canonical_python": str(canonical_python) if canonical_python is not None else sys.executable,
                "targets": [_portability_evidence(run_canonical), _portability_evidence(run_source_root)],
                "parent_db_rows_unchanged": _dividend_rows(duckdb_store) == parent_rows_before,
                "parent_canary_sha256": canary_hash,
                "repo_backups_unchanged": True,
            },
            ensure_ascii=False,
        ),
    )

    for run_item in (run_canonical, run_source_root):
        leaked = sorted(
            name
            for name, module in sys.modules.items()
            if getattr(module, "__file__", None) and _is_within(Path(module.__file__), run_item["work_root"])
        )
        assert leaked == [], f"mutant/child modules must not load into pytest process: {leaked}"
        assert run_item["child_duck"] != database_paths.duckdb_path
        assert _is_within(run_item["child_result_file"], run_item["work_root"])
        assert run_item["child_result_path_checked_inside_work_before_read"] is True
        assert run_item["persisted"] == run_item["child"]
        assert run_item["child"]["child_pid"] != os.getpid()
        assert run_item["source_repair_sha256_before"] == run_item["source_repair_sha256_after"]
        assert run_item["endpoint_snapshots_before"] == run_item["endpoint_snapshots_after"]
    assert "test_dividend_guard_old_default_mutant" not in sys.modules
    repo_repair_module = sys.modules["scripts.repair_dividend_announcement_dates"]
    assert repo_repair_module is repair_mod
    assert _is_within(Path(repo_repair_module.__file__), project)
    assert not any(_is_within(Path(module.__file__), tmp_path) for module in sys.modules.values() if getattr(module, "__file__", None))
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