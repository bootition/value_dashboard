"""CSMAR 自动 evidence JSON 输出根/叶安全与 DB/文件后果分离回归（task-238，2026-12-16）。

覆盖**实际 CLI + 真实临时 DuckDB + 真实 junction**，而非只测共享 helper：
- `.planning` 根或 `2026-09-17-datapackage-research` / `evidence` 子目录为 junction→
  outside/data：在取锁、备份 COPY、目标 SQL 之前 rc=2；无 DB DML、无 JSON、
  outside/data 与 sentinel 字节保持不变、无锁、无备份 cohort、旧行值保持。
- 合法 plan：证据落 legacy exact path（`<project>/.planning/2026-09-17-datapackage-research/
  evidence/b1_deducted_profit_import_<stamp>.json`，位于可信锚点/run_root 内），
  保留 3 表 parquet backup、source/raw hash lineage、真实事务与可读 JSON 字段；
  JSON 内 `evidence_path` 与实际输出路径一致，`data_committed`/`evidence_written` 为真。
- 连续同秒两 batch：evidence 文件名唯一（stem / stem-1），旧文件字节不被覆盖。
- 提交前 evidence staging 失败：真实事务回滚全部目标行，旧行/旧 evidence sentinel 保留，
  rc=4 且日志明确 `data_committed=False evidence_written=False rolled_back=True`。
- 提交后 publish 失败：DB 已提交（目标行真实变化），rc=4 且日志明确
  `data_committed=True evidence_written=False rolled_back=False`，不报 completed/rollback。
- 单批 source value 不可解析：`partial_publication` 且 `rows_written` 为实际值，rc=1。
- dry-run / 空 plan：不创建 `.planning` 目录、guardfile、锁或证据。
- 共享叶语义：artifact resolver 允许既有普通 JSON 更新（overwrite=True），备份 resolver
  仍拒绝既有 file；artifact resolver 仍拒绝 data 根与链接父链。
"""
from __future__ import annotations

import contextvars
import errno
import json
import os
import shutil
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from app.core.storage.path_policy import (
    DatabasePathSet,
    PathIsolationError,
    VdEnv,
    canonicalize_path,
)
from scripts import _maintenance_safety as safety
from scripts import import_csmar_deducted_profit as deducted

_UPDATE_LOCK = ".value-dashboard.update.lock"
_DUCK_LOCK = ".duckdb.write.lock"
_STAMP = "20261216_030405"
_EVIDENCE_REL = Path(".planning") / "2026-09-17-datapackage-research" / "evidence"
_EVIDENCE_NAME = f"b1_deducted_profit_import_{_STAMP}.json"


def _assert_isolated(paths: DatabasePathSet) -> Path:
    """Assert the DuckDB root is a TEST temp root outside the repository before use."""
    assert paths.env is VdEnv.TEST
    root = canonicalize_path(paths.run_root)
    assert root == canonicalize_path(paths.duckdb_path.parent)
    assert root.is_dir()
    repo = canonicalize_path(Path(__file__).resolve().parents[2])
    assert root != repo and repo not in root.parents
    return root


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


def _lock_files(paths: DatabasePathSet) -> tuple[Path, Path]:
    return paths.duckdb_path.parent / _UPDATE_LOCK, paths.duckdb_path.parent / _DUCK_LOCK


def _freeze_datetime(monkeypatch: pytest.MonkeyPatch, module: Any, moment: datetime) -> None:
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return cls(moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second)

    monkeypatch.setattr(module, "datetime", _FixedDateTime)


def _seed_targets(duck: Any) -> None:
    with duck.write_connection() as conn:
        conn.executemany(
            "INSERT INTO income_statement (stock_code, report_date, report_type, "
            "deducted_net_profit) VALUES (?, ?, ?, ?)",
            [
                ("600001", date(2024, 12, 31), "annual", None),
                ("600002", date(2024, 12, 31), "annual", None),
                ("600003", date(2024, 12, 31), "annual", 7.0),
            ],
        )


def _deducted_rows(duck: Any) -> list[tuple[Any, ...]]:
    with duck.read_connection() as conn:
        return conn.execute(
            "SELECT stock_code, report_date, deducted_net_profit FROM income_statement "
            "ORDER BY stock_code"
        ).fetchall()


def _mock_source(monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, date, Any]]) -> None:
    frame = pd.DataFrame({
        "stock_code": [row[0] for row in rows],
        "report_date": [row[1] for row in rows],
        "F020102": [row[2] for row in rows],
    })
    monkeypatch.setattr(deducted, "_load_fi_t2", lambda source_dir: frame)


def _wire_rejecting_cli(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    project: Path,
) -> list[str]:
    lock_calls: list[str] = []

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        lock_calls.append("forbidden")
        raise AssertionError("path rejection must happen before lock/backup/apply/guard")

    monkeypatch.setattr(deducted, "PROJECT_ROOT", project)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda _path: False)
    monkeypatch.setattr(deducted, "exclusive_update", forbidden)
    monkeypatch.setattr(deducted, "_backup", forbidden)
    monkeypatch.setattr(deducted, "_apply", forbidden)
    monkeypatch.setattr(deducted, "guard_writable_or_exit", forbidden)
    return lock_calls


def _wire_write_cli(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    project: Path,
    moment: datetime,
) -> None:
    _freeze_datetime(monkeypatch, deducted, moment)
    monkeypatch.setattr(deducted, "PROJECT_ROOT", project)
    monkeypatch.setattr(deducted, "require_formal_maintenance_paths", lambda: database_paths)
    monkeypatch.setattr(deducted, "any_write_lock_active", lambda _path: False)


def _evidence_files(project: Path) -> list[Path]:
    directory = project / _EVIDENCE_REL
    return sorted(directory.glob("b1_deducted_profit_import_*.json")) if directory.is_dir() else []


@pytest.mark.parametrize("kind", ["outside", "data"])
@pytest.mark.parametrize("node", ["planning", "research", "evidence"])
def test_junction_root_or_child_rejected_before_lock_copy_sql_or_outside_bytes(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    node: str,
) -> None:
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    before = _deducted_rows(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-evidence-outside"
    if kind == "outside":
        target = outside
        target.mkdir()
        repo = canonicalize_path(Path(__file__).resolve().parents[2])
        assert repo not in canonicalize_path(target).parents
    else:
        target = project / "data"
        target.mkdir()
        assert canonicalize_path(target) == canonicalize_path(project / "data")
    sentinel = target / "valuable.bin"
    sentinel.write_bytes(b"keep")
    sentinel_before = sentinel.read_bytes()
    target_entries = sorted(path.name for path in target.iterdir())
    link: Path
    if node == "planning":
        link = project / ".planning"
    elif node == "research":
        planning = project / ".planning"
        planning.mkdir()
        link = planning / "2026-09-17-datapackage-research"
    else:
        research = project / ".planning" / "2026-09-17-datapackage-research"
        research.mkdir(parents=True)
        link = research / "evidence"
    try:
        _make_directory_link(link, target)
        # baseline: the junction really lands on target before the CLI runs.
        assert (link / "valuable.bin").read_bytes() == sentinel_before
        lock_calls = _wire_rejecting_cli(monkeypatch, database_paths, project)
        _mock_source(monkeypatch, [("600001", date(2024, 12, 31), 11.5)])
        caplog.set_level("ERROR", logger=deducted.__name__)

        assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 2

        assert lock_calls == []
        assert _deducted_rows(duckdb_store) == before
        assert sentinel.read_bytes() == sentinel_before
        assert sorted(path.name for path in target.iterdir()) == target_entries
        assert _evidence_files(project) == []
        assert not any(path.exists() for path in _lock_files(database_paths))
        if node != "planning":
            assert not any((project / ".planning").glob("maintenance-backup-*"))
        messages = [record.getMessage() for record in caplog.records]
        expected = "备份路径校验失败" if node == "planning" else "证据输出路径校验失败"
        assert any(expected in message for message in messages), messages
        assert not any("[BACKUP]" in message for message in messages)
        assert not any("写库完成" in message for message in messages)
    finally:
        _remove_directory_link(link)
        shutil.rmtree(outside, ignore_errors=True)
        shutil.rmtree(target, ignore_errors=True)


def test_legal_cli_writes_legacy_path_three_table_backup_lineage_and_readable_report(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    _wire_write_cli(monkeypatch, database_paths, project, datetime(2026, 12, 16, 3, 4, 5))
    _mock_source(monkeypatch, [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), 22.5),
        ("600003", date(2024, 12, 31), 33.5),
    ])
    caplog.set_level("INFO", logger=deducted.__name__)

    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 0

    assert _deducted_rows(duckdb_store) == [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), 22.5),
        ("600003", date(2024, 12, 31), 7.0),
    ]
    evidence_files = _evidence_files(project)
    assert [path.name for path in evidence_files] == [_EVIDENCE_NAME]
    evidence_path = evidence_files[0]
    assert evidence_path == project / _EVIDENCE_REL / _EVIDENCE_NAME
    assert canonicalize_path(root) in canonicalize_path(evidence_path).parents
    assert canonicalize_path(project / "data") not in canonicalize_path(evidence_path).parents
    payload = json.loads(evidence_path.read_bytes().decode("utf-8"))
    backups = sorted((project / ".planning").glob("maintenance-backup-csmar-deducted-profit-*"))
    assert len(backups) == 1 and backups[0].name == f"maintenance-backup-csmar-deducted-profit-{_STAMP}"
    backup_dir = backups[0]
    assert payload["backup_dir"] == str(backup_dir)
    assert sorted(path.name for path in backup_dir.iterdir()) == [
        "fetch_batch.parquet", "income_statement.parquet", "source_audit.parquet"
    ]
    assert all((backup_dir / name).read_bytes() for name in (
        "fetch_batch.parquet", "income_statement.parquet", "source_audit.parquet"))
    assert payload["status"] == "completed"
    assert payload["candidate_rows"] == 2 and payload["applied_rows"] == 2
    assert payload["rows_written"] == 2 and payload["written"] == 2
    assert payload["lineage_rows"] == 2 and payload["source_rows"] == 3
    assert payload["target_rows"] == 2 and payload["unmatched_target_rows"] == 0
    assert payload["evidence_path"] == str(evidence_path)
    assert payload["data_committed"] is True and payload["evidence_written"] is True
    with duckdb_store.read_connection() as conn:
        batch_rows = conn.execute(
            "SELECT batch_id, data_type, source, adapter_version, row_count, confidence FROM fetch_batch"
        ).fetchall()
        audit_rows = conn.execute(
            "SELECT stock_code, field_name, value, source, fetch_batch_id, confidence FROM source_audit "
            "ORDER BY stock_code"
        ).fetchall()
    assert len(batch_rows) == 1 and batch_rows[0][0] == payload["batch_id"]
    assert batch_rows[0][1:] == ("income_statement", "csmar", "csmar-c17-fi_t2/1", 2, "strict")
    assert audit_rows == [
        ("600001", "deducted_net_profit", 11.5, "csmar", payload["batch_id"], "strict"),
        ("600002", "deducted_net_profit", 22.5, "csmar", payload["batch_id"], "strict"),
    ]
    messages = [record.getMessage() for record in caplog.records]
    assert any(message == f"证据 JSON: {evidence_path}" for message in messages), messages
    assert any("写库完成" in message for message in messages), messages
    assert not any("[EVIDENCE]" in message for message in messages), messages
    assert not any(path.exists() for path in _lock_files(database_paths))


def test_same_second_consecutive_batches_keep_unique_evidence_and_old_bytes(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    _wire_write_cli(monkeypatch, database_paths, project, datetime(2026, 12, 16, 3, 4, 5))
    _mock_source(monkeypatch, [("600001", date(2024, 12, 31), 11.5)])

    # target_rows=2 but only one source candidate -> partial_publication (rc=1).
    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 1
    first_path = project / _EVIDENCE_REL / _EVIDENCE_NAME
    first_bytes = first_path.read_bytes()
    first_payload = json.loads(first_bytes.decode("utf-8"))
    first_backup = Path(first_payload["backup_dir"])
    first_parquet = first_backup / "income_statement.parquet"
    first_parquet_bytes = first_parquet.read_bytes()

    _mock_source(monkeypatch, [("600002", date(2024, 12, 31), 22.5)])
    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 0

    second_path = project / _EVIDENCE_REL / _EVIDENCE_NAME.replace(".json", "-1.json")
    assert first_path.read_bytes() == first_bytes, "同秒第二批不得覆盖第一批 evidence"
    assert second_path.is_file()
    second_payload = json.loads(second_path.read_bytes().decode("utf-8"))
    assert first_payload["batch_id"] != second_payload["batch_id"]
    assert first_payload["rows_written"] == 1 and second_payload["rows_written"] == 1
    assert first_payload["status"] == "partial_publication"
    assert second_payload["status"] == "completed"
    assert second_payload["evidence_path"] == str(second_path)
    assert first_parquet.read_bytes() == first_parquet_bytes
    assert str(first_backup) != second_payload["backup_dir"]
    assert _deducted_rows(duckdb_store) == [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), 22.5),
        ("600003", date(2024, 12, 31), 7.0),
    ]


def test_staging_failure_before_commit_rolls_back_rows_and_keeps_old_evidence_sentinel(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    before = _deducted_rows(duckdb_store)
    project = tmp_path / "project"
    old_evidence_dir = project / _EVIDENCE_REL
    old_evidence_dir.mkdir(parents=True)
    sentinel = old_evidence_dir / "b1_deducted_profit_import_20260101_000000.json"
    sentinel.write_bytes(b"old-evidence-keep")
    sentinel_bytes = sentinel.read_bytes()
    _wire_write_cli(monkeypatch, database_paths, project, datetime(2026, 12, 16, 3, 4, 5))
    _mock_source(monkeypatch, [("600001", date(2024, 12, 31), 11.5), ("600002", date(2024, 12, 31), 22.5)])
    lock_file, duck_lock = _lock_files(database_paths)
    stage_calls: list[bool] = []

    def failing_stage(*_args: Any, **_kwargs: Any) -> Path:
        stage_calls.append(lock_file.exists())
        raise safety.ArtifactOutputError("simulated pre-commit staging write failure")

    monkeypatch.setattr(deducted, "stage_artifact_json", failing_stage)
    caplog.set_level("INFO", logger=deducted.__name__)

    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 4

    assert stage_calls == [True], "staging must run inside the writer lock and transaction"
    assert _deducted_rows(duckdb_store) == before, "pre-commit staging failure must roll back all target rows"
    with duckdb_store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM fetch_batch").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM source_audit").fetchone()[0] == 0
    assert sentinel.read_bytes() == sentinel_bytes
    assert sorted(path.name for path in old_evidence_dir.iterdir()) == [sentinel.name]
    assert not any(path.name.endswith(".staged") for path in old_evidence_dir.iterdir())
    assert not any(path.exists() for path in (lock_file, duck_lock))
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "state=rolled_back data_committed=False evidence_written=False rolled_back=True" in message
        for message in messages
    ), messages
    assert not any("写库完成" in message for message in messages), messages


def test_publish_failure_after_commit_reports_independent_db_and_file_facts(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    _wire_write_cli(monkeypatch, database_paths, project, datetime(2026, 12, 16, 3, 4, 5))
    _mock_source(monkeypatch, [("600001", date(2024, 12, 31), 11.5), ("600002", date(2024, 12, 31), 22.5)])

    def failing_publish(*_args: Any, **_kwargs: Any) -> Path:
        raise safety.ArtifactOutputError("simulated post-commit publish failure")

    monkeypatch.setattr(deducted, "publish_staged_artifact", failing_publish)
    caplog.set_level("INFO", logger=deducted.__name__)

    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 4

    assert _deducted_rows(duckdb_store) == [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), 22.5),
        ("600003", date(2024, 12, 31), 7.0),
    ], "post-commit publish failure must not hide that DB changed"
    with duckdb_store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM fetch_batch").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM source_audit").fetchone()[0] == 2
    evidence_dir = project / _EVIDENCE_REL
    assert _evidence_files(project) == []
    if evidence_dir.is_dir():
        assert not any(path.name.endswith(".staged") for path in evidence_dir.iterdir())
    messages = [record.getMessage() for record in caplog.records]
    joined = "\n".join(messages)
    assert "state=data_committed data_committed=True evidence_written=False rolled_back=False" in joined, messages
    assert "rolled_back=True" not in joined, messages
    assert "写库完成" not in joined, messages
    assert "completed" not in joined, messages
    assert not any(path.exists() for path in _lock_files(database_paths))


def test_unparsable_source_value_is_partial_publication_with_actual_rows_written(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    _wire_write_cli(monkeypatch, database_paths, project, datetime(2026, 12, 16, 3, 4, 5))
    _mock_source(monkeypatch, [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), "not-a-number"),
    ])
    caplog.set_level("INFO", logger=deducted.__name__)

    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 1

    assert _deducted_rows(duckdb_store) == [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), None),
        ("600003", date(2024, 12, 31), 7.0),
    ]
    ev_path = project / _EVIDENCE_REL / _EVIDENCE_NAME
    payload = json.loads(ev_path.read_bytes().decode("utf-8"))
    assert payload["status"] == "partial_publication"
    assert payload["candidate_rows"] == 2 and payload["applied_rows"] == 1
    assert payload["rows_written"] == 1 and payload["written"] == 1
    assert payload["lineage_rows"] == 1
    assert payload["data_committed"] is True and payload["evidence_written"] is True
    assert payload["evidence_path"] == str(ev_path)
    with duckdb_store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM fetch_batch").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM source_audit").fetchone()[0] == 1
    messages = [record.getMessage() for record in caplog.records]
    assert any("仅部分发布" in message for message in messages), messages
    assert not any("下一步:" in message for message in messages), messages


def test_dry_run_and_empty_plan_create_no_planning_dir_guardfile_or_evidence(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    lock_calls = _wire_rejecting_cli(monkeypatch, database_paths, project)
    _mock_source(monkeypatch, [("600001", date(2024, 12, 31), 11.5)])
    before = _deducted_rows(duckdb_store)

    assert deducted.main(["--source", str(tmp_path / "src")]) == 0
    assert _deducted_rows(duckdb_store) == before
    assert lock_calls == []
    assert not (project / ".planning").exists()
    assert not _evidence_files(project)
    assert not any(path.exists() for path in _lock_files(database_paths))

    _mock_source(monkeypatch, [("900001", date(2024, 12, 31), 44.5)])
    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 0
    assert _deducted_rows(duckdb_store) == before
    assert lock_calls == []
    assert not (project / ".planning").exists()
    assert not any(path.exists() for path in _lock_files(database_paths))


def test_artifact_leaf_allows_existing_json_update_while_backup_leaf_stays_immutable(
    database_paths: DatabasePathSet,
    tmp_path: Path,
) -> None:
    _assert_isolated(database_paths)
    project = tmp_path / "project"
    evidence_dir = project / _EVIDENCE_REL
    evidence_dir.mkdir(parents=True)
    json_path = evidence_dir / "report.json"
    json_path.write_text(json.dumps({"round": 1}), encoding="utf-8")
    kwargs = {
        "env": VdEnv.TEST,
        "run_root": database_paths.run_root,
        "project_root": project,
    }
    # Existing regular JSON is a legitimate in-place refresh only when requested.
    with pytest.raises(PathIsolationError):
        safety.resolve_artifact_destination(json_path, allow_existing_file=False, **kwargs)
    # Default is no-clobber: an existing JSON leaf is refused unless overwrite=True.
    with pytest.raises(safety.ArtifactOutputError):
        safety.write_artifact_json(json_path, {"round": 2}, **kwargs)
    assert json.loads(json_path.read_bytes().decode("utf-8")) == {"round": 1}
    updated = safety.write_artifact_json(json_path, {"round": 2}, overwrite=True, **kwargs)
    assert canonicalize_path(updated) == canonicalize_path(json_path)
    assert json.loads(updated.read_bytes().decode("utf-8")) == {"round": 2}
    assert not any(path.name.endswith(".staged") for path in evidence_dir.iterdir())
    # Backup/parquet destination semantics are unchanged: existing file rejected.
    with pytest.raises(PathIsolationError):
        safety.resolve_backup_destination(json_path, **kwargs)
    # Formal data root and directory leaf remain rejected for artifacts.
    data_root = project / "data"
    data_root.mkdir()
    with pytest.raises(PathIsolationError):
        safety.resolve_artifact_destination(data_root / "evidence.json", **kwargs)
    dir_leaf = evidence_dir / "dir.json"
    dir_leaf.mkdir()
    with pytest.raises(PathIsolationError):
        safety.resolve_artifact_destination(dir_leaf, **kwargs)


def test_default_publish_is_atomic_no_clobber_and_keeps_racer_sentinel(
    database_paths: DatabasePathSet,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsupported hard link must fail closed; a racer's sentinel is never overwritten."""
    _assert_isolated(database_paths)
    project = tmp_path / "project"
    evidence_dir = project / _EVIDENCE_REL
    evidence_dir.mkdir(parents=True)
    kwargs = {"env": VdEnv.TEST, "run_root": database_paths.run_root, "project_root": project}
    final = evidence_dir / "e.json"
    staged = safety.stage_artifact_json(final, {"case": "racer"}, **kwargs)
    assert isinstance(staged, safety.StagedArtifact)
    real_link = os.link
    real_lexists = os.path.lexists

    def unsupported_link(src: Any, dst: Any) -> None:
        raise OSError(errno.EPERM, "simulated hardlink unsupported")

    def racer_lexists(path: Any) -> bool:
        if Path(path) == final:
            if not real_lexists(final):
                final.write_bytes(b"RACER-SENTINEL")
            return False
        return real_lexists(path)

    monkeypatch.setattr(os, "link", unsupported_link)
    monkeypatch.setattr(os.path, "lexists", racer_lexists)
    with pytest.raises(safety.ArtifactOutputError):
        safety.publish_staged_artifact(staged, final, overwrite=False, **kwargs)
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os.path, "lexists", real_lexists)
    assert final.read_bytes() == b"RACER-SENTINEL"
    # The staged sibling is still owned by us and can be discarded safely.
    safety.discard_staged_artifact(staged)
    assert not any(path.name.endswith(".staged") for path in evidence_dir.iterdir())


def test_discard_only_removes_own_staged_and_keeps_other_and_final_staged(
    database_paths: DatabasePathSet,
    tmp_path: Path,
) -> None:
    """Only this run's descriptor may authorise a delete (task-242 F2)."""
    _assert_isolated(database_paths)
    project = tmp_path / "project"
    evidence_dir = project / _EVIDENCE_REL
    evidence_dir.mkdir(parents=True)
    kwargs = {"env": VdEnv.TEST, "run_root": database_paths.run_root, "project_root": project}
    own = safety.stage_artifact_json(evidence_dir / "own.json", {"case": "own"}, **kwargs)
    other = evidence_dir / "other.staged"
    other.write_bytes(b"OTHER-OWNER-KEEP")
    final_staged = evidence_dir / "final.staged"
    final_staged.write_bytes(b"FINAL-SENTINEL-KEEP")
    safety.discard_staged_artifact(own)
    assert not own.path.exists()
    # A plain path or a foreign descriptor is never deleted.
    safety.discard_staged_artifact(other)
    safety.discard_staged_artifact(final_staged)
    assert other.read_bytes() == b"OTHER-OWNER-KEEP"
    assert final_staged.read_bytes() == b"FINAL-SENTINEL-KEEP"
    # A replaced staged path (new inode) must not be deleted either.
    replaced = safety.stage_artifact_json(evidence_dir / "replaced.json", {"case": "replaced"}, **kwargs)
    replaced.path.unlink()
    replaced.path.write_bytes(b"RACER-REPLACED")
    safety.discard_staged_artifact(replaced)
    assert replaced.path.read_bytes() == b"RACER-REPLACED"


def test_tampered_staged_lineage_rows_fails_after_commit_with_independent_facts(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A tampered staged field must be rejected after COMMIT (task-242 F3)."""
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    _wire_write_cli(monkeypatch, database_paths, project, datetime(2026, 12, 16, 3, 4, 5))
    _mock_source(monkeypatch, [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), 22.5),
    ])
    real_stage = deducted.stage_artifact_json

    def tampering_stage(*args: Any, **kwargs: Any) -> Any:
        staged = real_stage(*args, **kwargs)
        payload = json.loads(staged.path.read_bytes().decode("utf-8"))
        payload["lineage_rows"] = 999
        staged.path.write_bytes(json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
        return staged

    monkeypatch.setattr(deducted, "stage_artifact_json", tampering_stage)
    caplog.set_level("INFO", logger=deducted.__name__)

    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 4

    assert _deducted_rows(duckdb_store) == [
        ("600001", date(2024, 12, 31), 11.5),
        ("600002", date(2024, 12, 31), 22.5),
        ("600003", date(2024, 12, 31), 7.0),
    ]
    with duckdb_store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM fetch_batch").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM source_audit").fetchone()[0] == 2
    assert _evidence_files(project) == []
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "state=data_committed data_committed=True evidence_written=False rolled_back=False" in joined
    assert "写库完成" not in joined and "completed" not in joined


def test_unmatched_source_candidate_is_partial_publication_rc1(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    duckdb_store: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """target_rows != candidate_rows must never be reported as completed."""
    _assert_isolated(database_paths)
    _seed_targets(duckdb_store)
    project = tmp_path / "project"
    project.mkdir()
    _wire_write_cli(monkeypatch, database_paths, project, datetime(2026, 12, 16, 3, 4, 5))
    _mock_source(monkeypatch, [("600001", date(2024, 12, 31), 11.5)])
    caplog.set_level("INFO", logger=deducted.__name__)

    assert deducted.main(["--source", str(tmp_path / "src"), "--yes"]) == 1

    ev_path = project / _EVIDENCE_REL / _EVIDENCE_NAME
    payload = json.loads(ev_path.read_bytes().decode("utf-8"))
    assert payload["status"] == "partial_publication"
    assert payload["target_rows"] == 2 and payload["candidate_rows"] == 1
    assert payload["unmatched_target_rows"] == 1
    assert "missing_source_candidate" in payload["reason"]
    assert payload["data_committed"] is True and payload["evidence_written"] is True
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "仅部分发布" in joined and "下一步:" not in joined and "写库完成" not in joined


def test_evidence_context_is_invocation_local_not_process_global(
) -> None:
    """Two invocations must not share one mutable evidence context (task-242)."""
    assert isinstance(deducted._EVIDENCE_CONTEXT, contextvars.ContextVar)
    first: dict[str, Any] = {"evidence_stem": "a"}
    second: dict[str, Any] = {"evidence_stem": "b"}
    token = deducted._EVIDENCE_CONTEXT.set(first)
    try:
        other_context = contextvars.copy_context()
        assert deducted._EVIDENCE_CONTEXT.get() is first
        other_context.run(deducted._EVIDENCE_CONTEXT.set, second)
        assert deducted._EVIDENCE_CONTEXT.get() is first
    finally:
        deducted._EVIDENCE_CONTEXT.reset(token)
    assert deducted._EVIDENCE_CONTEXT.get() is None
