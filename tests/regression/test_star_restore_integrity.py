"""reports/211 独立核查 + I3d-follow 回修：科创板成交量修复脚本的恢复完整性（2026-12-13）。

旧 ``--restore`` 的真实缺陷（本次先复现、再钉死）：

1. 备份缺一张表的 parquet 时只打 warning 然后跳过，最后仍返回 0 —— 部分恢复
   却报成功（实测 raw 已回滚、qfq 仍是 ×100 值）；
2. 从不读同目录 ``plan.json``，也不校验重复键 / 目标键集 / JOIN 数；
3. 重复键时 DuckDB 静默挑一行写回并返回 0。

I3d-follow 独立复核又抓到四个真实反例（本轮钉死）：

4. ``_load_backup_plan`` 只返回 ``dict[str, int]`` 并**丢弃 items**：恢复只比
   总行数和"目标表里存在这些键"，于是"总行数相同但换了一只股票 / 把某只股票
   的行挪给另一只 / 塞进早于 boundary 的行"都能通过 —— 目标表本来就有这些
   真实键，"目标表已有键"绝不等于"计划内键"；
5. 备份 volume 为 NaN/±Inf 时，行数、键集、JOIN 与 ``IS DISTINCT FROM`` 逐值
   复查全部"通过"（DuckDB 里 ``NaN = NaN`` 为真），坏值会被写回；
6. 只捕捉 ``UpdateLockError``，真实的 ``DuckDBWriteLockError``（``DuckDBStore``
   写锁超时）会裸 traceback，而不是文档承诺的 exit 3；
7. ``_backup_dir`` 用秒级时间戳 + ``exist_ok=True``：同一秒两次 apply/restore
   复用同一目录，后一次覆盖前一次的 plan.json / *.before-restore.parquet。

本轮（窄口日期/退出码回修，2026-12-13）又补两个同源洞：

8. ``_assert_backup_matches_restore_plan`` 用
   ``date.fromisoformat(str(MIN(trade_date)))``：备份 ``trade_date`` 为 NULL 时
   得到 ``date.fromisoformat('None')``，裸 ValueError 穿出 ``main``（exit 1，
   而不是文档承诺的 exit 4）；
9. ``_load_backup_plan`` 用 ``date.fromisoformat(str(boundary))``：int
   ``20260731`` 被 ``str()`` 后正好是紧凑 ISO，Python 3.11+ 会接受——非法类型
   静默"变成"合法日期。

日期契约（本轮）：plan boundary 与备份 ``MIN(trade_date)`` 共用同一个校验：
只接受 ``YYYY-MM-DD`` / 紧凑 ``YYYYMMDD``（canonicalize），NULL/int/bool/
timestamp/不规则格式一律 ``RestoreIntegrityError`` → exit 4、旧值一行不动；
``Options.since`` 共用同一校验，紧凑写法与扩展写法产出同一个计划。

新契约：恢复前必须存在同目录 plan.json 与预期 parquet，校验 schema / 计划表集 /
计划 codes 唯一 / boundary 有效 / 逐股 (stock_code, boundary, rows) 与备份一致
（rows=0 允许没有备份行）/ 重复键 / volume 有限性 / 目标键集 / 计划行数 / 精确
JOIN 数，恢复后逐值 + 计数复查；任何一项异常都整体 rollback 且退出码 4，旧值
一行不动。修复路径的陈旧计划在取锁后重验，失败退出码 5；两种写锁异常都走
exit 3。动态 SQL 表名只允许两张价格表，倍率/阈值必须有限正数。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from datetime import date, datetime
from pathlib import Path

import duckdb
import pytest

import scripts.repair_star_volume_x100 as repair_module
from app.core.storage.duckdb_store import DuckDBStore, DuckDBWriteLockError
from app.core.storage.path_policy import (
    DatabasePathSet,
    PathIsolationError,
    VdEnv,
    canonicalize_path,
    resolve_and_validate_paths,
)
from app.core.storage.update_lock import UpdateLockError
from scripts.repair_star_volume_x100 import (
    _INDICATOR_ARTIFACT,
    DEFAULT_SINCE,
    TABLES,
    Bar,
    Options,
    RestoreIntegrityError,
    RestoreItem,
    RestoreTablePlan,
    StalePlanError,
    TablePlan,
    _assert_backup_matches_restore_plan,
    _backup_code_stats,
    _backup_dir,
    _dml_table,
    _indicator_cohort_codes,
    _non_finite_volume_count,
    _require_positive_finite,
    _restore_date,
    apply_plan,
    build_plan,
    build_table_plan,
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


_BACKUP_NAME = re.compile(r"maintenance-backup-star-volume-\d{8}_\d{6}-[0-9a-f]{12}")


def _assert_isolated_test_paths(paths: DatabasePathSet) -> Path:
    """先自证这是真实、已验证且与正式 data 隔离的 TEST 路径上下文。"""
    assert paths.env is VdEnv.TEST
    run_root = canonicalize_path(paths.run_root)
    assert run_root == canonicalize_path(paths.duckdb_path.parent)
    assert run_root == canonicalize_path(paths.sqlite_path.parent)
    repo = canonicalize_path(Path(__file__).resolve().parents[2])
    formal_data = canonicalize_path(repo / "data")
    assert run_root != repo and repo not in run_root.parents
    assert run_root != formal_data and formal_data not in run_root.parents
    assert canonicalize_path(paths.duckdb_path) != canonicalize_path(
        formal_data / "valuedashboard.duckdb"
    )
    assert canonicalize_path(paths.sqlite_path) != canonicalize_path(
        formal_data / "valuedashboard.sqlite"
    )
    return run_root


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


def _seed_rows(
    duck: DuckDBStore,
    rows_by_table: dict[str, list[tuple[str, str, float | None]]],
    *,
    scale: float = 100.0,
) -> None:
    """写任意行到隔离库；默认写成"已修复后的当前值"（原值 / 100）。"""
    with duck.write_connection() as conn:
        for table in TABLES:
            rows = rows_by_table.get(table, [])
            if not rows:
                continue
            conn.executemany(
                f"INSERT INTO {table} (stock_code, trade_date, open, close, volume) "
                "VALUES (?, CAST(? AS DATE), 1.0, 1.0, ?)",
                [
                    (code, trade_date, None if volume is None else volume / scale)
                    for code, trade_date, volume in rows
                ],
            )


def _seed_manual_db(duck: DuckDBStore) -> None:
    """库内是"已修复后"的当前值（原值 / 100）。"""
    _seed_rows(duck, _MANUAL_ROWS)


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


def _write_parquet(path: Path, rows: list[tuple[str, str, float | None]]) -> None:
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


def _write_parquet_with_text_volume(
    path: Path, rows: list[tuple[str, str, str]]
) -> None:
    """故意把 volume 写成 VARCHAR：行数/键集/计划都对，只有 schema 坏。"""
    conn = duckdb.connect()
    try:
        conn.execute(
            "CREATE TABLE bad_rows (stock_code VARCHAR, trade_date DATE, volume VARCHAR)"
        )
        conn.executemany("INSERT INTO bad_rows VALUES (?, CAST(? AS DATE), ?)", rows)
        conn.execute(
            "COPY bad_rows TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(path)]
        )
    finally:
        conn.close()


def _write_parquet_date_values(path: Path, trade_dates: list[str | None]) -> None:
    """真实 parquet：trade_date 列类型仍是 DATE，但值里允许 NULL。"""
    conn = duckdb.connect()
    try:
        conn.execute(
            "CREATE TABLE backup_rows (stock_code VARCHAR, trade_date DATE, volume DOUBLE)"
        )
        if trade_dates:
            conn.executemany(
                "INSERT INTO backup_rows VALUES ('688111', CAST(? AS DATE), 1000.0)",
                [(trade_date,) for trade_date in trade_dates],
            )
        conn.execute(
            "COPY backup_rows TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(path)]
        )
    finally:
        conn.close()


def _write_parquet_with_null_trade_date(path: Path) -> None:
    """1 行 trade_date 为 NULL + 1 行合法：schema/行数/计划行数仍然全对得上。"""
    _write_parquet_date_values(path, [None, "2026-07-31"])


def _plan_entry(rows: list[tuple[str, str, float | None]]) -> dict:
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
    directory: Path, rows_by_table: dict[str, list[tuple[str, str, float | None]]]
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


_MANUAL_ROWS: dict[str, list[tuple[str, str, float | None]]] = {
    _RAW: [("688111", "2026-07-31", 1_000.0), ("688111", "2026-08-03", 2_000.0)],
    _QFQ: [("688111", "2026-07-31", 1_000.0), ("688111", "2026-08-03", 2_000.0)],
}


# ─── 恶意/损坏备份的变异（签名统一带 duck，便于往目标表补"真实键"）───


def _drop_plan(directory: Path, _duck: DuckDBStore) -> None:
    (directory / "plan.json").unlink()


def _drop_parquet(directory: Path, _duck: DuckDBStore) -> None:
    (directory / f"{_QFQ}.parquet").unlink()


def _rewrite_plan(directory: Path, mutate) -> None:
    path = directory / "plan.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    mutate(payload)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _duplicate_keys(directory: Path, _duck: DuckDBStore) -> None:
    rows = [*_MANUAL_ROWS[_RAW], _MANUAL_ROWS[_RAW][0]]
    for table in TABLES:
        _write_parquet(directory / f"{table}.parquet", rows)
    _rewrite_plan(
        directory,
        lambda payload: payload["tables"].__setitem__(_RAW, _plan_entry(rows)),
    )


def _outside_key(directory: Path, _duck: DuckDBStore) -> None:
    rows = [*_MANUAL_ROWS[_RAW], ("999999", "2026-07-31", 3_000.0)]
    _write_parquet(directory / f"{_RAW}.parquet", rows)
    _rewrite_plan(
        directory,
        lambda payload: payload["tables"].__setitem__(_RAW, _plan_entry(rows)),
    )


def _plan_row_drift(directory: Path, _duck: DuckDBStore) -> None:
    def mutate(payload: dict) -> None:
        entry = payload["tables"][_RAW]
        entry["items"][0]["rows"] += 1
        entry["row_count"] += 1

    _rewrite_plan(directory, mutate)


def _malicious_table(directory: Path, _duck: DuckDBStore) -> None:
    def mutate(payload: dict) -> None:
        payload["tables"]["indicator_snapshot; DROP TABLE price_daily_raw"] = {
            "stock_count": 0,
            "row_count": 0,
            "guarded_rows": 0,
            "items": [],
            "skipped": [],
        }

    _rewrite_plan(directory, mutate)


def _plan_duplicate_codes(directory: Path, _duck: DuckDBStore) -> None:
    """计划 codes 不唯一（同一 code 拆成两条，总数仍对）→ 结构校验必须拒绝。"""

    def mutate(payload: dict) -> None:
        entry = payload["tables"][_RAW]
        entry["items"] = [
            {"stock_code": "688111", "boundary": "2026-07-31", "rows": 1},
            {"stock_code": "688111", "boundary": "2026-08-03", "rows": 1},
        ]
        entry["stock_count"] = 2
        entry["row_count"] = 2

    _rewrite_plan(directory, mutate)


def _invalid_boundary(directory: Path, _duck: DuckDBStore) -> None:
    """plan.json 的 boundary 不是真实日期 → 结构校验必须拒绝（不得带进比较）。"""

    def mutate(payload: dict) -> None:
        payload["tables"][_RAW]["items"][0]["boundary"] = "2026-02-30"

    _rewrite_plan(directory, mutate)


def _boundary_int(directory: Path, _duck: DuckDBStore) -> None:
    """boundary 写成 int 20260731：旧实现 str() 后 date.fromisoformat 会接受。"""

    def mutate(payload: dict) -> None:
        payload["tables"][_RAW]["items"][0]["boundary"] = 20260731

    _rewrite_plan(directory, mutate)


def _boundary_none(directory: Path, _duck: DuckDBStore) -> None:
    """boundary 写成 JSON null：旧实现 str(None) 得到 'None' 后裸 ValueError。"""

    def mutate(payload: dict) -> None:
        payload["tables"][_RAW]["items"][0]["boundary"] = None

    _rewrite_plan(directory, mutate)


def _null_trade_date(directory: Path, _duck: DuckDBStore) -> None:
    """真实 parquet 的 trade_date 列里混入 NULL：行数/键集都对，只有日期是 NULL。"""
    for table in TABLES:
        _write_parquet_with_null_trade_date(directory / f"{table}.parquet")


def _backup_code_outside_plan(directory: Path, duck: DuckDBStore) -> None:
    """总行数不变，但备份换成计划外的真实股票（目标表里本来就有它的键）。

    旧校验只看"总行数 == 计划"和"备份键在目标表中存在"，这组反例两项都满足：
    688222 是库里真实存在的股票，只是 plan.json 里没有它。
    """
    outside_rows = [
        ("688222", "2026-07-31", 1_000.0),
        ("688222", "2026-08-03", 2_000.0),
    ]
    for table in TABLES:
        _write_parquet(directory / f"{table}.parquet", outside_rows)
    _seed_rows(duck, {table: outside_rows for table in TABLES})


def _per_stock_row_drift(directory: Path, duck: DuckDBStore) -> None:
    """总行数不变，但计划把行数拆给另一只股票 → 逐股行数必须不一致。

    计划：688111=1 行 + 689009=1 行；备份：688111=2 行。总数都是 2，
    目标表里 688111 的键也都在 —— 只有逐股 items 校验能发现。
    """
    _seed_rows(duck, {_RAW: [("689009", "2026-07-31", 1_000.0)]})

    def mutate(payload: dict) -> None:
        entry = payload["tables"][_RAW]
        entry["items"] = [
            {"stock_code": "688111", "boundary": "2026-07-31", "rows": 1},
            {"stock_code": "689009", "boundary": "2026-07-31", "rows": 1},
        ]
        entry["stock_count"] = 2

    _rewrite_plan(directory, mutate)


def _row_before_boundary(directory: Path, duck: DuckDBStore) -> None:
    """同 code 同 rows，但有一行早于 boundary（总数、逐股行数都对）。"""
    rows = [("688111", "2026-07-30", 1_000.0), ("688111", "2026-08-04", 3_000.0)]
    for table in TABLES:
        _write_parquet(directory / f"{table}.parquet", rows)
    _seed_rows(duck, {table: rows for table in TABLES})


def _replace_backup_rows(
    directory: Path, rows: list[tuple[str, str, float | None]]
) -> None:
    for table in TABLES:
        _write_parquet(directory / f"{table}.parquet", rows)


def _null_volume(directory: Path, _duck: DuckDBStore) -> None:
    _replace_backup_rows(
        directory,
        [("688111", "2026-07-31", None), ("688111", "2026-08-03", 2_000.0)],
    )


def _non_finite_rows(value: float) -> list[tuple[str, str, float | None]]:
    return [("688111", "2026-07-31", value), ("688111", "2026-08-03", 2_000.0)]


def _nan_volume(directory: Path, _duck: DuckDBStore) -> None:
    _replace_backup_rows(directory, _non_finite_rows(float("nan")))


def _positive_infinity_volume(directory: Path, _duck: DuckDBStore) -> None:
    _replace_backup_rows(directory, _non_finite_rows(float("inf")))


def _negative_infinity_volume(directory: Path, _duck: DuckDBStore) -> None:
    _replace_backup_rows(directory, _non_finite_rows(float("-inf")))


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


def test_restore_tolerates_zero_row_plan_items(
    duckdb_store, repair_env: Path, tmp_path: Path
) -> None:
    """rows=0（全部被成交额自检保护）的股票允许没有备份行。"""
    assert repair_env.name == "backup"
    _seed_manual_db(duckdb_store)
    directory = _write_backup(tmp_path / "zero-row-plan", _MANUAL_ROWS)

    def add_zero_row_item(payload: dict) -> None:
        for table in TABLES:
            entry = payload["tables"][table]
            entry["items"].append(
                {
                    "stock_code": "689009",
                    "boundary": "2026-07-31",
                    "rows": 0,
                    "reason": "all-guarded",
                    "guarded_rows": 2,
                }
            )
            entry["stock_count"] += 1

    _rewrite_plan(directory, add_zero_row_item)
    assert _restore(directory) == 0
    for table in TABLES:
        volumes = _volumes(duckdb_store, table)
        assert volumes[("688111", "2026-07-31")] == pytest.approx(1_000.0)
        assert volumes[("688111", "2026-08-03")] == pytest.approx(2_000.0)


def test_restore_accepts_zero_volume_rows(
    duckdb_store, repair_env: Path, tmp_path: Path
) -> None:
    """零 volume 是合法数据（停牌/无成交），不能被误当成非有限值拒绝。"""
    assert repair_env.name == "backup"
    _seed_manual_db(duckdb_store)
    zero_rows: dict[str, list[tuple[str, str, float | None]]] = {
        table: [("688111", "2026-07-31", 0.0), ("688111", "2026-08-03", 2_000.0)]
        for table in TABLES
    }
    directory = _write_backup(tmp_path / "zero-volume", zero_rows)
    assert _restore(directory) == 0
    for table in TABLES:
        volumes = _volumes(duckdb_store, table)
        assert volumes[("688111", "2026-07-31")] == 0.0
        assert volumes[("688111", "2026-08-03")] == pytest.approx(2_000.0)


# ─── 日期/类型窄口：boundary 与备份 MIN(trade_date) 共享同一个校验 ────


def test_restore_date_validator_is_shared_and_strict() -> None:
    """唯一日期入口：扩展/紧凑 ISO 通过；NULL/int/bool/timestamp 全拒绝。"""
    assert _restore_date("2026-07-31", label="boundary") == date(2026, 7, 31)
    assert _restore_date("20260731", label="boundary") == date(2026, 7, 31)
    assert _restore_date(date(2026, 7, 31), label="boundary") == date(2026, 7, 31)
    for bad in (
        None,  # NULL/None：旧实现会 str() 成 'None'
        20260731,  # int：旧实现 str() 后正好是紧凑 ISO，Python 3.11+ 接受
        20260731.0,
        True,
        datetime(2026, 7, 31, 0, 0, 0),  # datetime 是 date 子类，必须显式拒绝
        "2026-07-31T00:00:00",  # 不规则 timestamp
        "2026-07-31 00:00:00",
        "2026-W31-5",  # 合法 ISO，但不是本脚本约定的交易日格式
        "2026-02-30",
        "None",
        "",
    ):
        with pytest.raises(RestoreIntegrityError, match="不是"):
            _restore_date(bad, label="boundary")


def test_backup_code_stats_keeps_date_values_out_of_string_space(
    tmp_path: Path,
) -> None:
    """``_backup_code_stats`` 必须返回真实 date / None，不能先 CAST+str()。"""
    source = tmp_path / "dated.parquet"
    _write_parquet(
        source, [("688111", "2026-07-31", 1.0), ("688111", "2026-08-03", 2.0)]
    )
    all_null = tmp_path / "all-null-dates.parquet"
    _write_parquet_date_values(all_null, [None, None])
    conn = duckdb.connect()
    try:
        assert _backup_code_stats(conn, source) == {"688111": (2, date(2026, 7, 31))}
        assert _backup_code_stats(conn, all_null) == {"688111": (2, None)}
    finally:
        conn.close()


def test_assert_backup_plan_null_min_trade_date_is_restore_integrity_error(
    tmp_path: Path,
) -> None:
    """反向断言（旧实现失败点）：NULL MIN(trade_date) 不得再抛裸 ValueError。

    旧实现 ``date.fromisoformat(str(min_date))`` 收到 ``'None'`` → ``ValueError``
    穿出 ``main``（exit 1）；本用例要求显式的 ``RestoreIntegrityError``（exit 4）。
    """
    source = tmp_path / "null-min-date.parquet"
    _write_parquet_date_values(source, [None, None])
    plan = RestoreTablePlan(
        table=_RAW,
        stock_count=1,
        row_count=2,
        items=(RestoreItem(stock_code="688111", boundary=date(2026, 7, 31), rows=2),),
    )
    conn = duckdb.connect()
    try:
        with pytest.raises(RestoreIntegrityError, match="trade_date"):
            _assert_backup_matches_restore_plan(conn, _RAW, source, plan)
    finally:
        conn.close()


def test_restore_accepts_compact_plan_boundary_and_restores(
    duckdb_store, repair_env: Path, tmp_path: Path
) -> None:
    """既有 compact ISO boundary（YYYYMMDD）不突然失效，canonicalize 后按日期比较。"""
    assert repair_env.name == "backup"
    _seed_manual_db(duckdb_store)
    directory = _write_backup(tmp_path / "compact-boundary", _MANUAL_ROWS)

    def to_compact(payload: dict) -> None:
        for table in TABLES:
            payload["tables"][table]["items"][0]["boundary"] = "20260731"

    _rewrite_plan(directory, to_compact)
    assert _restore(directory) == 0
    for table in TABLES:
        volumes = _volumes(duckdb_store, table)
        assert volumes[("688111", "2026-07-31")] == pytest.approx(1_000.0)
        assert volumes[("688111", "2026-08-03")] == pytest.approx(2_000.0)


def test_compact_cli_since_generates_canonical_plan_and_restores(
    duckdb_store, repair_env: Path
) -> None:
    """``--since 20260731`` 与 ``2026-07-31`` 等价：写进 plan 的是 canonical 日期。

    旧实现接受紧凑写法但字符串序比较错位（``'2026-07-31' < '20260731'``），
    会静默算出 0 行、不写备份也不修复。
    """
    _seed_star_rows(duckdb_store)
    assert (
        repair_main(["--backup-root", str(repair_env), "--yes", "--since", "20260731"])
        == 0
    )
    backups = sorted(repair_env.glob("maintenance-backup-star-volume-*"))
    assert len(backups) == 1
    plan = json.loads((backups[0] / "plan.json").read_text(encoding="utf-8"))
    assert plan["options"]["since"] == "2026-07-31"
    assert plan["tables"][_RAW]["items"][0]["boundary"] == "2026-07-31"
    fixed = _volumes(duckdb_store, _RAW)
    assert fixed[("688111", "2026-07-31")] == pytest.approx(28_736_925.0)
    assert fixed[("688111", "2026-08-03")] == pytest.approx(28_012_345.0)
    assert _restore(backups[0]) == 0
    _assert_volumes(_volumes(duckdb_store, _RAW), _ORIGINAL)
    _assert_volumes(_volumes(duckdb_store, _QFQ), _ORIGINAL)


def test_compact_since_yields_same_plan_as_extended_iso() -> None:
    """紧凑/扩展 ``--since`` 必须产出同一个计划（含 boundary 与 rows）。"""
    series = {
        "688111": [
            Bar("2026-07-30", 1_000_000.0, None, 10.0),
            Bar("2026-07-31", 280_000_000.0, None, 10.0),
            Bar("2026-08-03", 275_000_000.0, None, 10.0),
        ]
    }
    circ = {"688111": 1_000_000_000.0}
    extended = build_table_plan(_RAW, series, circ, Options(since="2026-07-31"))
    compact = build_table_plan(_RAW, series, circ, Options(since="20260731"))
    assert Options(since="20260731").since == "2026-07-31"
    assert [item.as_dict(_RAW) for item in compact.items] == [
        item.as_dict(_RAW) for item in extended.items
    ]
    assert [item.boundary for item in extended.items] == ["2026-07-31"]


def test_options_since_keeps_valid_iso_and_rejects_non_strings() -> None:
    """CLI ``--since``：合法扩展/紧凑 ISO 保留语义，非法类型/格式是参数错误。"""
    assert Options(since="2026-07-31").since == "2026-07-31"
    assert Options(since="20260731").since == "2026-07-31"
    for bad in (
        None,
        20260731,
        True,
        "2026-07-31T00:00:00",
        "2026-02-30",
    ):
        with pytest.raises(ValueError, match="since"):
            Options(since=bad)


# ─── 非有限 volume：写前硬拒绝（真实 DuckDB SQL 的检测函数）──────────


def test_non_finite_volume_detection_uses_real_duckdb_sql(tmp_path: Path) -> None:
    """最小独立 fixture 证明检测函数的选择：isnan/isinf 覆盖 NaN/±Inf，
    零与 NULL 不算非有限；同时证明 ``IS DISTINCT FROM`` 兜不住 NaN。
    """
    source = tmp_path / "mixed-volume.parquet"
    _write_parquet(
        source,
        [
            ("688111", "2026-07-31", float("nan")),
            ("688111", "2026-08-01", float("inf")),
            ("688111", "2026-08-03", float("-inf")),
            ("688111", "2026-08-04", 0.0),
            ("688111", "2026-08-05", None),
        ],
    )
    conn = duckdb.connect()
    try:
        assert _non_finite_volume_count(conn, source) == 3
        nan_equal = conn.execute(
            "SELECT CAST('NaN' AS DOUBLE) IS DISTINCT FROM CAST('NaN' AS DOUBLE)"
        ).fetchone()[0]
        assert nan_equal is False, "DuckDB 里 NaN 与自身相等，逐值复查兜不住 NaN"
    finally:
        conn.close()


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
        pytest.param(_plan_duplicate_codes, "stock_code 重复", id="duplicate-plan-codes"),
        pytest.param(_invalid_boundary, "boundary 不是", id="invalid-boundary"),
        pytest.param(_boundary_int, "boundary 不是", id="boundary-int-not-string"),
        pytest.param(_boundary_none, "boundary 不是", id="boundary-null"),
        pytest.param(_null_trade_date, "trade_date 为空", id="null-trade-date"),
        pytest.param(
            _backup_code_outside_plan, "不在 plan.json 的 items", id="backup-code-outside-plan"
        ),
        pytest.param(_per_stock_row_drift, "逐股行数", id="per-stock-row-drift"),
        pytest.param(_row_before_boundary, "boundary", id="row-before-boundary"),
        pytest.param(_null_volume, "volume 为空", id="null-volume"),
        pytest.param(_nan_volume, "NaN/±Inf", id="nan-volume"),
        pytest.param(_positive_infinity_volume, "NaN/±Inf", id="positive-inf-volume"),
        pytest.param(_negative_infinity_volume, "NaN/±Inf", id="negative-inf-volume"),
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
    directory = _write_backup(tmp_path / "manual-backup", _MANUAL_ROWS)
    mutate(directory, duckdb_store)
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    caplog.set_level(logging.ERROR, logger="repair_star_volume_x100")
    assert _restore(directory) == 4
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before, "任何校验失败都必须整体回滚，旧值一行不动"
    messages = [record.getMessage() for record in caplog.records]
    assert any(expected_message in message for message in messages), messages


def test_restore_rejects_schemabad_backup_and_keeps_old_values(
    duckdb_store,
    repair_env: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert repair_env.name == "backup"
    _seed_manual_db(duckdb_store)
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    directory = _write_backup(tmp_path / "schema-bad", _MANUAL_ROWS)
    _write_parquet_with_text_volume(
        directory / f"{_RAW}.parquet",
        [("688111", "2026-07-31", "1000"), ("688111", "2026-08-03", "2000")],
    )
    caplog.set_level(logging.ERROR, logger="repair_star_volume_x100")
    assert _restore(directory) == 4
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before
    messages = [record.getMessage() for record in caplog.records]
    assert any("VARCHAR" in message and "volume" in message for message in messages), messages


# ─── 错误 UPDATE / SQL 异常 / 写锁异常：可观测且不吞 ──────────────────


def test_wrong_restore_update_with_correct_count_rolls_back(
    duckdb_store,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """UPDATE 命中行数正确、但写进去的值是错的 → 逐值复查必须发现并整体回滚。"""
    assert repair_env.name == "backup"
    _seed_manual_db(duckdb_store)
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    directory = _write_backup(tmp_path / "wrong-update", _MANUAL_ROWS)
    wrong_sql = (
        "UPDATE price_daily_raw AS t SET volume = r.volume + 1 "
        "FROM read_parquet(?) r "
        "WHERE t.stock_code = r.stock_code AND t.trade_date = r.trade_date"
    )
    monkeypatch.setattr(repair_module, "_RESTORE_UPDATE_SQL_RAW", wrong_sql)
    caplog.set_level(logging.ERROR, logger="repair_star_volume_x100")
    assert _restore(directory) == 4
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before, "计数正确但值错误的 UPDATE 也必须在同一事务里回滚"
    messages = [record.getMessage() for record in caplog.records]
    assert any("恢复后复查失败" in message for message in messages), messages


def test_restore_does_not_swallow_sql_errors(
    duckdb_store, repair_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SQL 异常必须原样抛出（不能被包装成 exit 3/4 或静默成功）。"""
    assert repair_env.name == "backup"
    _seed_manual_db(duckdb_store)
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    directory = _write_backup(tmp_path / "sql-error", _MANUAL_ROWS)
    monkeypatch.setattr(
        repair_module,
        "_RESTORE_UPDATE_SQL_RAW",
        "UPDATE price_daily_raw AS t SET volume = FROM read_parquet(?) r",
    )
    with pytest.raises(duckdb.ParserException):
        _restore(directory)
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before


def test_apply_does_not_swallow_sql_errors(
    duckdb_store, repair_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """修复路径的 except 只允许捕获写锁异常：SQL 错误必须原样抛出并回滚。"""
    assert repair_env.name == "backup"
    _seed_star_rows(duckdb_store)
    paths = resolve_and_validate_paths()
    store = DuckDBStore(paths=paths)
    options = Options(since=DEFAULT_SINCE)
    plans = build_plan(store, options)
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    monkeypatch.setattr(
        repair_module,
        "_APPLY_SQL_RAW",
        "UPDATE price_daily_raw AS t SET volume = FROM _star_fix_price_daily_raw",
    )
    with pytest.raises(duckdb.ParserException):
        apply_plan(
            store,
            paths,
            plans,
            options=options,
            backup_root=repair_env,
            recompute_avg_volume=False,
        )
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before


def _patch_transaction_to_raise(
    monkeypatch: pytest.MonkeyPatch, error_cls: type[BaseException]
) -> None:
    """把 ``DuckDBStore.transaction`` 换成真实写锁异常（不等待 30s 真实超时）。"""

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise error_cls("模拟别的写者持库")

    monkeypatch.setattr(DuckDBStore, "transaction", _raise)


@pytest.mark.parametrize(
    ("error_cls", "expected_message"),
    [
        pytest.param(UpdateLockError, "更新锁", id="update-lock"),
        pytest.param(DuckDBWriteLockError, "DuckDB 写锁", id="duckdb-write-lock"),
    ],
)
def test_restore_lock_contention_exits_3(
    duckdb_store,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    error_cls,
    expected_message: str,
) -> None:
    """两种真实写锁异常走同一条可观测失败路径：exit 3、旧值不动、无裸 traceback。"""
    assert repair_env.name == "backup"
    _seed_manual_db(duckdb_store)
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    directory = _write_backup(tmp_path / "locked-backup", _MANUAL_ROWS)
    _patch_transaction_to_raise(monkeypatch, error_cls)
    caplog.set_level(logging.ERROR, logger="repair_star_volume_x100")
    with pytest.raises(SystemExit) as excinfo:
        _restore(directory)
    assert excinfo.value.code == 3
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before
    messages = [record.getMessage() for record in caplog.records]
    assert any("持库" in message and expected_message in message for message in messages), messages


@pytest.mark.parametrize(
    ("error_cls", "expected_message"),
    [
        pytest.param(UpdateLockError, "更新锁", id="update-lock"),
        pytest.param(DuckDBWriteLockError, "DuckDB 写锁", id="duckdb-write-lock"),
    ],
)
def test_apply_lock_contention_exits_3(
    duckdb_store,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_cls,
    expected_message: str,
) -> None:
    _seed_star_rows(duckdb_store)
    paths = resolve_and_validate_paths()
    store = DuckDBStore(paths=paths)
    options = Options(since=DEFAULT_SINCE)
    plans = build_plan(store, options)
    assert [plan.row_count for plan in plans] == [2, 2]
    before = {table: _volumes(duckdb_store, table) for table in TABLES}
    _patch_transaction_to_raise(monkeypatch, error_cls)
    caplog.set_level(logging.ERROR, logger="repair_star_volume_x100")
    with pytest.raises(SystemExit) as excinfo:
        apply_plan(
            store,
            paths,
            plans,
            options=options,
            backup_root=repair_env,
            recompute_avg_volume=False,
        )
    assert excinfo.value.code == 3
    after = {table: _volumes(duckdb_store, table) for table in TABLES}
    assert after == before
    messages = [record.getMessage() for record in caplog.records]
    assert any("持库" in message and expected_message in message for message in messages), messages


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


# ─── 备份目录：真实 TEST paths 上下文 + 唯一/不覆盖 + 缺省拒绝 ─────────


def _snapshot_tree(root: Path) -> tuple[list[str], str | None]:
    """记录目录树（仅临时 scratch）：条目名 + 哨兵 raw 字节哈希。"""
    if not root.exists():
        return [], None
    entries = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
    sentinel = root / "valuable-formal.bin"
    digest = hashlib.sha256(sentinel.read_bytes()).hexdigest() if sentinel.is_file() else None
    return entries, digest


def test_backup_dir_is_unique_per_attempt(
    tmp_path: Path, database_paths: DatabasePathSet
) -> None:
    _assert_isolated_test_paths(database_paths)
    root = tmp_path / "backups"
    first = _backup_dir(root, paths=database_paths)
    (first / "plan.json").write_text("{}", encoding="utf-8")
    second = _backup_dir(root, paths=database_paths)
    third = _backup_dir(root, paths=database_paths)
    assert len({first, second, third}) == 3
    for path in (first, second, third):
        assert path.is_dir()
        assert _BACKUP_NAME.fullmatch(path.name), path.name
    assert (first / "plan.json").read_text(encoding="utf-8") == "{}", "旧文件只增不删"


def test_backup_dir_is_unique_within_same_second(
    tmp_path: Path, database_paths: DatabasePathSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """冻结时钟到同一秒：旧实现会返回同一个目录（exist_ok=True），新实现必须唯一。"""
    _assert_isolated_test_paths(database_paths)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206 - 与 datetime.now 签名一致
            return cls(2026, 12, 13, 12, 0, 0)

    monkeypatch.setattr(repair_module, "datetime", _FixedDateTime)
    root = tmp_path / "frozen-backups"
    first = _backup_dir(root, paths=database_paths)
    second = _backup_dir(root, paths=database_paths)
    assert first != second
    assert first.is_dir() and second.is_dir()
    for path in (first, second):
        assert _BACKUP_NAME.fullmatch(path.name), path.name


def test_backup_dir_retries_on_name_collision(
    tmp_path: Path, database_paths: DatabasePathSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一秒 + 同一随机后缀 = 目录名碰撞：必须换后缀重试，绝不覆盖既有目录。"""
    _assert_isolated_test_paths(database_paths)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206 - 与 datetime.now 签名一致
            return cls(2026, 12, 13, 12, 0, 0)

    class _FakeUuid:
        def __init__(self, hex_value: str) -> None:
            self.hex = hex_value

    suffixes = iter(["aaaaaaaaaaaa", "aaaaaaaaaaaa", "bbbbbbbbbbbb"])
    monkeypatch.setattr(repair_module, "datetime", _FixedDateTime)
    monkeypatch.setattr(repair_module.uuid, "uuid4", lambda: _FakeUuid(next(suffixes)))
    root = tmp_path / "collision-backups"
    first = _backup_dir(root, paths=database_paths)
    second = _backup_dir(root, paths=database_paths)
    assert first != second
    assert first.name.endswith("aaaaaaaaaaaa")
    assert second.name.endswith("bbbbbbbbbbbb")
    assert first.is_dir() and second.is_dir()


def test_backup_dir_bounded_64_collisions_never_overwrite(
    tmp_path: Path, database_paths: DatabasePathSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续 64 个候选名都碰撞：必须有界失败，既有目录字节/条目原样保留。"""
    _assert_isolated_test_paths(database_paths)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206 - 与 datetime.now 签名一致
            return cls(2026, 12, 13, 12, 0, 0)

    class _FakeUuid:
        def __init__(self, hex_value: str) -> None:
            self.hex = hex_value

    monkeypatch.setattr(repair_module, "datetime", _FixedDateTime)
    monkeypatch.setattr(
        repair_module.uuid, "uuid4", lambda: _FakeUuid("cccccccccccc")
    )
    root = tmp_path / "bounded-backups"
    existing = root / "maintenance-backup-star-volume-20261213_120000-cccccccccccc"
    existing.mkdir(parents=True)
    (existing / "plan.json").write_text("OLD-KEEP", encoding="utf-8")
    before = _snapshot_tree(root)

    with pytest.raises(PathIsolationError, match="连续 64 个候选已存在"):
        _backup_dir(root, paths=database_paths)

    assert _snapshot_tree(root) == before
    assert (existing / "plan.json").read_text(encoding="utf-8") == "OLD-KEEP"
    assert sorted(path.name for path in root.iterdir()) == [existing.name]


def test_backup_dir_without_paths_fails_closed_and_creates_nothing(
    tmp_path: Path, database_paths: DatabasePathSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧 API _backup_dir(root) 不再把 root 自授权成 run_root/project_root。"""
    run_root = _assert_isolated_test_paths(database_paths)
    project = tmp_path / "scratch-project"
    data = project / "data"
    nested = data / "nested"
    nested.mkdir(parents=True)
    sentinel = data / "valuable-formal.bin"
    sentinel.write_bytes(b"FORMAL-DATA-SENTINEL")
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "valuable-outside.bin").write_bytes(b"OUTSIDE-KEEP")
    monkeypatch.setattr(repair_module, "PROJECT_ROOT", project)
    before = {
        "project": _snapshot_tree(project),
        "data": _snapshot_tree(data),
        "nested": _snapshot_tree(nested),
        "outside": _snapshot_tree(outside),
        "run_root": _snapshot_tree(run_root),
    }
    try:
        for root in (project, data, nested, outside, run_root):
            with pytest.raises(PathIsolationError, match="缺少已验证路径上下文"):
                _backup_dir(root)
        after = {
            "project": _snapshot_tree(project),
            "data": _snapshot_tree(data),
            "nested": _snapshot_tree(nested),
            "outside": _snapshot_tree(outside),
            "run_root": _snapshot_tree(run_root),
        }
        assert after == before
        assert not (project / ".planning").exists()
        assert not any(project.rglob("maintenance-backup-star-volume-*"))
    finally:
        shutil.rmtree(outside, ignore_errors=True)


def test_backup_dir_with_paths_rejects_formal_data_root_and_descendant(
    tmp_path: Path, database_paths: DatabasePathSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 TEST paths + scratch project：project/data 与 data/nested 都不得创建。"""
    _assert_isolated_test_paths(database_paths)
    project = tmp_path / "scratch-project"
    data = project / "data"
    nested = data / "nested"
    nested.mkdir(parents=True)
    sentinel = data / "valuable-formal.bin"
    sentinel.write_bytes(b"FORMAL-DATA-SENTINEL")
    monkeypatch.setattr(repair_module, "PROJECT_ROOT", project)
    assert canonicalize_path(project) != canonicalize_path(Path(__file__).resolve().parents[2])
    before_data = _snapshot_tree(data)
    before_nested = _snapshot_tree(nested)

    for root in (data, nested):
        with pytest.raises(PathIsolationError, match="正式 data 根"):
            _backup_dir(root, paths=database_paths)

    assert _snapshot_tree(data) == before_data
    assert _snapshot_tree(nested) == before_nested
    assert not (project / ".planning").exists()
    assert not any(project.rglob("maintenance-backup-star-volume-*"))


def test_backup_dir_with_paths_allows_planning_root(
    tmp_path: Path, database_paths: DatabasePathSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """root=<scratch project>/.planning 经真实 TEST paths 合法，命名/唯一性保持。"""
    _assert_isolated_test_paths(database_paths)
    project = tmp_path / "scratch-project"
    planning = project / ".planning"
    monkeypatch.setattr(repair_module, "PROJECT_ROOT", project)

    first = _backup_dir(planning, paths=database_paths)
    second = _backup_dir(planning, paths=database_paths)
    assert first != second
    for path in (first, second):
        assert path.is_dir()
        assert _BACKUP_NAME.fullmatch(path.name), path.name
        assert path.parent == planning
    assert canonicalize_path(project) != canonicalize_path(Path(__file__).resolve().parents[2])


def test_two_restores_get_independent_guard_dirs(
    duckdb_store, repair_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一秒内两次 restore：各自的 pre-restore guard 文件必须落在独立目录。"""
    _seed_star_rows(duckdb_store)
    assert repair_main(["--backup-root", str(repair_env), "--yes"]) == 0
    backups = sorted(repair_env.glob("maintenance-backup-star-volume-*"))
    assert len(backups) == 1
    backup = backups[0]
    original_plan = (backup / "plan.json").read_bytes()
    original_raw = (backup / f"{_RAW}.parquet").read_bytes()
    original_qfq = (backup / f"{_QFQ}.parquet").read_bytes()

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206 - 与 datetime.now 签名一致
            return cls(2026, 12, 13, 12, 0, 0)

    monkeypatch.setattr(repair_module, "datetime", _FixedDateTime)
    assert _restore(backup) == 0
    assert _restore(backup) == 0
    guard_dirs = sorted({path.parent for path in repair_env.rglob("*.before-restore.parquet")})
    assert len(guard_dirs) == 2, "两次 restore 不得复用/覆盖同一 guard 目录"
    for guard_dir in guard_dirs:
        assert (guard_dir / f"{_RAW}.before-restore.parquet").is_file()
        assert (guard_dir / f"{_QFQ}.before-restore.parquet").is_file()
    # 原备份（plan + parquet）没被覆盖或删除
    assert (backup / "plan.json").read_bytes() == original_plan
    assert (backup / f"{_RAW}.parquet").read_bytes() == original_raw
    assert (backup / f"{_QFQ}.parquet").read_bytes() == original_qfq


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


# ─── task-240：indicator_snapshot.avg_volume 的同事务同 cohort 事前备份 ──────

_AVG_ARTIFACT = _INDICATOR_ARTIFACT

#: 写前 avg_volume 旧值（cohort 内 688111 的两期；修复后必须被 /100）。
_AVG_BEFORE: dict[tuple[str, str], float] = {
    ("688111", "2026-06-30"): 2_873_692_500.0,
    ("688111", "2026-09-30"): 2_801_234_500.0,
}


def _seed_avg_context(duck: DuckDBStore) -> None:
    """给 688111 补流通股本 + indicator_snapshot 写前值（含 NULL 行与 cohort 外股票）。"""
    with duck.write_connection() as conn:
        conn.execute(
            """INSERT INTO stock_meta (stock_code, name, exchange, circ_shares)
               VALUES ('688111', '金山办公', 'SSE', 10000000000.0)"""
        )
        conn.executemany(
            """INSERT INTO indicator_snapshot (stock_code, report_date, avg_volume)
               VALUES (?, CAST(? AS DATE), ?)""",
            [
                ("688111", "2026-06-30", 2_873_692_500.0),
                ("688111", "2026-09-30", 2_801_234_500.0),
                ("688111", "2026-12-31", None),
                ("600519", "2026-09-30", 1_234_500.0),
            ],
        )


def _avg_rows(duck: DuckDBStore) -> dict[tuple[str, str], float | None]:
    rows = duck.read_query(
        """SELECT stock_code, CAST(report_date AS VARCHAR) AS d, avg_volume
           FROM indicator_snapshot ORDER BY stock_code, d"""
    )
    return {
        (str(row["stock_code"]), str(row["d"])): (
            None if row["avg_volume"] is None else float(row["avg_volume"])
        )
        for row in rows
    }


def _artifact_rows(path: Path) -> list[tuple[str, str, float]]:
    conn = duckdb.connect()
    try:
        return [
            (str(row[0]), str(row[1]), float(row[2]))
            for row in conn.execute(
                """SELECT stock_code, CAST(report_date AS VARCHAR), avg_volume
                   FROM read_parquet(?) ORDER BY stock_code, report_date""",
                [str(path)],
            ).fetchall()
        ]
    finally:
        conn.close()


def _artifact_columns(path: Path) -> list[str]:
    conn = duckdb.connect()
    try:
        return [
            str(row[0])
            for row in conn.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()
        ]
    finally:
        conn.close()


def _apply_with_avg(
    duck: DuckDBStore, repair_env: Path, *, recompute: bool = True
) -> tuple[Path, list[TablePlan]]:
    paths = resolve_and_validate_paths()
    store = DuckDBStore(paths=paths)
    options = Options(since=DEFAULT_SINCE)
    plans = build_plan(store, options)
    assert [plan.row_count for plan in plans] == [2, 2]
    directory = apply_plan(
        store,
        paths,
        plans,
        options=options,
        backup_root=repair_env,
        recompute_avg_volume=recompute,
    )
    return directory, list(plans)


def test_apply_backs_up_indicator_avg_volume_before_any_dml(
    duckdb_store, repair_env: Path
) -> None:
    """第三份 artifact：写前 avg_volume 真实值、cohort 同界、且先于所有 UPDATE。"""
    _seed_star_rows(duckdb_store)
    _seed_avg_context(duckdb_store)
    before = _avg_rows(duckdb_store)
    directory, _plans = _apply_with_avg(duckdb_store, repair_env)

    artifact = directory / _AVG_ARTIFACT
    assert artifact.is_file()
    # 真实内容（不只是 schema）：cohort 内的两期写前值逐值可读，且带 report_date 等列
    columns = _artifact_columns(artifact)
    for column in ("stock_code", "report_date", "avg_volume"):
        assert column in columns, columns
    assert len(columns) > 3, "备份必须是整行快照，而不是只挑三列"
    assert _artifact_rows(artifact) == [
        ("688111", "2026-06-30", 2_873_692_500.0),
        ("688111", "2026-09-30", 2_801_234_500.0),
    ]

    # 写后：cohort 内非空行按原 100 因子改；NULL 行与 cohort 外股票一行不动
    after = _avg_rows(duckdb_store)
    for key, value in _AVG_BEFORE.items():
        assert after[key] == pytest.approx(value / 100.0), key
    assert after[("688111", "2026-12-31")] is None
    assert after[("600519", "2026-09-30")] == pytest.approx(
        before[("600519", "2026-09-30")]
    )


def test_indicator_backup_is_taken_inside_the_lock_not_from_plan_time(
    duckdb_store, repair_env: Path
) -> None:
    """plan→lock 窗口里新插入的 indicator 行必须进备份（锁内现读，不是锁外旧值）。"""
    _seed_star_rows(duckdb_store)
    _seed_avg_context(duckdb_store)
    paths = resolve_and_validate_paths()
    store = DuckDBStore(paths=paths)
    options = Options(since=DEFAULT_SINCE)
    plans = build_plan(store, options)
    # 计划已生成、尚未取锁：真实写连接插入同一 cohort 的新报告期
    with duckdb_store.write_connection() as conn:
        conn.execute(
            """INSERT INTO indicator_snapshot (stock_code, report_date, avg_volume)
               VALUES ('688111', CAST('2026-03-31' AS DATE), 2_900_000_000.0)"""
        )
    directory = apply_plan(
        store,
        paths,
        plans,
        options=options,
        backup_root=repair_env,
        recompute_avg_volume=True,
    )
    rows = _artifact_rows(directory / _AVG_ARTIFACT)
    assert ("688111", "2026-03-31", 2_900_000_000.0) in rows
    assert len(rows) == 3
    after = _avg_rows(duckdb_store)
    assert after[("688111", "2026-03-31")] == pytest.approx(29_000_000.0)


def test_avg_update_failure_rolls_back_every_table_and_keeps_artifact(
    duckdb_store,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """avg UPDATE 已执行后抛异常：raw/qfq 与 indicator 全部回滚，锁/租约释放，旧值仍在文件里。"""
    from app.core.storage.update_lock import exclusive_update

    _seed_star_rows(duckdb_store)
    _seed_avg_context(duckdb_store)
    before_avg = _avg_rows(duckdb_store)
    before_price = {table: _volumes(duckdb_store, table) for table in TABLES}

    real = repair_module._recompute_avg_volume

    def _boom(*args: object, **kwargs: object):
        real(*args, **kwargs)
        raise RuntimeError("模拟 avg_volume UPDATE 之后的异常")

    monkeypatch.setattr(repair_module, "_recompute_avg_volume", _boom)
    caplog.set_level(logging.INFO, logger="repair_star_volume_x100")
    paths = resolve_and_validate_paths()
    store = DuckDBStore(paths=paths)
    options = Options(since=DEFAULT_SINCE)
    plans = build_plan(store, options)
    with pytest.raises(RuntimeError, match="模拟 avg_volume"):
        apply_plan(
            store,
            paths,
            plans,
            options=options,
            backup_root=repair_env,
            recompute_avg_volume=True,
        )

    # fresh reader：三张表全部回到写前值
    fresh = DuckDBStore(paths=paths)
    assert {table: _volumes(fresh, table) for table in TABLES} == before_price
    assert _avg_rows(fresh) == before_avg
    # 锁/租约已释放：可以立刻再拿一次单写者锁
    with exclusive_update(paths.duckdb_path):
        pass
    # artifact 仍保留写前旧值（文件桥没有被回滚掉）
    artifacts = sorted(repair_env.rglob(_AVG_ARTIFACT))
    assert len(artifacts) == 1
    assert _artifact_rows(artifacts[0]) == [
        ("688111", "2026-06-30", 2_873_692_500.0),
        ("688111", "2026-09-30", 2_801_234_500.0),
    ]
    messages = [record.getMessage() for record in caplog.records]
    assert not any("完成" in message for message in messages), messages


def test_legacy_backup_dir_has_no_file_bridge_for_avg_volume(
    duckdb_store, repair_env: Path, tmp_path: Path
) -> None:
    """旧版反例：只有 plan.json + 两张价格表 parquet 时，avg 写前旧值没有任何文件桥。"""
    _seed_star_rows(duckdb_store)
    _seed_avg_context(duckdb_store)
    directory, _plans = _apply_with_avg(duckdb_store, repair_env)

    legacy = tmp_path / "legacy-backup"
    legacy.mkdir()
    for name in ("plan.json", f"{_RAW}.parquet", f"{_QFQ}.parquet"):
        shutil.copy2(directory / name, legacy / name)
    assert not (legacy / _AVG_ARTIFACT).exists()
    # 旧目录里没有任何文件含 avg_volume 列，也没有任何文件含写前旧值字节
    for path in sorted(legacy.rglob("*")):
        if path.is_file():
            assert b"2873692500" not in path.read_bytes(), path
            if path.suffix == ".parquet":
                assert "avg_volume" not in _artifact_columns(path), path

    # 真实回滚旧目录：raw/qfq 能复原，indicator 仍是 /100 后的值 —— 旧值无处可取
    assert _restore(legacy) == 0
    after = _avg_rows(duckdb_store)
    for key, value in _AVG_BEFORE.items():
        assert after[key] == pytest.approx(value / 100.0), key
    # 而新目录的第三份 artifact 仍然拿着写前旧值
    assert _artifact_rows(directory / _AVG_ARTIFACT) == [
        ("688111", "2026-06-30", 2_873_692_500.0),
        ("688111", "2026-09-30", 2_801_234_500.0),
    ]


def test_apply_without_recompute_writes_no_indicator_artifact(
    duckdb_store, repair_env: Path
) -> None:
    """默认 no-recompute 是真实契约：helper 不跑 → 不生成第三份 artifact，指标一行不动。"""
    _seed_star_rows(duckdb_store)
    _seed_avg_context(duckdb_store)
    before = _avg_rows(duckdb_store)
    directory, _plans = _apply_with_avg(duckdb_store, repair_env, recompute=False)
    assert not (directory / _AVG_ARTIFACT).exists()
    assert _avg_rows(duckdb_store) == before


def test_empty_raw_plan_skips_indicator_copy(duckdb_store, repair_env: Path) -> None:
    """cohort 为空时 helper 是 no-op：明示跳过，不造 0 行假文件。"""
    _seed_avg_context(duckdb_store)
    before = _avg_rows(duckdb_store)
    paths = resolve_and_validate_paths()
    store = DuckDBStore(paths=paths)
    options = Options(since=DEFAULT_SINCE)
    plans = [TablePlan(table=table) for table in TABLES]
    assert _indicator_cohort_codes(plans[0]) == []
    directory = apply_plan(
        store,
        paths,
        plans,
        options=options,
        backup_root=repair_env,
        recompute_avg_volume=True,
    )
    assert not (directory / _AVG_ARTIFACT).exists()
    assert _avg_rows(duckdb_store) == before


def test_all_null_avg_writes_real_zero_row_artifact(
    duckdb_store, repair_env: Path
) -> None:
    """cohort 有 code 但 avg 全 NULL：真实的 0 行 parquet（0 行 ≠ 有值）。"""
    _seed_star_rows(duckdb_store)
    with duckdb_store.write_connection() as conn:
        conn.execute(
            """INSERT INTO stock_meta (stock_code, name, exchange, circ_shares)
               VALUES ('688111', '金山办公', 'SSE', 10000000000.0)"""
        )
        conn.executemany(
            """INSERT INTO indicator_snapshot (stock_code, report_date, avg_volume)
               VALUES (?, CAST(? AS DATE), ?)""",
            [("688111", "2026-06-30", None), ("688111", "2026-09-30", None)],
        )
    directory, _plans = _apply_with_avg(duckdb_store, repair_env)
    artifact = directory / _AVG_ARTIFACT
    assert artifact.is_file()
    assert _artifact_rows(artifact) == []
    assert _avg_rows(duckdb_store) == {
        ("688111", "2026-06-30"): None,
        ("688111", "2026-09-30"): None,
    }


def test_indicator_cohort_codes_rejects_non_six_digit_codes() -> None:
    plan = TablePlan(table=_RAW)
    plan.items.append(
        repair_module.FixItem(
            stock_code="688111' OR '1'='1",
            boundary=DEFAULT_SINCE,
            rows=0,
            reason="ratio",
            ratio=None,
            pre_median=None,
            post_median=1.0,
            pre_turnover=None,
            post_turnover=None,
        )
    )
    with pytest.raises(ValueError, match="非法 stock_code"):
        _indicator_cohort_codes(plan)
