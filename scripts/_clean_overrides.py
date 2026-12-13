"""Preview or explicitly remove unpublished, unrolled-back manual overrides.

Importing this module never opens a database.  Execution requires both
``--execute`` and ``--confirm DELETE_PENDING_OVERRIDES``.  Under the shared
write lock, the exact rows selected for deletion are backed up and verified
before DELETE can run.  The default path performs read-only preview only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIRM_DELETE_PENDING_OVERRIDES = "DELETE_PENDING_OVERRIDES"
_AFFECTED_SQL = (
    "SELECT * FROM manual_overrides "
    "WHERE status != 'published' AND rolled_back_at IS NULL ORDER BY id"
)
_DELETE_BY_ID_SQL = "DELETE FROM manual_overrides WHERE id = ?"


def _affected_rows(store: Any) -> list[dict[str, Any]]:
    return store.query(_AFFECTED_SQL)


def _transaction_rows(connection: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in connection.execute(_AFFECTED_SQL).fetchall()]


def _write_backup(
    rows: list[dict[str, Any]], *, database_path: Path, backup_dir: Path | None = None,
) -> Path:
    """Persist and read back every row slated for removal before any deletion."""
    timestamp = datetime.now(UTC)
    target_dir = backup_dir or database_path.parent / "maintenance_backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"manual_overrides_{timestamp:%Y%m%dT%H%M%S_%fZ}.json"
    payload = {
        "schema_version": 1,
        "table": "manual_overrides",
        "source_database": str(database_path.resolve()),
        "created_at": timestamp.isoformat(),
        "predicate": "status != 'published' AND rolled_back_at IS NULL",
        "rows": rows,
    }
    with target.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
        handle.flush()
        os.fsync(handle.fileno())
    restored = json.loads(target.read_text(encoding="utf-8"))
    expected = json.loads(json.dumps(rows, ensure_ascii=False, default=str))
    if restored.get("rows") != expected:
        raise RuntimeError(f"backup verification failed: {target}")
    return target


def clean_pending_overrides(
    store: Any,
    *,
    execute: bool = False,
    confirmation: str | None = None,
    backup_dir: Path | None = None,
    lock_factory: Callable[[Path], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Preview by default; serialize and backup before any confirmed deletion."""
    if not execute:
        before = len(_affected_rows(store))
        return {
            "mode": "dry-run",
            "before": before,
            "after": before,
            "backup": None,
            "deleted": 0,
        }
    if confirmation != CONFIRM_DELETE_PENDING_OVERRIDES:
        raise ValueError(
            "explicit --execute and --confirm DELETE_PENDING_OVERRIDES are required"
        )

    if lock_factory is None:
        from app.core.storage.update_lock import exclusive_update

        lock_factory = exclusive_update

    with lock_factory(store.paths.duckdb_path), store.transaction() as connection:
        # The cooperative lock is insufficient: normal SQLite writers do not use it.
        # BEGIN IMMEDIATE freezes the read/backup/delete write window across connections.
        connection.execute("BEGIN IMMEDIATE")
        rows = _transaction_rows(connection)
        before = len(rows)
        backup = (
            _write_backup(rows, database_path=store.db_path, backup_dir=backup_dir)
            if rows
            else None
        )
        for row in rows:
            removed = connection.execute(_DELETE_BY_ID_SQL, [row["id"]]).rowcount
            if removed != 1:
                raise RuntimeError(f"manual_overrides id={row['id']} was not deleted exactly once")
        after = len(_transaction_rows(connection))
        if after != 0:
            raise RuntimeError(f"manual_overrides cleanup verification failed: {after} remain")
    return {
        "mode": "execute",
        "before": before,
        "after": after,
        "backup": str(backup) if backup else None,
        "deleted": before - after,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="allow deletion; default is dry-run")
    parser.add_argument(
        "--confirm", help=f"required execution phrase: {CONFIRM_DELETE_PENDING_OVERRIDES}"
    )
    parser.add_argument("--backup-dir", type=Path, help="override the affected-row backup location")
    args = parser.parse_args(argv)
    if args.execute and args.confirm != CONFIRM_DELETE_PENDING_OVERRIDES:
        parser.error("--execute requires --confirm DELETE_PENDING_OVERRIDES")
    if args.confirm is not None and not args.execute:
        parser.error("--confirm requires --execute")

    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    # Application modules and store construction belong to an explicit CLI call only.
    from app.core.storage.path_policy import PathIsolationError, require_formal_maintenance_paths
    from app.core.storage.sqlite_store import SQLiteStore

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        parser.error(str(error))
    result = clean_pending_overrides(
        SQLiteStore(paths=paths),
        execute=args.execute,
        confirmation=args.confirm,
        backup_dir=args.backup_dir,
    )
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
