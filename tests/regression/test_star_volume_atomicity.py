"""reports/211 task-206：科创板成交量跨表联动 + 终检的真实事务原子性（2026-12-16）。

task-225 补丁（F1）：锁前 plan 的 ``target_codes`` 只准用于日志展示；锁内同一事务按
``affected ∪ raw_target_codes ∪ qfq_target_codes`` 重算唯一 ``target_codes``，并同时
驱动 raw/qfq COPY、可选 ``indicator_snapshot`` COPY、``recompute_avg_volume`` 参数与
统计口径。plan→lock 之间由外部真实写连接插入新目标（689123）时，三表备份/重算/
统计必须同一 cohort；旧版（只把 union 用于 raw/qfq 备份、indicator/recompute/stats
仍用计划期列表）会漏 indicator 备份且把新目标的旧 avg 留在库里。

被修复的真实缺陷（``scripts/repair_star_volume_rows.py``）：
1. ``write_connection`` 是 autocommit：raw/100 成功、qfq 第二次 UPDATE 失败或终检
   outliers 时，前面已执行的 raw/qfq/avg 更新已经提交，留下跨表单边残值；
2. ``terminal_check`` 在 writer 退出后才用另一条只读连接执行，且失败只 exit 4，
   不回滚已提交的目标数据；
3. 备份必须在写前完成、按验证过的 code cohort 有界 COPY；``--recompute-avg-volume``
   写入的 ``indicator_snapshot.avg_volume`` 是同一 cohort 的可选第三 target，需同事务、
   提交前终检与有界备份；未勾选/目标空/无 ``avg_volume IS NOT NULL`` 行时 helper 不写该表。

本测试只针对隔离的临时 DuckDB（``database_paths``/``duckdb_store`` fixture；先 assert
``env=TEST`` 且根在 ``VD_TEST_RUN_ROOT`` 下、不在仓库内）；不触碰正式库、不跑正式维护
CLI/--yes、不跑 HTTP/S1。测试真实读写数据库行（写入前后 fresh read-only 连接 + 备份
parquet 文件 + 事务内 recordstate），不只断言事务上下文管理器被调用。

CLI 默认值、原 SQL 谓词/公式/阈值/时间键保持不变；新回归中的非法 SQL（evil）占位符
只作为测试函数子 AST 节点存在，不属于生产 SQL 字面量。
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import logging
import os
import sys
from pathlib import Path

import duckdb
import pytest

import scripts.repair_star_volume_rows as repair_module
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import (
    DatabasePathSet,
    VdEnv,
    canonicalize_path,
)

_RAW = "price_daily_raw"
_QFQ = "price_daily_qfq"
_SNAP = "indicator_snapshot"
_PRICE_KEY = ("stock_code", "trade_date")
_SNAP_KEY = ("stock_code", "report_date")
_UPDATE_LOCK = ".value-dashboard.update.lock"
_WRITE_LOCK = ".duckdb.write.lock"
_LEASE_REL = (".locks", "db-write.lease.json")

#: 修复前正确量纲的初始快照（与 x100 脚本的硬证据判据一致）
_RAW_ROWS: tuple[tuple, ...] = (
    # stock_code, trade_date, open, high, low, close, volume, turnover, turnover_rate
    ("688111", "2026-07-31", 9.5, 10.5, 9.4, 10.0, 100_000_000.0, 10_000_000.0, 3.21),
    ("688111", "2026-08-03", 10.1, 10.6, 9.9, 10.0, 2_000_000.0, 20_000_000.0, 0.41),
    ("688222", "2026-07-31", 19.0, 21.0, 18.5, 20.0, 5_000_000.0, 100_000_000.0, 1.25),
    ("688333", "2026-07-31", 8.0, 8.5, 7.8, 8.0, 100_000_000.0, 8_000_000.0, 2.00),
    ("689009", "2026-07-31", 29.0, 31.0, 28.0, 30.0, 3_000_000.0, 90_000_000.0, 0.75),
    ("600519", "2026-07-31", 14.0, 16.0, 13.5, 15.0, 100_000_000.0, 15_000_000.0, 0.90),
)
_QFQ_ROWS: tuple[tuple, ...] = (
    ("688111", "2026-07-31", 9.4, 10.4, 9.3, 9.9, 100_000_000.0, 9_900_000.0, 3.20),
    ("688111", "2026-08-03", 10.0, 10.5, 9.8, 9.9, 200_000_000.0, 19_800_000.0, 0.40),
    ("688222", "2026-07-31", 18.9, 20.9, 18.4, 19.9, 50_000.0, 99_500_000.0, 1.24),
    ("688333", "2026-07-31", 7.9, 8.4, 7.7, 7.9, 1_000_000.0, 7_900_000.0, 1.99),
    ("689009", "2026-07-31", 28.9, 30.9, 27.9, 29.9, 300_000_000.0, 89_700_000.0, 0.74),
    ("600519", "2026-07-31", 13.9, 15.9, 13.4, 14.9, 123_456.75, 14_900_000.0, 0.89),
)
_SNAPSHOT_ROWS: tuple[tuple, ...] = (
    # stock_code, report_date, avg_volume, latest_close, latest_price_date, data_version
    ("688111", "2026-09-30", 50_000_000.0, 10.0, "2026-08-03", "fixture-v1"),
    ("688111", "2026-06-30", None, 10.0, "2026-06-30", "fixture-v2"),
    ("688222", "2026-09-30", 7_000_000.0, 20.0, "2026-07-31", "fixture-v3"),
    ("688333", "2026-09-30", 3_000_000.0, 8.0, "2026-07-31", "fixture-v4"),
    ("689009", "2026-09-30", 8_000_000.0, 30.0, "2026-07-31", "fixture-v5"),
    ("600519", "2026-09-30", 99_000_000.0, 15.0, "2026-07-31", "fixture-v6"),
    ("688555", "2026-09-30", 44_000_000.0, 5.0, "2026-07-31", "fixture-v7"),
)

_EXPECTED_RAW_VOLUMES = {
    ("688111", "2026-07-31"): 1_000_000.0,
    ("688333", "2026-07-31"): 1_000_000.0,
}
_EXPECTED_QFQ_VOLUMES = {
    ("688111", "2026-07-31"): 1_000_000.0,
    ("688111", "2026-08-03"): 2_000_000.0,
    ("688222", "2026-07-31"): 5_000_000.0,
    ("689009", "2026-07-31"): 3_000_000.0,
}
_HAPPY_CODES = {"688111", "688222", "688333", "689009"}
_EXPECTED_AVG_VOLUME = {
    ("688111", "2026-09-30"): 1_500_000.0,
    ("688111", "2026-06-30"): None,
    ("688222", "2026-09-30"): 5_000_000.0,
    ("688333", "2026-09-30"): 1_000_000.0,
    ("689009", "2026-09-30"): 3_000_000.0,
}
_HAPPY_STATS = {
    "raw_rows_fixed": 2,
    "qfq_rows_div100": 3,
    "qfq_rows_x100": 1,
}
_HAPPY_AVG_STATS = {**_HAPPY_STATS, "avg_volume_targets": 4, "avg_volume_rows": 4}

#: plan→lock 竞态：计划完成后、取锁前由真实独立写连接插入的新目标（三表各一行）。
_RACE_CODE = "689123"
_RACE_RAW_ROW = (
    "689123", "2026-09-03", 9.5, 10.5, 9.4, 10.0, 50_000_000.0, 5_000_000.0, 0.33,
)
_RACE_QFQ_ROW = (
    "689123", "2026-09-03", 9.4, 10.4, 9.3, 9.9, 50_000_000.0, 4_950_000.0, 0.32,
)
_RACE_SNAPSHOT_ROW = (
    "689123", "2026-09-30", 77_000_000.0, 10.0, "2026-09-03", "race-v8",
)
_RACE_CODES = _HAPPY_CODES | {_RACE_CODE}
_RACE_EXPECTED_RAW_VOLUMES = {
    **_EXPECTED_RAW_VOLUMES,
    ("689123", "2026-09-03"): 500_000.0,
}
_RACE_EXPECTED_QFQ_VOLUMES = {
    **_EXPECTED_QFQ_VOLUMES,
    ("689123", "2026-09-03"): 500_000.0,
}
_RACE_EXPECTED_AVG_VOLUME = {
    **_EXPECTED_AVG_VOLUME,
    ("689123", "2026-09-30"): 500_000.0,
}
_RACE_STATS = {
    "raw_rows_fixed": 3,
    "qfq_rows_div100": 4,
    "qfq_rows_x100": 1,
    "avg_volume_targets": 5,
    "avg_volume_rows": 5,
}
#: 旧版（indicator/recompute/stats 仍用计划期 4 只）在完全相同竞态下的真实读数。
_LEGACY_RACE_STATS = {
    "raw_rows_fixed": 3,
    "qfq_rows_div100": 4,
    "qfq_rows_x100": 1,
    "avg_volume_targets": 4,
    "avg_volume_rows": 4,
}

#: 终检 outliers 场景：688111 raw 污染 + 688222 经 raw 修复后 qfq 100x；另含
#: 688777 qfq/raw=300（>50）与 689778 qfq/raw=0.0001（<0.02）两端（都不在修复区间，
#: 不属于 target cohort），终检必须发现并让整个事务回滚，含已写的 avg_volume。
_OUTLIER_RAW_ROWS: tuple[tuple, ...] = (
    ("688111", "2026-07-31", 9.5, 10.5, 9.4, 10.0, 100_000_000.0, 10_000_000.0, 3.21),
    ("688222", "2026-07-31", 19.0, 21.0, 18.5, 20.0, 5_000_000.0, 100_000_000.0, 1.25),
    ("688777", "2026-07-31", 9.6, 10.4, 9.2, 10.0, 1_000_000.0, 10_000_000.0, 0.42),
    ("689778", "2026-07-31", 9.6, 10.4, 9.2, 10.0, 1_000_000.0, 10_000_000.0, 0.42),
)
_OUTLIER_QFQ_ROWS: tuple[tuple, ...] = (
    ("688111", "2026-07-31", 9.4, 10.4, 9.3, 9.9, 1_000_000.0, 9_900_000.0, 3.20),
    ("688222", "2026-07-31", 18.9, 20.9, 18.4, 19.9, 500_000_000.0, 99_500_000.0, 1.24),
    ("688777", "2026-07-31", 9.5, 10.3, 9.1, 9.9, 300_000_000.0, 9_900_000.0, 0.41),
    ("689778", "2026-07-31", 9.5, 10.3, 9.1, 9.9, 100.0, 9_900_000.0, 0.41),
)
_OUTLIER_SNAPSHOT_ROWS: tuple[tuple, ...] = (
    ("688111", "2026-09-30", 50_000_000.0, 10.0, "2026-07-31", "fixture-o1"),
    ("688222", "2026-09-30", 7_000_000.0, 20.0, "2026-07-31", "fixture-o2"),
    ("688777", "2026-09-30", 9_000_000.0, 10.0, "2026-07-31", "fixture-o3"),
    ("689778", "2026-09-30", 9_000_000.0, 10.0, "2026-07-31", "fixture-o4"),
)
_OUTLIER_CODES = {"688111", "688222"}
_OUTLIER_STATS = {
    "raw_rows_fixed": 1,
    "qfq_rows_div100": 1,
    "qfq_rows_x100": 0,
    "avg_volume_targets": 2,
    "avg_volume_rows": 2,
}
_OUTLIER_AVG_IN_TX = {
    ("688111", "2026-09-30"): 1_000_000.0,
    ("688222", "2026-09-30"): 5_000_000.0,
}

#: 冻结哈希（脚本修复完后的静态 SQL literal AST；证据见 .task206-star/literal_sql_static.json）
_FROZEN_AFTER_SQL_HASH = "8a363829cc8a4b0687c2f8fd5685977e9128727c86ea06de73b5d4a45e913b59"
_FROZEN_UNCHANGED_REPAIR_SQL_HASH = "4ad8fda7f0d8041df7330c1d9abde287952dafa45c70ef534de915725a8144d6"


def _key(row: dict, fields: tuple[str, ...]) -> tuple:
    return tuple(row[field] for field in fields)


def _date_key(row: dict) -> tuple[str, str]:
    return (str(row["stock_code"]), str(row["trade_date"]))


def _rows_by_key(rows: list[dict], date_field: str = "trade_date") -> dict[tuple[str, str], dict]:
    return {(str(r["stock_code"]), str(r[date_field])): r for r in rows}


@pytest.fixture(autouse=True)
def _assert_temp_isolation(database_paths: DatabasePathSet) -> None:
    """任何 test body 写入/查询前先证明：临时档位、临时根、不在仓库内。"""
    assert database_paths.env is VdEnv.TEST
    root = canonicalize_path(database_paths.run_root)
    assert canonicalize_path(database_paths.duckdb_path).parent == root
    assert canonicalize_path(database_paths.sqlite_path).parent == root
    env_root = canonicalize_path(os.environ["VD_TEST_RUN_ROOT"])
    assert env_root in root.parents, (env_root, root)
    repo = canonicalize_path(Path(__file__).resolve().parents[2])
    assert root != repo and repo not in root.parents, (repo, root)


@pytest.fixture
def repair_env(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    tmp_path: Path,
) -> Path:
    """重定向脚本的正式路径解析与备份根到隔离 temp；DuckDB/真实锁仍是真品。"""
    assert database_paths.env is VdEnv.TEST
    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.setattr(
        repair_module,
        "require_formal_maintenance_paths",
        lambda: database_paths,
    )
    monkeypatch.setattr(repair_module, "PROJECT_ROOT", project_root)
    return project_root


def _insert_rows(
    conn,
    raw_rows: tuple[tuple, ...],
    qfq_rows: tuple[tuple, ...],
    snapshot_rows: tuple[tuple, ...],
) -> None:
    conn.executemany(
        f"INSERT INTO {_RAW} (stock_code, trade_date, open, high, low, close, volume, "
        "turnover, turnover_rate) "
        "VALUES (?, CAST(? AS DATE), ?, ?, ?, ?, ?, ?, ?)",
        raw_rows,
    )
    conn.executemany(
        f"INSERT INTO {_QFQ} (stock_code, trade_date, open, high, low, close, volume, "
        "turnover, turnover_rate) "
        "VALUES (?, CAST(? AS DATE), ?, ?, ?, ?, ?, ?, ?)",
        qfq_rows,
    )
    conn.executemany(
        f"INSERT INTO {_SNAP} (stock_code, report_date, avg_volume, latest_close, "
        "latest_price_date, data_version) "
        "VALUES (?, CAST(? AS DATE), ?, ?, CAST(? AS DATE), ?)",
        snapshot_rows,
    )


def _seed(duck: DuckDBStore, raw_rows: tuple[tuple, ...], qfq_rows: tuple[tuple, ...], snapshot_rows: tuple[tuple, ...]) -> None:
    with duck.write_connection() as conn:
        _insert_rows(conn, raw_rows, qfq_rows, snapshot_rows)


def _fresh_rows(db_path: Path, table: str, order_by: str) -> list[dict]:
    """写入后新开一条独立只读连接，真实读取盘上数据库行（不经写者缓存）。"""
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        cursor = conn.execute(f"SELECT * FROM {table} ORDER BY {order_by}")
        columns = [desc[0] for desc in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    finally:
        conn.close()


def _read_state(db_path: Path) -> dict[str, list[dict]]:
    return {
        _RAW: _fresh_rows(db_path, _RAW, "stock_code, trade_date"),
        _QFQ: _fresh_rows(db_path, _QFQ, "stock_code, trade_date"),
        _SNAP: _fresh_rows(db_path, _SNAP, "stock_code, report_date"),
    }


def _read_parquet(path: Path, order_by: str) -> list[dict]:
    """用全新内存连接读备份 artifact，证明 parquet 可读且内容是写前快照。"""
    conn = duckdb.connect()
    try:
        cursor = conn.execute(
            f"SELECT * FROM read_parquet(?) ORDER BY {order_by}", [str(path)]
        )
        columns = [desc[0] for desc in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    finally:
        conn.close()


def _backup_dirs(project_root: Path) -> list[Path]:
    planning = project_root / ".planning"
    if not planning.is_dir():
        return []
    return sorted(planning.glob("maintenance-backup-star-volume-rows-*"))


def _single_backup_dir(project_root: Path) -> Path:
    dirs = _backup_dirs(project_root)
    assert len(dirs) == 1, dirs
    return dirs[0]


def _lock_paths(db_path: Path) -> tuple[Path, Path, Path]:
    parent = db_path.parent
    return parent / _UPDATE_LOCK, parent / _WRITE_LOCK, parent.joinpath(*_LEASE_REL)


def _assert_locks_released(db_path: Path) -> None:
    for path in _lock_paths(db_path):
        assert not path.exists(), f"锁/租约未释放: {path}"


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records]


def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    """按真实 CLI 入口调用 main()（argparse 读 sys.argv），不改生产签名/默认值。"""
    monkeypatch.setattr(sys, "argv", ["repair_star_volume_rows.py", *argv])
    repair_module.main()


def _install_plan_lock_race(
    monkeypatch: pytest.MonkeyPatch,
    database_paths: DatabasePathSet,
    db_path: Path,
    holder: dict,
) -> None:
    """plan 完成→真正取锁之间，用独立真实写连接插入 689123 三表行（plan-lock 竞态）。"""
    real_exclusive = repair_module.exclusive_update
    update_lock = db_path.parent / _UPDATE_LOCK

    @contextlib.contextmanager
    def inject_then_lock(path, *args, **kwargs):
        assert not update_lock.exists(), "竞态注入必须在真正取外层锁之前"
        with DuckDBStore(paths=database_paths).write_connection() as conn:
            _insert_rows(conn, (_RACE_RAW_ROW,), (_RACE_QFQ_ROW,), (_RACE_SNAPSHOT_ROW,))
        holder["race_inserted_before_lock"] = True
        holder["lock_exists_at_insert"] = update_lock.exists()
        holder["before"] = _read_state(db_path)
        with real_exclusive(path, *args, **kwargs):
            yield

    monkeypatch.setattr(repair_module, "exclusive_update", inject_then_lock)


def _legacy_main_source(source: str) -> str:
    """从当前 ``main`` 的 AST 源码合成「旧版」plan-only 目标选择（仅测试内使用）。

    旧版把 in-lock union 只用于 raw/qfq 备份；indicator/recompute/stats 仍用计划期
    ``sorted(affected)``。合成变体保留该差异，用于证明竞态测试不是只对新版自证。
    """
    tree = ast.parse(source)
    main_node = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    main_source = ast.get_source_segment(source, main_node)
    assert main_source is not None
    anchor = "target_codes = sorted(affected | raw_target_codes | qfq_target_codes)"
    lines = main_source.splitlines()
    matching = [index for index, line in enumerate(lines) if line.strip() == anchor]
    assert len(matching) == 1, matching
    index = matching[0]
    assert index > 0
    indent = lines[index][: len(lines[index]) - len(lines[index].lstrip())]
    lines[index : index + 1] = [
        f"{indent}backup_codes = sorted(affected | raw_target_codes | qfq_target_codes)",
        f"{indent}target_codes = sorted(affected)",
    ]
    legacy = "\n".join(lines)
    loop_start = legacy.index('for table in ("price_daily_raw", "price_daily_qfq"):')
    loop_end = legacy.index("indicator_backup_rows = 0", loop_start)
    block = legacy[loop_start:loop_end]
    assert "target_codes" in block
    legacy = legacy[:loop_start] + block.replace("target_codes", "backup_codes") + legacy[loop_end:]
    legacy = legacy.replace(
        "if any(not code.startswith(STAR_PREFIXES) for code in target_codes):",
        "if any(not code.startswith(STAR_PREFIXES) for code in backup_codes):",
    )
    legacy = legacy.replace("：{target_codes!r}", "：{backup_codes!r}")
    assert "backup_codes = sorted(affected | raw_target_codes | qfq_target_codes)" in legacy
    assert "target_codes = sorted(affected)" in legacy
    return legacy


def _compile_legacy_main():
    """把合成旧版 main 编进当前模块状态的命名空间（复用同一 monkeypatch/真实锁）。"""
    source = Path(repair_module.__file__).read_text(encoding="utf-8")
    namespace = dict(vars(repair_module))
    exec(compile(_legacy_main_source(source), "<task227-legacy-plan-only-main>", "exec"), namespace)
    return namespace["main"]


def _main_node() -> ast.FunctionDef:
    """按当前源码 AST 取 main 节点（不写死任何行号/旧偏移）。"""
    tree = ast.parse(Path(repair_module.__file__).read_text(encoding="utf-8"))
    return next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    )


def _logged_dict(messages: list[str], prefix: str) -> dict:
    line = next(message for message in messages if message.startswith(prefix))
    return ast.literal_eval(line[len(prefix):])


def _filter_price(rows: list[dict], codes: set[str]) -> list[dict]:
    return [row for row in rows if str(row["stock_code"]) in codes]


def _filter_snapshot(rows: list[dict], codes: set[str]) -> list[dict]:
    """与 ``recompute_avg_volume`` 的 UPDATE 谓词同界：目标 code 且 avg_volume 非空。"""
    return [
        row
        for row in rows
        if str(row["stock_code"]) in codes and row["avg_volume"] is not None
    ]


def _assert_price_rows(
    before: list[dict],
    after: list[dict],
    expected_volumes: dict[tuple[str, str], float],
    table: str,
) -> None:
    """逐行核对：键(标识)/其他字段一字不改，仅 volume 按预期变化。"""
    assert [_key(row, _PRICE_KEY) for row in after] == [
        _key(row, _PRICE_KEY) for row in before
    ], f"{table} 键集/行数发生变化"
    for old, new in zip(before, after, strict=True):
        key = _date_key(old)
        for field in old:
            if field == "volume":
                expected = expected_volumes.get(key, old["volume"])
                assert new[field] == pytest.approx(expected), (table, key, field)
            else:
                assert new[field] == old[field], (table, key, field)


def _assert_snapshot_rows(
    before: list[dict],
    after: list[dict],
    expected_avg: dict[tuple[str, str], float | None],
) -> None:
    assert [
        (str(row["stock_code"]), str(row["report_date"])) for row in after
    ] == [
        (str(row["stock_code"]), str(row["report_date"])) for row in before
    ], "indicator_snapshot 键集/行数发生变化"
    for old, new in zip(before, after, strict=True):
        key = (str(old["stock_code"]), str(old["report_date"]))
        expected = expected_avg.get(key, old["avg_volume"])
        for field in old:
            if field == "avg_volume":
                if expected is None:
                    assert new[field] is None, (key, field)
                else:
                    assert new[field] == pytest.approx(expected), (key, field)
            else:
                assert new[field] == old[field], (key, field)


def _observe_in_tx(conn, extra_codes: tuple[str, ...] = ()) -> dict:
    """事务连接上直接观测尚未提交的 raw/qfq/avg 行值（recordstate）。"""
    raw = conn.execute(
        "SELECT volume FROM price_daily_raw WHERE stock_code = ? AND trade_date = CAST(? AS DATE)",
        ["688111", "2026-07-31"],
    ).fetchone()[0]
    qfq = conn.execute(
        "SELECT volume FROM price_daily_qfq WHERE stock_code = ? AND trade_date = CAST(? AS DATE)",
        ["688222", "2026-07-31"],
    ).fetchone()[0]
    snap_codes = ["688111", "688222", *extra_codes]
    slots = ", ".join("?" for _ in snap_codes)
    snap = {
        (str(code), str(report_date)): avg
        for code, report_date, avg in conn.execute(
            "SELECT stock_code, report_date, avg_volume FROM indicator_snapshot "
            f"WHERE stock_code IN ({slots}) AND report_date = CAST(? AS DATE) "
            "ORDER BY stock_code",
            [*snap_codes, "2026-09-30"],
        ).fetchall()
    }
    extra_latest: dict[str, dict] = {}
    for code in extra_codes:
        raw_latest = conn.execute(
            "SELECT volume FROM price_daily_raw WHERE stock_code = ? "
            "ORDER BY trade_date DESC LIMIT 1",
            [code],
        ).fetchone()
        qfq_latest = conn.execute(
            "SELECT volume FROM price_daily_qfq WHERE stock_code = ? "
            "ORDER BY trade_date DESC LIMIT 1",
            [code],
        ).fetchone()
        extra_latest[code] = {
            "raw": None if raw_latest is None else raw_latest[0],
            "qfq": None if qfq_latest is None else qfq_latest[0],
        }
    return {
        "raw_688111": raw,
        "qfq_688222": qfq,
        "snapshot": snap,
        "extra_latest": extra_latest,
    }


def _install_terminal_spy(
    monkeypatch: pytest.MonkeyPatch,
    db_path: Path,
    extra_codes: tuple[str, ...] = (),
) -> list[dict]:
    """包装真实 terminal_check：记录调用时真实事务/锁状态，并委托原函数。"""
    real_terminal = repair_module.terminal_check
    update_lock_path, write_lock_path, lease_path = _lock_paths(db_path)
    calls: list[dict] = []

    def spy(duck: DuckDBStore, conn=None) -> dict:
        if conn is None:
            result = real_terminal(duck)
            calls.append({"phase": "pre_readonly", "result": result})
            return result
        txn_a = int(conn.execute("SELECT current_transaction_id()").fetchone()[0])
        conn.execute("SELECT COUNT(*) FROM price_daily_raw").fetchone()
        txn_b = int(conn.execute("SELECT current_transaction_id()").fetchone()[0])
        record = {
            "phase": "in_transaction",
            "txn_a": txn_a,
            "txn_b": txn_b,
            "txn_stable": txn_a == txn_b,
            "update_lock_exists": update_lock_path.exists(),
            "update_lock_text": (
                update_lock_path.read_text(encoding="utf-8")
                if update_lock_path.exists()
                else None
            ),
            "write_lock_exists": write_lock_path.exists(),
            "lease_exists": lease_path.exists(),
            "lease_payload": (
                json.loads(lease_path.read_text(encoding="utf-8"))
                if lease_path.exists()
                else None
            ),
            "observed": _observe_in_tx(conn, extra_codes=extra_codes),
        }
        record["result"] = real_terminal(duck, conn=conn)
        calls.append(record)
        return record["result"]

    monkeypatch.setattr(repair_module, "terminal_check", spy)
    return calls


def _assert_held_state(record: dict, db_path: Path) -> None:
    """用真实 recordstate 证明：显式 BEGIN 仍开着、两把锁与租约真实持有。"""
    assert record["txn_stable"] is True, record
    assert record["txn_a"] > 0, record
    assert record["update_lock_exists"] is True
    assert f"pid={os.getpid()}" in str(record["update_lock_text"])
    assert record["write_lock_exists"] is True
    assert record["lease_exists"] is True
    payload = record["lease_payload"]
    assert isinstance(payload, dict)
    assert payload.get("owner") == "auto-update"
    assert int(payload.get("pid") or 0) == os.getpid()


# ─── 静态冻结：原 SQL 谓词/阈值/时间键不变 ─────────────────────────────

_SQL_MARKERS = (
    "SELECT ", "UPDATE ", "COPY ", "FROM ", "WHERE ", "JOIN ",
    "INSERT ", "DELETE ", "WITH ", "BETWEEN ",
)


def _render_sql_node(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                inner = value.value
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Name)
                    and inner.func.id == "_star_where"
                    and inner.args
                    and isinstance(inner.args[0], ast.Constant)
                ):
                    parts.append("{star_where:" + str(inner.args[0].value) + "}")
                else:
                    parts.append("{" + ast.unparse(inner) + "}")
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _render_sql_node(node.left)
        right = _render_sql_node(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _sql_templates(source: str) -> tuple[str, ...]:
    tree = ast.parse(source)
    found: set[str] = set()

    def consider(node: ast.AST) -> None:
        rendered = _render_sql_node(node)
        if rendered is None:
            return
        if any(marker in rendered for marker in _SQL_MARKERS):
            found.add(" ".join(rendered.split()))

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "read_query", "write_query"}
        ):
            for arg in node.args:
                consider(arg)
            for kw in node.keywords:
                consider(kw.value)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            consider(node.value)
    return tuple(sorted(found))


def _sql_digest(templates: tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join(templates).encode("utf-8")).hexdigest()


def test_sql_predicates_thresholds_keys_are_frozen() -> None:
    """原 SQL 谓词/阈值/时间键/字段逐字冻结；只允许备份 COPY 按审计补充有界化。"""
    assert repair_module.STAR_PREFIXES == ("688", "689")
    assert repair_module.VWAP_POLLUTED == (0.005, 0.05)
    assert repair_module.VWAP_CLEAN == (0.5, 2.0)
    assert repair_module.CROSS_X100 == (50.0, 200.0)
    assert repair_module.CROSS_DIV100 == (0.005, 0.02)
    source = Path(repair_module.__file__).read_text(encoding="utf-8")
    templates = _sql_templates(source)
    assert _sql_digest(templates) == _FROZEN_AFTER_SQL_HASH
    # 原 13 条 detect/update/terminal/avg SQL：剔除按审计补充新增的有界备份 SQL 与
    # 事务内 cohort 复核查询后，必须与修复前逐字模板集合完全一致。
    unchanged = tuple(
        t
        for t in templates
        if not t.startswith("COPY ")
        and not t.startswith("SELECT DISTINCT stock_code FROM price_daily_raw")
    )
    assert _sql_digest(unchanged) == _FROZEN_UNCHANGED_REPAIR_SQL_HASH
    joined = "\n".join(templates)
    for fragment in (
        "turnover/(volume*close) BETWEEN ? AND ?",
        "q.volume / r.volume BETWEEN ? AND ?",
        "q.volume/r.volume > 50 OR q.volume/r.volume < 0.02",
        "q.stock_code = r.stock_code AND q.trade_date = r.trade_date",
        "USING(stock_code, trade_date)",
        "SET volume = volume / 100.0",
        "SET volume = q.volume / 100.0",
        "SET volume = q.volume * 100.0",
        "avg_volume = w.avg_v",
        "p.rn <= 20",
        "ORDER BY trade_date DESC",
    ):
        assert fragment in joined, fragment
    # 有界备份必须按 code cohort 过滤，不得退回整表 COPY。
    assert "COPY price_daily_raw TO" not in source
    assert "COPY price_daily_qfq TO" not in source
    assert "WHERE stock_code IN ({slots})" in joined


def test_invalid_sql_placeholder_is_only_child_of_test_functions() -> None:
    """evil/非法 SQL 占位符只能作为测试函数子 AST，不得进入生产脚本 SQL 字面量。"""
    script = Path(repair_module.__file__).read_text(encoding="utf-8")
    assert "SET volume = FROM" not in script
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    hits = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "SET volume = FROM" in node.value
    ]
    assert hits, "回归必须保留真实 mid-UPDATE SQL failure 占位符"
    for node in hits:
        ancestor = parents.get(node)
        while ancestor is not None and not isinstance(ancestor, ast.FunctionDef):
            ancestor = parents.get(ancestor)
        assert isinstance(ancestor, ast.FunctionDef), "占位符必须是测试函数子节点"
        assert ancestor.name != "<module>"


# ─── 真实 temp DuckDB 行为：happy path / 可选 avg / 失败回滚 ───────────


def test_dry_run_and_audit_are_readonly_and_keep_readonly_terminal_compat(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CLI 默认 dry-run 与 --audit 不写库、不建备份、不持锁；只读终检仍可调用。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    # 只读调用兼容：不传 conn 时走 duck.read_query，并给出真实修复前离群数。
    assert repair_module.terminal_check(duckdb_store) == {
        "raw_vwap_outliers": 2,
        "cross_unit_outliers": 4,
    }
    _run_main(monkeypatch)
    _run_main(monkeypatch, "--audit")
    after = _read_state(db_path)
    assert after == before
    assert _backup_dirs(repair_env) == []
    _assert_locks_released(db_path)
    messages = _messages(caplog)
    assert any("[DRY RUN] 未写库" in message for message in messages)
    assert not any("终检未通过" in message for message in messages)


def test_happy_path_transactional_values_backup_and_no_avg_scope(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """raw/qfq 参数与行值正确；默认不勾 avg 不扩 scope；备份是写前有界 artifact。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    calls = _install_terminal_spy(monkeypatch, db_path)
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    _run_main(monkeypatch, "--yes")
    after = _read_state(db_path)
    _assert_price_rows(before[_RAW], after[_RAW], _EXPECTED_RAW_VOLUMES, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], _EXPECTED_QFQ_VOLUMES, _QFQ)
    # 默认不勾 --recompute-avg-volume：indicator_snapshot 一行不许动。
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], {})
    # 写前终检在事务内、提交前：先只读 pre，再同一事务连接。
    assert [call["phase"] for call in calls] == ["pre_readonly", "in_transaction"]
    assert set(calls[0]["result"]) == {"raw_vwap_outliers", "cross_unit_outliers"}
    in_tx = calls[1]
    _assert_held_state(in_tx, db_path)
    assert in_tx["result"] == {"raw_vwap_outliers": 0, "cross_unit_outliers": 0}
    assert in_tx["observed"]["raw_688111"] == pytest.approx(1_000_000.0)
    assert in_tx["observed"]["qfq_688222"] == pytest.approx(5_000_000.0)
    assert in_tx["observed"]["snapshot"] == {
        ("688111", "2026-09-30"): pytest.approx(50_000_000.0),
        ("688222", "2026-09-30"): pytest.approx(7_000_000.0),
    }
    # 备份 artifact：有界 code cohort（4 只）且写前状态；默认不含 indicator_snapshot。
    backup_dir = _single_backup_dir(repair_env)
    assert sorted(p.name for p in backup_dir.iterdir()) == [
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    raw_backup = _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date")
    qfq_backup = _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date")
    _assert_price_rows(
        _filter_price(before[_RAW], _HAPPY_CODES), raw_backup, {}, "backup-raw"
    )
    _assert_price_rows(
        _filter_price(before[_QFQ], _HAPPY_CODES), qfq_backup, {}, "backup-qfq"
    )
    messages = _messages(caplog)
    assert _logged_dict(messages, "修复结果：") == _HAPPY_STATS
    assert _logged_dict(messages, "修复后终检：") == {
        "raw_vwap_outliers": 0,
        "cross_unit_outliers": 0,
    }
    assert any("终检通过" in message for message in messages)
    assert not any("终检未通过" in message for message in messages)
    _assert_locks_released(db_path)


def test_avg_recompute_is_in_tx_terminal_check_and_backed_up_bounded(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """可选第三 target：avg 在事务内写、终检前已完成、备份按目标 code+非空 avg 有界。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    calls = _install_terminal_spy(monkeypatch, db_path)
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    _run_main(monkeypatch, "--yes", "--recompute-avg-volume")
    after = _read_state(db_path)
    _assert_price_rows(before[_RAW], after[_RAW], _EXPECTED_RAW_VOLUMES, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], _EXPECTED_QFQ_VOLUMES, _QFQ)
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], _EXPECTED_AVG_VOLUME)
    in_tx = calls[1]
    _assert_held_state(in_tx, db_path)
    assert in_tx["observed"]["raw_688111"] == pytest.approx(1_000_000.0)
    assert in_tx["observed"]["qfq_688222"] == pytest.approx(5_000_000.0)
    assert in_tx["observed"]["snapshot"] == {
        ("688111", "2026-09-30"): pytest.approx(1_500_000.0),
        ("688222", "2026-09-30"): pytest.approx(5_000_000.0),
    }
    backup_dir = _single_backup_dir(repair_env)
    assert sorted(p.name for p in backup_dir.iterdir()) == [
        "indicator_snapshot.parquet",
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    raw_backup = _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date")
    qfq_backup = _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date")
    snap_backup = _read_parquet(
        backup_dir / "indicator_snapshot.parquet", "stock_code, report_date"
    )
    _assert_price_rows(_filter_price(before[_RAW], _HAPPY_CODES), raw_backup, {}, "backup-raw")
    _assert_price_rows(_filter_price(before[_QFQ], _HAPPY_CODES), qfq_backup, {}, "backup-qfq")
    _assert_snapshot_rows(
        _filter_snapshot(before[_SNAP], _HAPPY_CODES), snap_backup, {}
    )
    messages = _messages(caplog)
    assert _logged_dict(messages, "修复结果：") == _HAPPY_AVG_STATS
    assert any("终检通过" in message for message in messages)
    _assert_locks_released(db_path)


def test_terminal_outliers_roll_back_all_targets_and_exit_4(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """终检 outliers 在 COMMIT 前触发 → raw/qfq/avg 全部回滚，仍 exit 4，不伪成功。"""
    _seed(duckdb_store, _OUTLIER_RAW_ROWS, _OUTLIER_QFQ_ROWS, _OUTLIER_SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    calls = _install_terminal_spy(monkeypatch, db_path)
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    with pytest.raises(SystemExit) as excinfo:
        _run_main(monkeypatch, "--yes", "--recompute-avg-volume")
    assert excinfo.value.code == 4
    # 真实回滚：新开只读连接读盘，三张表逐行等于修复前（含已写过的 avg_volume）。
    after = _read_state(db_path)
    _assert_price_rows(before[_RAW], after[_RAW], {}, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], {}, _QFQ)
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], {})
    in_tx = calls[1]
    _assert_held_state(in_tx, db_path)
    assert in_tx["result"] == {"raw_vwap_outliers": 0, "cross_unit_outliers": 2}
    # 事务内一度真实写入了 raw/qfq/avg（未提交值在终检连接可见），随后整体回滚。
    assert in_tx["observed"]["raw_688111"] == pytest.approx(1_000_000.0)
    assert in_tx["observed"]["qfq_688222"] == pytest.approx(5_000_000.0)
    assert in_tx["observed"]["snapshot"] == {
        ("688111", "2026-09-30"): pytest.approx(1_000_000.0),
        ("688222", "2026-09-30"): pytest.approx(5_000_000.0),
    }
    backup_dir = _single_backup_dir(repair_env)
    assert sorted(p.name for p in backup_dir.iterdir()) == [
        "indicator_snapshot.parquet",
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    raw_backup = _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date")
    qfq_backup = _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date")
    snap_backup = _read_parquet(
        backup_dir / "indicator_snapshot.parquet", "stock_code, report_date"
    )
    _assert_price_rows(
        _filter_price(before[_RAW], _OUTLIER_CODES), raw_backup, {}, "backup-raw"
    )
    _assert_price_rows(
        _filter_price(before[_QFQ], _OUTLIER_CODES), qfq_backup, {}, "backup-qfq"
    )
    _assert_snapshot_rows(
        _filter_snapshot(before[_SNAP], _OUTLIER_CODES), snap_backup, {}
    )
    messages = _messages(caplog)
    assert _logged_dict(messages, "修复结果（事务内，已回滚未提交）：") == _OUTLIER_STATS
    assert _logged_dict(messages, "修复后终检（事务内，已回滚未提交）：") == {
        "raw_vwap_outliers": 0,
        "cross_unit_outliers": 2,
    }
    assert any("终检未通过" in message for message in messages)
    assert any("事务已整体回滚" in message for message in messages)
    assert not any("终检通过" in message for message in messages)
    _assert_locks_released(db_path)


def test_mid_qfq_update_sql_failure_rolls_back_prior_raw_and_qfq(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """第二条 qfq UPDATE 真实 SQL 失败：先前已执行的 raw/第一条 qfq UPDATE 全回滚。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    calls = _install_terminal_spy(monkeypatch, db_path)
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    # evil 占位符只作为本测试函数子节点（局部变量），不进入生产 SQL 字面量。
    broken_sql = "UPDATE price_daily_qfq AS q SET volume = FROM price_daily_raw AS r"
    monkeypatch.setattr(repair_module, "_QFQ_X100_UPDATE_SQL", broken_sql)
    with pytest.raises(duckdb.ParserException):
        _run_main(monkeypatch, "--yes", "--recompute-avg-volume")
    after = _read_state(db_path)
    _assert_price_rows(before[_RAW], after[_RAW], {}, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], {}, _QFQ)
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], {})
    # 失败发生在终检之前：只执行过修复前的只读终检，事务内终检未跑到。
    assert [call["phase"] for call in calls] == ["pre_readonly"]
    messages = _messages(caplog)
    assert not any("终检通过" in message for message in messages)
    assert not any("修复结果：" in message for message in messages)
    backup_dir = _single_backup_dir(repair_env)
    assert sorted(p.name for p in backup_dir.iterdir()) == [
        "indicator_snapshot.parquet",
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    _assert_price_rows(
        _filter_price(before[_RAW], _HAPPY_CODES),
        _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date"),
        {},
        "backup-raw",
    )
    _assert_price_rows(
        _filter_price(before[_QFQ], _HAPPY_CODES),
        _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date"),
        {},
        "backup-qfq",
    )
    _assert_locks_released(db_path)


def test_mid_cohort_failure_after_avg_mutation_rolls_back_all_three_tables(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """indicator_snapshot 已在事务内写成新值后中途失败：三张表全部回滚，不留 avg 残值。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    real_recompute = repair_module.recompute_avg_volume
    observed: list = []

    class _InjectedMidFailure(RuntimeError):
        pass

    def fail_after_avg(conn, codes: list[str]) -> int:
        observed.append(sorted(codes))
        real_recompute(conn, codes)
        in_tx = conn.execute(
            "SELECT avg_volume FROM indicator_snapshot "
            "WHERE stock_code = ? AND report_date = CAST(? AS DATE)",
            ["688111", "2026-09-30"],
        ).fetchone()[0]
        observed.append(("in_tx_avg_688111", in_tx))
        raise _InjectedMidFailure("simulated mid-cohort failure after avg UPDATE")

    monkeypatch.setattr(repair_module, "recompute_avg_volume", fail_after_avg)
    with pytest.raises(_InjectedMidFailure):
        _run_main(monkeypatch, "--yes", "--recompute-avg-volume")
    assert observed[0] == ["688111", "688222", "688333", "689009"]
    assert observed[1][1] == pytest.approx(1_500_000.0)
    after = _read_state(db_path)
    _assert_price_rows(before[_RAW], after[_RAW], {}, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], {}, _QFQ)
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], {})
    _assert_locks_released(db_path)


def test_update_lock_contention_exits_3_without_writes_or_stealing_lock(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """别的活进程持更新锁：exit 3，不写库，不删除/覆盖对方的锁，也不建写锁/租约。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    lock_path = db_path.parent / _UPDATE_LOCK
    live_lock = f"pid={os.getpid()}\ntime=1\n"
    lock_path.write_text(live_lock, encoding="ascii")
    try:
        caplog.set_level(logging.ERROR, logger=repair_module.__name__)
        with pytest.raises(SystemExit) as excinfo:
            _run_main(monkeypatch, "--yes")
        assert excinfo.value.code == 3
        assert lock_path.read_text(encoding="ascii") == live_lock
        after = _read_state(db_path)
        assert after == before
        assert not (db_path.parent / _WRITE_LOCK).exists()
        assert not db_path.parent.joinpath(*_LEASE_REL).exists()
        assert not [
            path for backup in _backup_dirs(repair_env) for path in backup.glob("*.parquet")
        ]
        messages = _messages(caplog)
        assert any("自动更新正在持锁" in message for message in messages)
        assert not any("终检通过" in message for message in messages)
    finally:
        lock_path.unlink(missing_ok=True)


# ─── task-225：锁内唯一 target cohort 与 plan→lock 竞态 ────────────────


def test_locked_target_codes_is_unique_union_driving_all_targets_and_metrics() -> None:
    """静态钉死：``target_codes`` 只在锁内定义一次（affected ∪ raw ∪ qfq），无第二份列表。"""
    source = Path(repair_module.__file__).read_text(encoding="utf-8")
    main = _main_node()
    locked: list[ast.With] = []
    for node in ast.walk(main):
        if not isinstance(node, ast.With):
            continue
        contexts = [ast.unparse(item.context_expr) for item in node.items]
        if any("exclusive_update" in context for context in contexts) and any(
            "duck.transaction" in context for context in contexts
        ):
            locked.append(node)
    assert len(locked) == 1, [ast.unparse(node) for node in locked]
    locked_source = ast.get_source_segment(source, locked[0])
    assert locked_source is not None

    assignments = [
        node
        for node in ast.walk(main)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "target_codes"
    ]
    assert len(assignments) == 1, [ast.unparse(node) for node in assignments]
    assign = assignments[0]
    assert any(assign is node for node in ast.walk(locked[0])), "target_codes 必须在锁内定义"
    assert ast.unparse(assign.value) == "sorted(affected | raw_target_codes | qfq_target_codes)"
    # 不允许任何第二份计划期/备份期目标列表（旧 backup_codes 必须消失）。
    assert "backup_codes" not in source
    assert "target_codes = sorted(affected)" not in source
    # target_codes 的所有引用都必须位于同一把锁 + 同一事务内。
    locked_nodes = set(ast.walk(locked[0]))
    target_uses = [
        node for node in ast.walk(main) if isinstance(node, ast.Name) and node.id == "target_codes"
    ]
    assert target_uses
    assert all(node in locked_nodes for node in target_uses), [
        node.lineno for node in target_uses if node not in locked_nodes
    ]

    loop_start = locked_source.index('for table in ("price_daily_raw", "price_daily_qfq"):')
    loop_end = locked_source.index("indicator_backup_rows = 0", loop_start)
    raw_qfq_backup = locked_source[loop_start:loop_end]
    assert "target_codes" in raw_qfq_backup, "raw/qfq 备份必须使用锁内 union"
    indicator_start = locked_source.index("if args.recompute_avg_volume:", loop_end)
    indicator_end = locked_source.index("logger.info(", indicator_start)
    indicator_backup = locked_source[indicator_start:indicator_end]
    assert "avg_volume IS NOT NULL" in indicator_backup
    assert "target_codes" in indicator_backup, "indicator 备份必须使用同一锁内 union"
    assert "recompute_avg_volume(conn, target_codes)" in locked_source
    assert 'stats["avg_volume_targets"] = len(target_codes)' in locked_source
    # 备份 COPY 必须先于首个 raw UPDATE（写前快照）。
    assert locked_source.index("COPY (SELECT * FROM {table}") < locked_source.index(
        "SET volume = volume / 100.0"
    )


def test_plan_lock_race_in_lock_union_updates_all_three_targets_and_backups(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """plan 后、取锁前外部插 689123：锁内 union 必须同时驱动三表备份/重算/统计。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    pre = _read_state(db_path)
    assert all(str(row["stock_code"]) != _RACE_CODE for table in pre.values() for row in table)
    holder: dict = {}
    calls = _install_terminal_spy(monkeypatch, db_path, extra_codes=(_RACE_CODE,))
    _install_plan_lock_race(monkeypatch, database_paths, db_path, holder)
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    _run_main(monkeypatch, "--yes", "--recompute-avg-volume")

    assert holder["race_inserted_before_lock"] is True
    assert holder["lock_exists_at_insert"] is False
    before = holder["before"]
    after = _read_state(db_path)
    assert any(str(row["stock_code"]) == _RACE_CODE for row in before[_RAW])
    _assert_price_rows(before[_RAW], after[_RAW], _RACE_EXPECTED_RAW_VOLUMES, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], _RACE_EXPECTED_QFQ_VOLUMES, _QFQ)
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], _RACE_EXPECTED_AVG_VOLUME)
    snap_after = _rows_by_key(after[_SNAP], "report_date")
    assert snap_after[(_RACE_CODE, "2026-09-30")]["avg_volume"] == pytest.approx(500_000.0)
    assert snap_after[("688555", "2026-09-30")]["avg_volume"] == pytest.approx(44_000_000.0)
    assert snap_after[("600519", "2026-09-30")]["avg_volume"] == pytest.approx(99_000_000.0)

    assert [call["phase"] for call in calls] == ["pre_readonly", "in_transaction"]
    assert calls[0]["result"] == {"raw_vwap_outliers": 2, "cross_unit_outliers": 4}
    in_tx = calls[1]
    _assert_held_state(in_tx, db_path)
    assert in_tx["result"] == {"raw_vwap_outliers": 0, "cross_unit_outliers": 0}
    assert in_tx["observed"]["raw_688111"] == pytest.approx(1_000_000.0)
    assert in_tx["observed"]["qfq_688222"] == pytest.approx(5_000_000.0)
    assert in_tx["observed"]["snapshot"][(_RACE_CODE, "2026-09-30")] == pytest.approx(
        500_000.0
    )
    assert in_tx["observed"]["extra_latest"][_RACE_CODE] == {
        "raw": pytest.approx(500_000.0),
        "qfq": pytest.approx(500_000.0),
    }

    backup_dir = _single_backup_dir(repair_env)
    assert sorted(path.name for path in backup_dir.iterdir()) == [
        "indicator_snapshot.parquet",
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    raw_backup = _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date")
    qfq_backup = _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date")
    snap_backup = _read_parquet(
        backup_dir / "indicator_snapshot.parquet", "stock_code, report_date"
    )
    for rows in (raw_backup, qfq_backup, snap_backup):
        assert {str(row["stock_code"]) for row in rows} == _RACE_CODES
    _assert_price_rows(_filter_price(before[_RAW], _RACE_CODES), raw_backup, {}, "backup-raw")
    _assert_price_rows(_filter_price(before[_QFQ], _RACE_CODES), qfq_backup, {}, "backup-qfq")
    _assert_snapshot_rows(_filter_snapshot(before[_SNAP], _RACE_CODES), snap_backup, {})
    assert _rows_by_key(raw_backup, "trade_date")[(_RACE_CODE, "2026-09-03")][
        "volume"
    ] == pytest.approx(50_000_000.0)
    assert _rows_by_key(snap_backup, "report_date")[(_RACE_CODE, "2026-09-30")][
        "avg_volume"
    ] == pytest.approx(77_000_000.0)

    messages = _messages(caplog)
    assert _logged_dict(messages, "修复结果：") == _RACE_STATS
    backup_line = next(message for message in messages if message.startswith("[BACKUP]"))
    assert "target_codes=5" in backup_line
    assert "raw_rows=6" in backup_line
    assert "qfq_rows=6" in backup_line
    assert "indicator_snapshot=rows=5" in backup_line
    assert any("终检通过" in message for message in messages)
    _assert_locks_released(db_path)


def test_legacy_plan_only_cohort_misses_indicator_backup_and_recompute_in_race(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """反向证明（synthetic AST 旧版 main）：同一竞态下旧版 raw/qfq 修且备份，但漏 indicator。"""
    _seed(duckdb_store, _RAW_ROWS, _QFQ_ROWS, _SNAPSHOT_ROWS)
    db_path = database_paths.duckdb_path
    holder: dict = {}
    calls = _install_terminal_spy(monkeypatch, db_path, extra_codes=(_RACE_CODE,))
    _install_plan_lock_race(monkeypatch, database_paths, db_path, holder)
    legacy_main = _compile_legacy_main()
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    monkeypatch.setattr(
        sys, "argv", ["repair_star_volume_rows.py", "--yes", "--recompute-avg-volume"]
    )
    legacy_main()

    assert holder["race_inserted_before_lock"] is True
    before = holder["before"]
    after = _read_state(db_path)
    # raw/qfq 在旧版里也按 in-lock union 修好；但 avg 仍来自计划期 4 只 cohort。
    _assert_price_rows(before[_RAW], after[_RAW], _RACE_EXPECTED_RAW_VOLUMES, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], _RACE_EXPECTED_QFQ_VOLUMES, _QFQ)
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], _EXPECTED_AVG_VOLUME)
    snap_after = _rows_by_key(after[_SNAP], "report_date")
    assert snap_after[(_RACE_CODE, "2026-09-30")]["avg_volume"] == pytest.approx(77_000_000.0)

    backup_dir = _single_backup_dir(repair_env)
    raw_backup = _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date")
    qfq_backup = _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date")
    snap_backup = _read_parquet(
        backup_dir / "indicator_snapshot.parquet", "stock_code, report_date"
    )
    # 旧版 raw/qfq 备份仍含 689123（union 只作用于这里）…
    assert {str(row["stock_code"]) for row in raw_backup} == _RACE_CODES
    assert {str(row["stock_code"]) for row in qfq_backup} == _RACE_CODES
    # …但 indicator 备份只含计划期 4 只，689123 的旧 avg 77M 未被保护。
    assert {str(row["stock_code"]) for row in snap_backup} == _HAPPY_CODES
    assert len(snap_backup) == 4

    in_tx = calls[1]
    _assert_held_state(in_tx, db_path)
    assert in_tx["result"] == {"raw_vwap_outliers": 0, "cross_unit_outliers": 0}
    assert in_tx["observed"]["snapshot"][(_RACE_CODE, "2026-09-30")] == pytest.approx(
        77_000_000.0
    )
    assert in_tx["observed"]["extra_latest"][_RACE_CODE] == {
        "raw": pytest.approx(500_000.0),
        "qfq": pytest.approx(500_000.0),
    }

    messages = _messages(caplog)
    assert _logged_dict(messages, "修复结果：") == _LEGACY_RACE_STATS
    backup_line = next(message for message in messages if message.startswith("[BACKUP]"))
    assert "target_codes=4" in backup_line
    assert "raw_rows=6" in backup_line
    assert "qfq_rows=6" in backup_line
    assert "indicator_snapshot=rows=4" in backup_line
    # 旧版还报“终检通过/成功”：证明确实是成功路径上的 cohort 分叉。
    assert any("终检通过" in message for message in messages)
    _assert_locks_released(db_path)


def test_recompute_with_targets_but_avg_all_null_backs_up_zero_rows_no_rewrite(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """目标存在但 avg 全 NULL：备份/重算同条件收 0 行，日志如实报 rows=0 且不改 NULL。"""
    _seed(
        duckdb_store,
        _RAW_ROWS,
        _QFQ_ROWS,
        (
            ("688111", "2026-09-30", None, 10.0, "2026-08-03", "null-v1"),
            ("688222", "2026-09-30", None, 20.0, "2026-07-31", "null-v2"),
            ("688333", "2026-09-30", None, 8.0, "2026-07-31", "null-v3"),
            ("689009", "2026-09-30", None, 30.0, "2026-07-31", "null-v4"),
            ("600519", "2026-09-30", 88_000_000.0, 15.0, "2026-07-31", "null-v5"),
        ),
    )
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    _run_main(monkeypatch, "--yes", "--recompute-avg-volume")
    after = _read_state(db_path)
    _assert_price_rows(before[_RAW], after[_RAW], _EXPECTED_RAW_VOLUMES, _RAW)
    _assert_price_rows(before[_QFQ], after[_QFQ], _EXPECTED_QFQ_VOLUMES, _QFQ)
    _assert_snapshot_rows(before[_SNAP], after[_SNAP], {})

    backup_dir = _single_backup_dir(repair_env)
    assert sorted(path.name for path in backup_dir.iterdir()) == [
        "indicator_snapshot.parquet",
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    raw_backup = _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date")
    qfq_backup = _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date")
    snap_backup = _read_parquet(
        backup_dir / "indicator_snapshot.parquet", "stock_code, report_date"
    )
    _assert_price_rows(_filter_price(before[_RAW], _HAPPY_CODES), raw_backup, {}, "backup-raw")
    _assert_price_rows(_filter_price(before[_QFQ], _HAPPY_CODES), qfq_backup, {}, "backup-qfq")
    assert snap_backup == [], "avg 全 NULL 时 indicator 备份必须真实为 0 行"

    messages = _messages(caplog)
    assert _logged_dict(messages, "修复结果：") == {
        "raw_rows_fixed": 2,
        "qfq_rows_div100": 3,
        "qfq_rows_x100": 1,
        "avg_volume_targets": 4,
        "avg_volume_rows": 0,
    }
    backup_line = next(message for message in messages if message.startswith("[BACKUP]"))
    assert "target_codes=4" in backup_line
    assert "raw_rows=5" in backup_line
    assert "qfq_rows=5" in backup_line
    assert "indicator_snapshot=rows=0" in backup_line
    assert any("终检通过" in message for message in messages)
    _assert_locks_released(db_path)


def test_zero_target_recompute_helper_noop_skips_indicator_copy_and_reports_zero(
    duckdb_store: DuckDBStore,
    database_paths: DatabasePathSet,
    repair_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """0 target：helper no-op → 跳过 indicator 实际 COPY，如实报 0 行；不造空 indicator artifact。"""
    db_path = database_paths.duckdb_path
    before = _read_state(db_path)
    assert before == {_RAW: [], _QFQ: [], _SNAP: []}
    caplog.set_level(logging.INFO, logger=repair_module.__name__)
    _run_main(monkeypatch, "--yes", "--recompute-avg-volume")
    assert _read_state(db_path) == before
    backup_dir = _single_backup_dir(repair_env)
    assert sorted(path.name for path in backup_dir.iterdir()) == [
        "price_daily_qfq.parquet",
        "price_daily_raw.parquet",
    ]
    assert _read_parquet(backup_dir / "price_daily_raw.parquet", "stock_code, trade_date") == []
    assert _read_parquet(backup_dir / "price_daily_qfq.parquet", "stock_code, trade_date") == []

    messages = _messages(caplog)
    assert _logged_dict(messages, "修复结果：") == {
        "raw_rows_fixed": 0,
        "qfq_rows_div100": 0,
        "qfq_rows_x100": 0,
        "avg_volume_targets": 0,
        "avg_volume_rows": 0,
    }
    backup_line = next(message for message in messages if message.startswith("[BACKUP]"))
    assert "target_codes=0" in backup_line
    assert "raw_rows=0" in backup_line
    assert "qfq_rows=0" in backup_line
    assert "indicator_snapshot=skipped:target_codes=0;rows=0" in backup_line
    assert any("终检通过" in message for message in messages)
    _assert_locks_released(db_path)
