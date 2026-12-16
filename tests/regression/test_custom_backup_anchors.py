"""自定义 COPY 备份根锚点与唯一目录回归（task-232，2026-12-16）。

覆盖**实际调用方**而不是只测共享 helper：
- scripts/repair_star_volume_rows.py：固定 <project>/.planning 根 junction 在
  COPY/UPDATE/拿锁前失败；合法根同秒连续两次各得唯一目录，旧快照字节不变。
- scripts/compute_stock_beta.py：默认根 junction 与 --backup-dir 越界/.. /
  sibling-prefix / 已存在 file 均在锁与 COPY 前 exit 2；用户显式目录首份落到
  精确目录，后续同秒备份落到唯一子目录且旧 parquet 字节不变。
- scripts/repair_star_volume_x100.py：--yes 写路径非法根在锁/COPY 前返回 2；
  --backup-root 下旧目录不覆盖、碰撞换后缀且实际路径被日志/返回值披露；
  --restore 只读来源可以在可信根之外（不被误当写靶），写前 guard 快照只落到
  可信根，不在用户外部父目录写文件。
- scripts/import_csmar_deducted_profit.py：固定 .planning 根 junction 在锁/COPY
  前 exit 2；同秒两次备份各得唯一 cohort，旧三表快照保持字节不变。
- 全部只操作 pytest 临时 DuckDB 根（database_paths fixture 校验 TEST/临时），
  不读正式库、不发 HTTP。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from app.core.storage.path_policy import DatabasePathSet, VdEnv, canonicalize_path
from scripts import compute_stock_beta as beta
from scripts import import_csmar_deducted_profit as deducted
from scripts import repair_star_volume_rows as star_rows
from scripts import repair_star_volume_x100 as x100

_UPDATE_LOCK = ".value-dashboard.update.lock"
_DUCK_LOCK = ".duckdb.write.lock"


def _make_directory_link(link: Path, target: Path) -> None:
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


def _assert_isolated(paths: DatabasePathSet) -> Path:
    assert paths.env is VdEnv.TEST
    root = canonicalize_path(paths.run_root)
    assert root == canonicalize_path(paths.duckdb_path.parent)
    assert root.is_dir()
    repo = canonicalize_path(Path(__file__).resolve().parents[2])
    assert root != repo and repo not in root.parents
    return root


def _locks(paths: DatabasePathSet) -> tuple[Path, Path]:
    return paths.duckdb_path.parent / _UPDATE_LOCK, paths.duckdb_path.parent / _DUCK_LOCK


def _table_count(duck, table: str) -> int:
    with duck.read_connection() as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _freeze_datetime(monkeypatch: pytest.MonkeyPatch, module, moment: datetime) -> None:
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return cls(moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second)

    monkeypatch.setattr(module, "datetime", _FixedDateTime)


# ─── repair_star_volume_rows.py ───────────────────────────────────────


_STAR_RAW = (
    ("688111", "2026-07-31", 9.5, 10.5, 9.4, 10.0, 100_000_000.0, 10_000_000.0, 3.21),
)
_STAR_QFQ = (
    ("688111", "2026-07-31", 9.4, 10.4, 9.3, 9.9, 100_000_000.0, 9_900_000.0, 3.20),
)


def _seed_star_rows(duck) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO price_daily_raw (stock_code, trade_date, open, high, low, close, "
            "volume, turnover, turnover_rate) VALUES (?, CAST(? AS DATE), ?, ?, ?, ?, ?, ?, ?)",
            _STAR_RAW,
        )
        conn.executemany(
            "INSERT INTO price_daily_qfq (stock_code, trade_date, open, high, low, close, "
            "volume, turnover, turnover_rate) VALUES (?, CAST(? AS DATE), ?, ?, ?, ?, ?, ?, ?)",
            _STAR_QFQ,
        )


@pytest.mark.parametrize("kind", ["data", "outside"])
def test_star_rows_rejects_planning_junction_before_lock_or_copy(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    _assert_isolated(database_paths)
    _seed_star_rows(duckdb_store)
    before = _table_count(duckdb_store, "price_daily_raw")
    project = tmp_path / "project"
    project.mkdir()
    data = project / "data"
    data.mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-star-outside"
    outside.mkdir()
    target = data if kind == "data" else outside
    sentinel = target / "valuable-local-scratch.bin"
    sentinel.write_bytes(b"valuable")
    planning = project / ".planning"
    _make_directory_link(planning, target)
    calls: list[str] = []
    try:
        monkeypatch.setattr(star_rows, "PROJECT_ROOT", project)
        monkeypatch.setattr(star_rows, "require_formal_maintenance_paths", lambda: database_paths)

        def forbidden(*_args, **_kwargs):
            calls.append("lock")
            raise AssertionError("unsafe backup root must fail before taking the write lock")

        monkeypatch.setattr(star_rows, "exclusive_update", forbidden)
        monkeypatch.setattr(sys, "argv", ["repair_star_volume_rows.py", "--yes"])
        caplog.set_level("ERROR", logger=star_rows.__name__)
        with pytest.raises(SystemExit) as excinfo:
            star_rows.main()
        assert excinfo.value.code == 2
        assert calls == []
        assert sentinel.read_bytes() == b"valuable"
        assert sorted(p.name for p in target.iterdir()) == ["valuable-local-scratch.bin"]
        assert _table_count(duckdb_store, "price_daily_raw") == before
        assert not any(path.exists() for path in _locks(database_paths))
        messages = [record.getMessage() for record in caplog.records]
        assert any("备份路径校验失败" in message for message in messages), messages
        assert not any("[BACKUP]" in message for message in messages)
    finally:
        _remove_directory_link(planning)
        shutil.rmtree(outside, ignore_errors=True)


def test_star_rows_same_clock_consecutive_backups_are_unique_and_keep_old(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated(database_paths)
    _seed_star_rows(duckdb_store)
    project = tmp_path / "project"
    planning = project / ".planning"
    planning.mkdir(parents=True)
    _freeze_datetime(monkeypatch, star_rows, datetime(2026, 12, 16, 1, 2, 3))
    stem = "maintenance-backup-star-volume-rows-20261216_010203"
    old_dir = planning / stem
    old_dir.mkdir()
    old_file = old_dir / "old.json"
    old_file.write_text("OLD-COHORT", encoding="utf-8")

    monkeypatch.setattr(star_rows, "PROJECT_ROOT", project)
    monkeypatch.setattr(star_rows, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(sys, "argv", ["repair_star_volume_rows.py", "--yes"])
    caplog.set_level("INFO", logger=star_rows.__name__)

    star_rows.main()
    star_rows.main()

    assert old_file.read_text(encoding="utf-8") == "OLD-COHORT"
    new_dirs = sorted(p.name for p in planning.iterdir() if p.is_dir())
    assert new_dirs == [stem, stem + "-1", stem + "-2"], new_dirs
    for name in (stem + "-1", stem + "-2"):
        directory = planning / name
        assert sorted(p.name for p in directory.iterdir()) == [
            "price_daily_qfq.parquet",
            "price_daily_raw.parquet",
        ]
    backup_lines = [
        message for message in (r.getMessage() for r in caplog.records)
        if message.startswith("[BACKUP]")
    ]
    assert len(backup_lines) == 2
    assert str(planning / (stem + "-1")) in backup_lines[0]
    assert str(planning / (stem + "-2")) in backup_lines[1]
    assert not any(path.exists() for path in _locks(database_paths))


# ─── compute_stock_beta.py ────────────────────────────────────────────


def _seed_beta_inputs(duck) -> None:
    with duck.write_connection() as conn:
        conn.execute(
            "INSERT INTO price_daily_qfq (stock_code, trade_date, close) "
            "SELECT printf('%06d', i), cal.trade_date, "
            "10 + (i % 7) * 0.1 + 0.5 * sin((i + 3) * 0.7 + CAST(day(cal.trade_date) AS DOUBLE) * 0.13) "
            "FROM range(300) AS t(i) CROSS JOIN ("
            "SELECT generate_series AS trade_date FROM generate_series("
            "DATE '2025-01-01', DATE '2025-12-31', INTERVAL '1 day') "
            "WHERE EXTRACT(ISODOW FROM generate_series) < 6) AS cal"
        )
        conn.execute(
            "INSERT INTO indicator_snapshot (stock_code, report_date, total_market_cap) "
            "SELECT printf('%06d', i), DATE '2025-09-30', 1e10 + i FROM range(300) AS t(i)"
        )


_BETA_ARGV = ["--benchmark", "ew", "--windows", "250", "--codes", "000000", "--json"]


def test_beta_rejects_unsafe_backup_targets_before_lock_or_copy(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated(database_paths)
    _seed_beta_inputs(duckdb_store)
    before = _table_count(duckdb_store, "stock_beta")
    project = tmp_path / "project"
    project.mkdir()
    data = project / "data"
    data.mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-beta-outside"
    outside.mkdir()
    sentinel = outside / "valuable.bin"
    sentinel.write_bytes(b"keep")
    junction = project / ".planning"
    _make_directory_link(junction, outside)
    evil = tmp_path.parent / f"{tmp_path.name}-beta-evil"
    evil.mkdir()
    existing_file = tmp_path / "beta-existing-file"
    existing_file.write_text("not-a-dir", encoding="utf-8")
    lock_calls: list[str] = []

    def forbidden(*_args, **_kwargs):
        lock_calls.append("lock")
        raise AssertionError("unsafe backup target must fail before exclusive_update")

    monkeypatch.setattr(beta, "PROJECT_ROOT", project)
    monkeypatch.setattr(beta, "exclusive_update", forbidden)
    try:
        for raw in (
            None,  # default project/.planning is a junction
            str(evil),  # sibling-prefix escape of the trusted run_root anchor
            str(tmp_path / "custom" / ".." / "custom" / "nested"),  # ..
            str(existing_file),  # existing non-directory target
        ):
            argv = ["--yes", "--db", str(database_paths.duckdb_path), *_BETA_ARGV]
            if raw is not None:
                argv += ["--backup-dir", raw]
            assert beta.main(argv) == 2, raw
            out = capsys.readouterr()
            assert "[ABORT]" in out.err and "校验失败" in out.err, (raw, out.err)
            assert "backup_path" not in out.out
        assert lock_calls == []
        assert sentinel.read_bytes() == b"keep"
        assert sorted(p.name for p in outside.iterdir()) == ["valuable.bin"]
        assert sorted(p.name for p in evil.iterdir()) == []
        assert _table_count(duckdb_store, "stock_beta") == before
        assert not any(path.exists() for path in _locks(database_paths))
    finally:
        _remove_directory_link(junction)
        shutil.rmtree(outside, ignore_errors=True)
        shutil.rmtree(evil, ignore_errors=True)


def test_beta_explicit_backup_dir_keeps_old_parquet_and_returns_unique_subset(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_isolated(database_paths)
    _seed_beta_inputs(duckdb_store)
    _freeze_datetime(monkeypatch, beta, datetime(2026, 12, 16, 1, 2, 3))
    custom = tmp_path / "custom-beta-backup"
    argv = ["--yes", "--db", str(database_paths.duckdb_path), *_BETA_ARGV, "--backup-dir", str(custom)]

    assert beta.main(argv) == 0
    first = json.loads(capsys.readouterr().out)
    first_path = Path(first["summary"]["backup_path"])
    assert first_path == custom / "stock_beta.parquet"
    first_bytes = first_path.read_bytes()

    assert beta.main(argv) == 0
    second = json.loads(capsys.readouterr().out)
    second_dir = Path(second["summary"]["backup_path"]).parent
    assert second_dir == custom / "maintenance-backup-stock-beta-20261216_010203"
    assert second_dir.is_dir()
    assert first_path.read_bytes() == first_bytes, "连续备份不得覆盖旧 parquet"
    assert not any(path.exists() for path in _locks(database_paths))
    conn = duckdb.connect()
    try:
        rows = conn.execute(
            "SELECT COUNT(*) FROM read_parquet(?)", [second["summary"]["backup_path"]]
        ).fetchone()[0]
    finally:
        conn.close()
    assert int(rows) == _table_count(duckdb_store, "stock_beta")


# ─── repair_star_volume_x100.py ───────────────────────────────────────


@pytest.fixture
def x100_env(
    monkeypatch: pytest.MonkeyPatch, database_paths: DatabasePathSet
) -> DatabasePathSet:
    _assert_isolated(database_paths)
    monkeypatch.setenv("VD_ENV", "test")
    monkeypatch.setenv("VD_DUCKDB_PATH", str(database_paths.duckdb_path))
    monkeypatch.setenv("VD_SQLITE_PATH", str(database_paths.sqlite_path))
    monkeypatch.setenv("VD_TEST_RUN_ROOT", str(database_paths.run_root))
    return database_paths


def _seed_x100(duck) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO price_daily_raw (stock_code, trade_date, open, close, volume) "
            "VALUES (?, CAST(? AS DATE), 1.0, 1.0, ?)",
            [("688111", "2026-07-30", 12_675_928.0), ("688111", "2026-07-31", 2_873_692_500.0)],
        )
        conn.execute(
            "INSERT INTO price_daily_qfq (stock_code, trade_date, open, close, volume) "
            "SELECT stock_code, trade_date, open, close, volume FROM price_daily_raw"
        )


def _x100_volumes(duck) -> dict[tuple[str, str], float]:
    with duck.read_connection() as conn:
        return {
            (str(code), str(day)): float(volume)
            for code, day, volume in conn.execute(
                "SELECT stock_code, CAST(trade_date AS VARCHAR), volume FROM price_daily_raw"
            ).fetchall()
        }


@pytest.mark.parametrize("kind", ["data", "outside"])
def test_x100_apply_rejects_planning_junction_only_after_truly_yes(
    monkeypatch: pytest.MonkeyPatch,
    x100_env: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    _assert_isolated(x100_env)
    _seed_x100(duckdb_store)
    before = _x100_volumes(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    data = project / "data"
    data.mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-x100-outside"
    outside.mkdir()
    target = data if kind == "data" else outside
    sentinel = target / "valuable.bin"
    sentinel.write_bytes(b"keep")
    planning = project / ".planning"
    _make_directory_link(planning, target)
    lock_calls: list[str] = []

    def forbidden(*_args, **_kwargs):
        lock_calls.append("lock")
        raise AssertionError("unsafe backup root must fail before exclusive_update")

    monkeypatch.setattr(x100, "PROJECT_ROOT", project)
    monkeypatch.setattr(x100, "exclusive_update", forbidden)
    caplog.set_level("INFO", logger="repair_star_volume_x100")
    try:
        # 只读 plan 不选 bad root、不拿锁、不写文件。
        assert x100.main([]) == 0
        assert lock_calls == []
        assert sentinel.read_bytes() == b"keep"
        assert sorted(p.name for p in target.iterdir()) == ["valuable.bin"]
        assert _x100_volumes(duckdb_store) == before

        # truly --yes：错误写目标在锁/COPY/UPDATE 前 preflight，返回 2。
        assert x100.main(["--yes"]) == 2
        assert lock_calls == []
        assert sentinel.read_bytes() == b"keep"
        assert sorted(p.name for p in target.iterdir()) == ["valuable.bin"]
        assert _x100_volumes(duckdb_store) == before
        assert not any(path.exists() for path in _locks(x100_env))
        messages = [record.getMessage() for record in caplog.records]
        assert any("备份路径校验失败" in message for message in messages), messages
    finally:
        _remove_directory_link(planning)
        shutil.rmtree(outside, ignore_errors=True)


def test_x100_apply_explicit_root_keeps_old_and_collision_uses_actual_unique_path(
    monkeypatch: pytest.MonkeyPatch,
    x100_env: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated(x100_env)
    _seed_x100(duckdb_store)
    _freeze_datetime(monkeypatch, x100, datetime(2026, 12, 16, 1, 2, 3))

    class _FakeUuid:
        def __init__(self, hex_value: str) -> None:
            self.hex = hex_value

    suffixes = iter(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
    monkeypatch.setattr(x100.uuid, "uuid4", lambda: _FakeUuid(next(suffixes)))
    root = tmp_path / "custom-star-root"
    root.mkdir()
    old = root / "maintenance-backup-star-volume-20261216_010203-aaaaaaaaaaaa"
    old.mkdir()
    old_file = old / "plan.json"
    old_file.write_text("OLD", encoding="utf-8")
    caplog.set_level("INFO", logger="repair_star_volume_x100")

    # .. 与可信锚点之外的目标在锁/写库前返回 2，旧值不变（当前仍有待修行）。
    before = _x100_volumes(duckdb_store)
    evil = tmp_path.parent / f"{tmp_path.name}-x100-evil"
    for raw in (str(root / ".." / "escape"), str(evil)):
        assert x100.main(["--backup-root", raw, "--yes"]) == 2
        assert _x100_volumes(duckdb_store) == before
    assert not evil.exists()

    assert x100.main(["--backup-root", str(root), "--yes"]) == 0
    actual = root / "maintenance-backup-star-volume-20261216_010203-bbbbbbbbbbbb"
    assert actual.is_dir()
    assert old_file.read_text(encoding="utf-8") == "OLD"
    assert (actual / "price_daily_raw.parquet").is_file()
    assert (actual / "price_daily_qfq.parquet").is_file()
    assert _x100_volumes(duckdb_store)[("688111", "2026-07-31")] == pytest.approx(28_736_925.0)
    messages = [record.getMessage() for record in caplog.records]
    assert any(str(actual) in message for message in messages), messages


def test_x100_cli_rejects_formal_data_root_and_descendant_before_lock(
    monkeypatch: pytest.MonkeyPatch,
    x100_env: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """真实 CLI --backup-root 指向 scratch project/data 及其后代：exit 2、零新建、零写库。"""
    _assert_isolated(x100_env)
    _seed_x100(duckdb_store)
    before = _x100_volumes(duckdb_store)
    project = tmp_path / "project"
    data = project / "data"
    nested = data / "nested"
    nested.mkdir(parents=True)
    sentinel = data / "valuable.bin"
    sentinel.write_bytes(b"keep")
    sentinel_hash = hashlib.sha256(sentinel.read_bytes()).hexdigest()
    data_entries = sorted(str(path.relative_to(data)) for path in data.rglob("*"))
    lock_calls: list[str] = []

    def forbidden(*_args, **_kwargs):
        lock_calls.append("lock")
        raise AssertionError("unsafe backup root must fail before exclusive_update")

    monkeypatch.setattr(x100, "PROJECT_ROOT", project)
    monkeypatch.setattr(x100, "exclusive_update", forbidden)
    caplog.set_level("ERROR", logger="repair_star_volume_x100")
    for raw in (data, nested):
        assert x100.main(["--backup-root", str(raw), "--yes"]) == 2, raw
    assert lock_calls == []
    assert _x100_volumes(duckdb_store) == before
    assert hashlib.sha256(sentinel.read_bytes()).hexdigest() == sentinel_hash
    assert sorted(str(path.relative_to(data)) for path in data.rglob("*")) == data_entries
    assert not (project / ".planning").exists()
    assert not any(project.rglob("maintenance-backup-star-volume-*"))
    assert not any(path.exists() for path in _locks(x100_env))
    messages = [record.getMessage() for record in caplog.records]
    assert sum("备份路径校验失败" in message for message in messages) == 2, messages


def test_x100_default_backup_root_stays_project_planning(
    monkeypatch: pytest.MonkeyPatch,
    x100_env: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """默认根保持 <project>/.planning：dry-run 打印真实路径，--yes 经真实 TEST paths 落盘。"""
    _assert_isolated(x100_env)
    _seed_x100(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(x100, "PROJECT_ROOT", project)
    assert x100._parse_args([]).backup_root is None
    assert x100._parse_args(["--yes"]).backup_root is None
    explicit = tmp_path.parent / f"{tmp_path.name}-explicit-root"
    assert x100._parse_args(["--backup-root", str(explicit)]).backup_root == str(explicit)
    before = _x100_volumes(duckdb_store)
    planning = project / ".planning"
    caplog.set_level("INFO", logger="repair_star_volume_x100")

    assert x100.main([]) == 0
    messages = [record.getMessage() for record in caplog.records]
    assert any(str(planning) in message for message in messages), messages
    assert not any("None" in message for message in messages), messages
    assert not planning.exists()
    assert _x100_volumes(duckdb_store) == before
    assert not any(path.exists() for path in _locks(x100_env))

    caplog.clear()
    assert x100.main(["--yes"]) == 0
    backups = sorted(planning.glob("maintenance-backup-star-volume-*"))
    assert len(backups) == 1 and backups[0].is_dir()
    messages = [record.getMessage() for record in caplog.records]
    assert any(str(backups[0]) in message for message in messages), messages
    assert _x100_volumes(duckdb_store)[("688111", "2026-07-31")] == pytest.approx(28_736_925.0)
    assert not any(path.exists() for path in _locks(x100_env))


def _write_x100_backup(directory: Path, rows: list[tuple[str, str, float]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect()
    try:
        conn.execute(
            "CREATE TABLE backup_rows (stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
        )
        conn.executemany("INSERT INTO backup_rows VALUES (?, CAST(? AS DATE), ?)", rows)
        for table in x100.TABLES:
            conn.execute(
                "COPY backup_rows TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
                [str(directory / f"{table}.parquet")],
            )
    finally:
        conn.close()
    grouped: dict[str, list[str]] = {}
    for code, day, _volume in rows:
        grouped.setdefault(code, []).append(day)
    items = [
        {"stock_code": code, "boundary": min(days), "rows": len(days),
         "reason": "manual-test", "guarded_rows": 0}
        for code, days in sorted(grouped.items())
    ]
    table_plan = {"stock_count": len(items), "row_count": len(rows),
                  "guarded_rows": 0, "items": items, "skipped": []}
    (directory / "plan.json").write_text(
        json.dumps(
            {"generated_at": "2026-12-13T00:00:00", "env": "test", "options": {},
             "tables": {table: table_plan for table in x100.TABLES}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return directory


def test_x100_restore_reads_external_source_and_writes_guard_only_to_trusted_root(
    monkeypatch: pytest.MonkeyPatch,
    x100_env: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
) -> None:
    _assert_isolated(x100_env)
    rows = [("688111", "2026-07-31", 1_000.0), ("688111", "2026-08-03", 2_000.0)]
    with duckdb_store.write_connection() as conn:
        conn.executemany(
            "INSERT INTO price_daily_raw (stock_code, trade_date, open, close, volume) "
            "VALUES (?, CAST(? AS DATE), 1.0, 1.0, ?)",
            [("688111", "2026-07-31", 10_000.0), ("688111", "2026-08-03", 20_000.0)],
        )
        conn.execute(
            "INSERT INTO price_daily_qfq (stock_code, trade_date, open, close, volume) "
            "SELECT stock_code, trade_date, open, close, volume FROM price_daily_raw"
        )
    external = tmp_path.parent / f"{tmp_path.name}-external-snapshot"
    project = tmp_path / "project"
    project.mkdir()
    try:
        directory = _write_x100_backup(external, rows)
        original = {
            path.name: path.read_bytes() for path in directory.iterdir()
        }
        monkeypatch.setattr(x100, "PROJECT_ROOT", project)

        assert x100.main(["--restore", str(directory), "--yes"]) == 0

        # 只读来源未被改写、未被当成写靶；guard 只落到可信根 <project>/.planning。
        assert {path.name: path.read_bytes() for path in directory.iterdir()} == original
        guards = sorted((project / ".planning").rglob("*.before-restore.parquet"))
        assert len(guards) == 2, guards
        assert all(path.parent.parent == project / ".planning" for path in guards)
        restored = _x100_volumes(duckdb_store)
        assert restored[("688111", "2026-07-31")] == pytest.approx(1_000.0)
        assert restored[("688111", "2026-08-03")] == pytest.approx(2_000.0)
        assert not any(path.exists() for path in _locks(x100_env))
    finally:
        shutil.rmtree(external, ignore_errors=True)


# ─── import_csmar_deducted_profit.py ──────────────────────────────────


def _seed_csmar_targets(duck, codes: tuple[str, ...] = ("600001",)) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO income_statement (stock_code, report_date, report_type, "
            "deducted_net_profit) VALUES (?, CAST(? AS DATE), 'annual', NULL)",
            [(code, "2024-12-31") for code in codes],
        )


def _mock_csmar_source(monkeypatch: pytest.MonkeyPatch, codes: tuple[str, ...]) -> None:
    def fake_load(_source_dir: Path) -> pd.DataFrame:
        return pd.DataFrame({
            "stock_code": list(codes),
            "report_date": [date(2024, 12, 31)] * len(codes),
            "F020102": [11.5] * len(codes),
        })

    monkeypatch.setattr(deducted, "_load_fi_t2", fake_load)


def test_csmar_deducted_profit_rejects_planning_junction_before_lock_or_copy(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated(database_paths)
    _seed_csmar_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-csmar-outside"
    outside.mkdir()
    sentinel = outside / "valuable.bin"
    sentinel.write_bytes(b"keep")
    planning = project / ".planning"
    _make_directory_link(planning, outside)
    lock_calls: list[str] = []

    def forbidden(*_args, **_kwargs):
        lock_calls.append("lock")
        raise AssertionError("unsafe backup root must fail before exclusive_update")

    monkeypatch.setattr(deducted, "PROJECT_ROOT", project)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "exclusive_update", forbidden)
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda _path: False)
    _mock_csmar_source(monkeypatch, ("600001",))
    caplog.set_level("ERROR", logger=deducted.__name__)
    try:
        assert deducted.main(["--source", str(tmp_path), "--yes"]) == 2
        assert lock_calls == []
        assert sentinel.read_bytes() == b"keep"
        assert sorted(p.name for p in outside.iterdir()) == ["valuable.bin"]
        with duckdb_store.read_connection() as conn:
            assert conn.execute(
                "SELECT deducted_net_profit FROM income_statement WHERE stock_code='600001'"
            ).fetchone()[0] is None
        assert not any(path.exists() for path in _locks(database_paths))
        messages = [record.getMessage() for record in caplog.records]
        assert any("备份路径校验失败" in message for message in messages), messages
        assert not any("[BACKUP]" in message for message in messages)
    finally:
        _remove_directory_link(planning)
        shutil.rmtree(outside, ignore_errors=True)


def test_csmar_deducted_profit_same_clock_backups_are_unique_and_keep_old(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated(database_paths)
    _seed_csmar_targets(duckdb_store, ("600001", "600002"))
    project = tmp_path / "project"
    planning = project / ".planning"
    planning.mkdir(parents=True)
    _freeze_datetime(monkeypatch, deducted, datetime(2026, 12, 16, 1, 2, 3))
    monkeypatch.setattr(deducted, "PROJECT_ROOT", project)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda _path: False)
    caplog.set_level("INFO", logger=deducted.__name__)

    _mock_csmar_source(monkeypatch, ("600001",))
    first_record = len(caplog.records)
    assert deducted.main(["--source", str(tmp_path), "--yes"]) == 1
    evidence_dir = planning / deducted.EVIDENCE_RELATIVE_DIR.relative_to(".planning")
    first_report_path = evidence_dir / f"{deducted.EVIDENCE_FILENAME_PREFIX}20261216_010203.json"
    first_report = json.loads(first_report_path.read_text(encoding="utf-8"))
    assert first_report["status"] == "partial_publication"
    assert first_report["rows_written"] == first_report["candidate_rows"] == 1
    assert first_report["unmatched_target_rows"] == 1
    assert first_report["data_committed"] is True
    assert first_report["evidence_written"] is True
    first_report_bytes = first_report_path.read_bytes()
    assert not any("下一步" in record.getMessage() for record in caplog.records[first_record:])
    stem = "maintenance-backup-csmar-deducted-profit-20261216_010203"
    first_dir = planning / stem
    first_parquet = first_dir / "income_statement.parquet"
    assert first_parquet.is_file()
    first_bytes = first_parquet.read_bytes()
    assert sorted(p.name for p in first_dir.iterdir()) == [
        "fetch_batch.parquet", "income_statement.parquet", "source_audit.parquet"]

    _mock_csmar_source(monkeypatch, ("600002",))
    assert deducted.main(["--source", str(tmp_path), "--yes"]) == 0
    second_report_path = evidence_dir / f"{deducted.EVIDENCE_FILENAME_PREFIX}20261216_010203-1.json"
    second_report = json.loads(second_report_path.read_text(encoding="utf-8"))
    assert second_report["status"] == "completed"
    assert second_report["unmatched_target_rows"] == 0
    assert first_report_path.read_bytes() == first_report_bytes, "连续证据也不覆盖旧报告"
    second_dir = planning / (stem + "-1")
    assert sorted(p.name for p in second_dir.iterdir()) == [
        "fetch_batch.parquet", "income_statement.parquet", "source_audit.parquet"]
    assert first_parquet.read_bytes() == first_bytes, "连续备份不得覆盖旧快照"
    with duckdb_store.read_connection() as conn:
        values = dict(conn.execute(
            "SELECT stock_code, deducted_net_profit FROM income_statement ORDER BY stock_code"
        ).fetchall())
    assert values == {"600001": 11.5, "600002": 11.5}
    backup_lines = [
        message for message in (r.getMessage() for r in caplog.records)
        if message.startswith("[BACKUP]")
    ]
    assert len(backup_lines) == 2
    assert str(first_dir) in backup_lines[0]
    assert str(second_dir) in backup_lines[1]
    assert not any(path.exists() for path in _locks(database_paths))
