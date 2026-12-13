"""reports/211 独立核查：科创板成交量修复脚本的恢复完整性（2026-12-13，task-46）。

旧 ``--restore`` 的真实缺陷（本次先复现、再钉死）：

1. 备份缺一张表的 parquet 时只打 warning 然后跳过，最后仍返回 0 —— 部分恢复
   却报成功（实测 raw 已回滚、qfq 仍是 ×100 值）；
2. 从不读同目录 ``plan.json``，也不校验重复键 / 目标键集 / JOIN 数；
3. 重复键时 DuckDB 静默挑一行写回并返回 0。

新契约：恢复前必须存在同目录 plan.json 与预期 parquet，校验 schema / 计划表集 /
重复键 / 目标键集 / 计划行数 / 精确 JOIN 数，恢复后逐值 + 计数复查；任何一项
异常都整体 rollback 且退出码 4，旧值一行不动。修复路径的陈旧计划在取锁后重验，
失败退出码 5。动态 SQL 表名只允许两张价格表，倍率/阈值必须有限正数。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import duckdb
import pytest

from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import resolve_and_validate_paths
from scripts.repair_star_volume_x100 import (
    DEFAULT_SINCE,
    TABLES,
    Options,
    StalePlanError,
    _dml_table,
    _require_positive_finite,
    apply_plan,
    build_plan,
)
from scripts.repair_star_volume_x100 import (
    main as repair_main,
)

_RAW = TABLES[0]
_QFQ = TABLES[1]

#: 修复前（正确量纲）的原始值；600519 非科创板，任何路径都不许动
_ORIGINAL: dict[tuple[str, str], float] = {
    ("688111", "2026-07-30"): 12_675_928.0,
    ("688111", "2026-07-31"): 2_873_692_500.0,
    ("688111", "2026-08-03"): 2_801_234_500.0,
    ("600519", "2026-07-31"): 1_234_500.0,
}

_INJECTION_CODE = "688111' OR '1'='1"


@pytest.fixture
def repair_env(monkeypatch: pytest.MonkeyPatch, database_paths, tmp_path: Path) -> Path:
    """把脚本解析到 pytest 的临时档位（VD_ENV=test），返回备份根目录。"""
    monkeypatch.setenv("VD_ENV", "test")
    monkeypatch.setenv("VD_DUCKDB_PATH", str(database_paths.duckdb_path))
    monkeypatch.setenv("VD_SQLITE_PATH", str(database_paths.sqlite_path))
    monkeypatch.setenv("VD_TEST_RUN_ROOT", str(database_paths.run_root))
    return tmp_path / "backup"


# ─── 真实修复路径：seed / 读数 ─────────────────────────────────────────


def _seed_star_rows(duck: DuckDBStore) -> None:
    """写入修复前的真实形态：断点前单位正确、断点后被 ×100。"""
    with duck.write_connection() as conn:
        conn.executemany(
            """INSERT INTO price_daily_raw (stock_code, trade_date, open, close, volume)
               VALUES (?, CAST(? AS DATE), 1.0, 1.0, ?)""",
            [(code, trade_date, volume) for (code, trade_date), volume in _ORIGINAL.items()],
        )
        conn.execute(
            """INSERT INTO price_daily_qfq (stock_code, trade_date, open, close, volume)
               SELECT stock_code, trade_date, open, close, volume FROM price_daily_raw"""
        )


def _volumes(duck: DuckDBStore, table: str) -> dict[tuple[str, str], float]:
    rows = duck.read_query(
        f"SELECT stock_code, CAST(trade_date AS VARCHAR) AS d, volume FROM {table}"
    )
    return {(str(row["stock_code"]), str(row["d"])): float(row["volume"]) for row in rows}


def _assert_volumes(
    actual: dict[tuple[str, str], float], expected: dict[tuple[str, str], float]
) -> None:
    assert actual.keys() == expected.keys()
    for key, value in expected.items():
        assert actual[key] == pytest.approx(value), key


def _restore(directory: Path) -> int:
    return repair_main(["--restore", str(directory), "--yes"])


# ─── 手工备份（用于恶意/损坏输入）────────────────────────────────────


def _write_parquet(path: Path, rows: list[tuple[str, str, float]]) -> None:
    conn = duckdb.connect()
    try:
        conn.execute(
            "CREATE TABLE backup_rows (stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
        )
        if rows:
            conn.executemany(
                "INSERT INTO backup_rows VALUES (?, CAST(? AS DATE), ?)", rows
            )
        conn.execute(
            "COPY backup_rows TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(path)]
        )
    finally:
        conn.close()


def _plan_entry(rows: list[tuple[str, str, float]]) -> dict:
    grouped: dict[str, list[str]] = {}
    for code, trade_date, _volume in rows:
        grouped.setdefault(code, []).append(trade_date)
    items = [
        {
            "stock_code": code,
            "boundary": min(grouped[code]),
            "rows": len(grouped[code]),
            "reason": "manual-test",
            "guarded_rows": 0,
        }
        for code in sorted(grouped)
    ]
    return {
        "stock_count": len(items),
        "row_count": sum(item["rows"] for item in items),
        "guarded_rows": 0,
        "items": items,
        "skipped": [],
    }


def _write_backup(
    directory: Path, rows_by_table: dict[str, list[tuple[str, str, float]]]
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tables = {}
    for table in TABLES:
        rows = rows_by_table.get(table, [])
        _write_parquet(directory / f"{table}.parquet", rows)
        tables[table] = _plan_entry(rows)
    payload = {
        "generated_at": "2026-12-13T00:00:00",
        "env": "test",
        "options": {},
        "tables": tables,
    }
    (directory / "plan.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return directory


_MANUAL_ROWS: dict[str, list[tuple[str, str, float]]] = {
    _RAW: [("688111", "2026-07-31", 1_000.0), ("688111", "2026-08-03", 2_000.0)],
    _QFQ: [("688111", "2026-07-31", 1_000.0), ("688111", "2026-08-03", 2_000.0)],
}


def _seed_manual_db(duck: DuckDBStore) -> None:
    """库内是"已修复后"的当前值（原值 / 100）。"""
    with duck.write_connection() as conn:
        for table in TABLES:
            conn.executemany(
                f"INSERT INTO {table} (stock_code, trade_date, open, close, volume) "
                "VALUES (?, CAST(? AS DATE), 1.0, 1.0, ?)",
                [
                    (code, trade_date, volume / 100.0)
                    for code, trade_date, volume in _MANUAL_ROWS[table]
                ],
            )


# ─── 恶意/损坏备份的变异 ──────────────────────────────────────────────


def _drop_plan(directory: Path) -> None:
    (directory / "plan.json").unlink()


def _drop_parquet(directory: Path) -> None:
    (directory / f"{_QFQ}.parquet").unlink()


def _rewrite_plan(directory: Path, mutate) -> None:
    path = directory / "plan.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    mutate(payload)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _duplicate_keys(directory: Path) -> None:
    rows = [*_MANUAL_ROWS[_RAW], _MANUAL_ROWS[_RAW][0]]
    _write_parquet(directory / f"{_RAW}.parquet", rows)
    _rewrite_plan(directory, lambda payload: payload["tables"].__setitem__(_RAW, _plan_entry(rows)))


def _outside_key(directory: Path) -> None:
    rows = [*_MANUAL_ROWS[_RAW], ("999999", "2026-07-31", 3_000.0)]
    _write_parquet(directory / f"{_RAW}.parquet", rows)
    _rewrite_plan(directory, lambda payload: payload["tables"].__setitem__(_RAW, _plan_entry(rows)))


def _plan_row_drift(directory: Path) -> None:
    def mutate(payload: dict) -> None:
        entry = payload["tables"][_RAW]
        entry["items"][0]["rows"] += 1
        entry["row_count"] += 1

    _rewrite_plan(directory, mutate)


def _malicious_table(directory: Path) -> None:
    def mutate(payload: dict) -> None:
        payload["tables"]["indicator_snapshot; DROP TABLE price_daily_raw"] = {
            "stock_count": 0,
            "row_count": 0,
            "guarded_rows": 0,
            "items": [],
            "skipped": [],
        }

    _rewrite_plan(directory, mutate)


# ─── 正常恢复 ─────────────────────────────────────────────────────────


def test_restore_round_trips_every_value(duckdb_store, repair_env: Path) -> None:
    _seed_star_rows(duckdb_store)
    assert repair_main(["--backup-root", str(repair_env), "--yes"]) == 0
    backups = sorted(repair_env.glob("maintenance-backup-star-volume-*"))
    assert len(backups) == 1
    backup = backups[0]
    plan = json.loads((backup / "plan.json").read_text(encoding="utf-8"))
    assert plan["tables"][_RAW]["row_count"] == 2
    assert plan["tables"][_QFQ]["row_count"] == 2

    fixed = _volumes(duckdb_store, _RAW)
    assert fixed[("688111", "2026-07-31")] == pytest.approx(28_736_925.0)
    assert fixed[("688111", "2026-07-30")] == pytest.approx(12_675_928.0)

    assert _restore(backup) == 0
    _assert_volumes(_volumes(duckdb_store, _RAW), _ORIGINAL)
    _assert_volumes(_volumes(duckdb_store, _QFQ), _ORIGINAL)
    guards = list(repair_env.rglob("*.before-restore.parquet"))
    assert len(guards) == 2, "写前必须另存两份当前值快照"


def test_restore_handles_backup_path_with_single_quote(
    duckdb_store, repair_env: Path, tmp_path: Path
) -> None:
    _seed_star_rows(duckdb_store)
    root = tmp_path / "backup's root"
    assert repair_main(["--backup-root", str(root), "--yes"]) == 0
    backups = sorted(root.glob("maintenance-backup-star-volume-*"))
    assert len(backups) == 1
    assert "'" in str(backups[0])
    assert _restore(backups[0]) == 0
    _assert_volumes(_volumes(duckdb_store, _RAW), _ORIGINAL)
    _assert_volumes(_volumes(duckdb_store, _QFQ), _ORIGINAL)


def test_injected_stock_code_is_matched_as_data_only(
    duckdb_store, repair_env: Path, tmp_path: Path
) -> None:
    assert repair_env.name == "backup"  # 使用隔离档位（fixture 设置 VD_ENV=test）
    rows = [
        ("688111", "2026-07-31", 1_000.0),
        (_INJECTION_CODE, "2026-07-31", 2_000.0),
    ]
    directory = _write_backup(
        tmp_path / "backup", {_RAW: rows, _QFQ: list(rows)}
    )
    with duckdb_store.write_connection() as conn:
        for table in TABLES:
            conn.executemany(
                f"INSERT INTO {table} (stock_code, trade_date, open, close, volume) "
                "VALUES (?, CAST(? AS DATE), 1.0, 1.0, ?)",
                [
                    ("688111", "2026-07-31", 10.0),
                    (_INJECTION_CODE, "2026-07-31", 20.0),
                    ("688111", "2026-08-03", 30.0),
                ],
            )
    assert _restore(directory) == 0
    for table in TABLES:
        volumes = _volumes(duckdb_store, table)
        assert volumes[("688111", "2026-07-31")] == pytest.approx(1_000.0)
        assert volumes[(_INJECTION_CODE, "2026-07-31")] == pytest.approx(2_000.0)
        # 注入串只作为数据相等匹配，不许波及同表其它行
        assert volumes[("688111", "2026-08-03")] == pytest.approx(30.0)


# ─── 恶意/损坏备份：必须整体失败且旧值不动 ───────────────────────────


@pytest.mark.parametrize(
    ("mutate", "expected_message"),
    [
        pytest.param(_drop_plan, "plan.json", id="missing-plan"),
        pytest.param(_drop_parquet, "备份缺少", id="missing-parquet"),
        pytest.param(_duplicate_keys, "重复", id="duplicate-keys"),
        pytest.param(_outside_key, "目标表中不存在", id="key-outside-target"),
        pytest.param(_plan_row_drift, "计划行数", id="plan-row-drift"),
        pytest.param(_malicious_table, "计划表集", id="table-outside-allowlist"),
    ],
)
def test_restore_rejects_bad_backup_and_keeps_old_values(
    duckdb_store,
    repair_env: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    mutate,
    expected_message: str,
) -> None:
    assert repair_env.name == "backup"  # 使用隔离档位（fixture 设置 VD_ENV=test）
    _seed_manual_db(duckdb_store)
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    directory = _write_backup(tmp_path / "manual-backup", _MANUAL_ROWS)
    mutate(directory)
    caplog.set_level(logging.ERROR, logger="repair_star_volume_x100")
    assert _restore(directory) == 4
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before, "任何校验失败都必须整体回滚，旧值一行不动"
    messages = [record.getMessage() for record in caplog.records]
    assert any(expected_message in message for message in messages), messages


# ─── 修复路径：陈旧计划取锁后重验 ─────────────────────────────────────


def test_apply_plan_rejects_stale_plan_after_lock(
    duckdb_store, repair_env: Path
) -> None:
    _seed_star_rows(duckdb_store)
    paths = resolve_and_validate_paths()
    store = DuckDBStore(paths=paths)
    options = Options(since=DEFAULT_SINCE)
    plans = build_plan(store, options)
    assert [plan.row_count for plan in plans] == [2, 2]
    before = {table: _volumes(duckdb_store, table) for table in TABLES}

    # 取锁前库里又出现一行污染数据 → dry-run 计划已陈旧
    with duckdb_store.write_connection() as conn:
        conn.execute(
            """INSERT INTO price_daily_raw (stock_code, trade_date, open, close, volume)
               VALUES ('688111', CAST('2026-08-04' AS DATE), 1.0, 1.0, 2900000000.0)"""
        )

    with pytest.raises(StalePlanError):
        apply_plan(
            store,
            paths,
            plans,
            options=options,
            backup_root=repair_env,
            recompute_avg_volume=False,
        )
    for table in TABLES:
        after = _volumes(duckdb_store, table)
        for key, value in before[table].items():
            assert after[key] == pytest.approx(value), (table, key)


# ─── 动态 SQL 白名单 + 参数有限正数 ──────────────────────────────────


def test_dynamic_table_sink_allows_only_two_price_tables() -> None:
    assert _dml_table("price_daily_raw") == "price_daily_raw"
    assert _dml_table("price_daily_qfq") == "price_daily_qfq"
    for bad in (
        "indicator_snapshot",
        "price_daily_raw; DROP TABLE price_daily_raw",
        " price_daily_raw",
        "PRICE_DAILY_RAW",
        "price_daily_raw.parquet",
        "",
    ):
        with pytest.raises(ValueError, match="拒绝动态表名"):
            _dml_table(bad)


def test_parameters_must_be_finite_and_positive() -> None:
    assert _require_positive_finite("INFLATION", 100.0) == 100.0
    for bad in (0, -1, float("nan"), float("inf"), float("-inf"), True, "100"):
        with pytest.raises(ValueError, match="必须"):
            _require_positive_finite("x", bad)
    for kwargs in (
        {"row_jump": 0.0},
        {"ratio_threshold": float("nan")},
        {"baseline_window": 0},
        {"clean_baseline_turnover": -1.0},
        {"since": "2026-13-01"},
    ):
        with pytest.raises(ValueError):
            Options(**kwargs)
