"""冷库 manifest 写操作范围授权回归（task-39 / task-53）。

完整性校验只能证明 manifest 与 parquet 自洽，不能证明其中每张表都获准
``--views``（把物理表改名停车再建视图）或 ``--drop``（删掉停车表）。本文件
全程使用临时 DuckDB/Parquet，验证两个写操作都只接受当前配置
``switched_tables()`` 所表达的精确表集合；被拒绝时主库视图/停车表一字不动。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
import yaml

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "cold_archive_split.py"
_SWITCHED = ("csmar_fi_t1", "csmar_disclosure_metrics")
_PENDING = "pending_archive"
_UNLISTED = "unlisted_archive"


def _load_module():
    name = "vd_cold_archive_split_manifest_scope"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _write_manifest(pkg_dir: Path, manifest: dict) -> None:
    (pkg_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )


def _object_kinds(db_path: Path) -> dict[str, str]:
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = connection.execute(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
        return {str(name): str(kind) for name, kind in rows}
    finally:
        connection.close()


def _run(cold: SimpleNamespace, mode: str) -> int:
    return cold.module.main(
        [
            mode,
            "--config",
            str(cold.config_path),
            "--pkg",
            str(cold.pkg_dir),
            "--db",
            str(cold.db_path),
            "--yes",
        ]
    )


def _build_scope_package(tmp_path: Path) -> SimpleNamespace:
    """造配置/主库/冷库包：包内恰是配置声明的 switched 表。

    配置另含一个 pending 项，确保实现不会误用全部 ``config.tables``。
    ``_UNLISTED`` 的合法 manifest 条目暂存起来，供额外表攻击用例恢复；
    它不是伪造哈希，也不是复用其他表的条目。
    """
    module = _load_module()
    config_path = tmp_path / "cold_archive.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "source_cutoff": "2025-03-31",
                "tables": [
                    *[
                        {
                            "table": name,
                            "reason": "测试 switched 授权域",
                            "source_cutoff": "2025-03-31",
                            "physical_switch": "switched",
                        }
                        for name in _SWITCHED
                    ],
                    {
                        "table": _PENDING,
                        "reason": "pending 不属于 DROP 授权集合",
                        "source_cutoff": "2025-03-31",
                        "physical_switch": "pending",
                    },
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "scope.duckdb"
    connection = duckdb.connect(str(db_path))
    try:
        for index, name in enumerate((*_SWITCHED, _UNLISTED)):
            connection.execute(
                f"CREATE TABLE {name} (stock_code VARCHAR, report_date DATE, value DOUBLE)"
            )
            connection.execute(
                f"INSERT INTO {name} VALUES "
                f"('000001', DATE '2020-12-31', {index + 0.5}), "
                f"('600519', DATE '2021-12-31', {index + 1.5})"
            )
    finally:
        connection.close()

    config = module.load_config(config_path)
    export_tables = [
        *config.switched_tables(),
        module.ColdTable(
            table=_UNLISTED,
            reason="先合法导出自己的条目，再把它移出授权包",
            source_cutoff="2025-03-31",
        ),
    ]
    pkg_dir = tmp_path / "pkg"
    module.export_package(module.TargetDatabase(db_path), export_tables, pkg_dir)
    manifest = json.loads((pkg_dir / "manifest.json").read_text(encoding="utf-8"))
    unlisted_entry = deepcopy(manifest["tables"].pop(_UNLISTED))
    _write_manifest(pkg_dir, manifest)

    return SimpleNamespace(
        module=module,
        config_path=config_path,
        db_path=db_path,
        pkg_dir=pkg_dir,
        unlisted_entry=unlisted_entry,
    )


@pytest.fixture
def cold_scope_unviewed(tmp_path: Path) -> SimpleNamespace:
    """尚未执行 --views：主库三张都是物理表，正好用来测两个拒绝方向。"""
    return _build_scope_package(tmp_path)


@pytest.fixture
def cold_scope(cold_scope_unviewed: SimpleNamespace) -> SimpleNamespace:
    """先导出三份合法 parquet，再用精确的两表包完成正常 views。"""
    cold = cold_scope_unviewed
    assert _run(cold, "--views") == cold.module.EXIT_OK
    return cold


def _assert_switched_views_and_parks_survive(cold: SimpleNamespace) -> None:
    kinds = _object_kinds(cold.db_path)
    for name in _SWITCHED:
        assert kinds[name] == "VIEW"
        assert kinds[f"{name}__cold_parked"] == "BASE TABLE"


def _assert_original_tables_untouched(cold: SimpleNamespace) -> None:
    """拒绝后主库必须一字未动：原表都还是物理表，没有视图也没有停车表。"""
    kinds = _object_kinds(cold.db_path)
    for name in (*_SWITCHED, _UNLISTED):
        assert kinds[name] == "BASE TABLE"
        assert f"{name}__cold_parked" not in kinds
    assert not any(kind == "VIEW" for kind in kinds.values())


def test_views_exact_switched_package_creates_views_only_for_authorized(
    cold_scope: SimpleNamespace,
) -> None:
    """反例：精确匹配的包必须正常建视图，且清单外物理表连改名都不能发生。"""
    cold = cold_scope
    _assert_switched_views_and_parks_survive(cold)
    kinds = _object_kinds(cold.db_path)
    assert kinds[_UNLISTED] == "BASE TABLE"
    assert f"{_UNLISTED}__cold_parked" not in kinds


def test_views_refuses_manifest_missing_a_switched_table(
    cold_scope_unviewed: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """原有物理表没进清单：--views 必须整体拒绝，不能把它留在热库（半冷半热）。"""
    cold = cold_scope_unviewed
    missing = _SWITCHED[0]
    manifest = json.loads((cold.pkg_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["tables"].pop(missing)
    _write_manifest(cold.pkg_dir, manifest)
    assert cold.module.verify_package(cold.pkg_dir).ok

    code = _run(cold, "--views")

    assert code == cold.module.EXIT_REFUSED
    assert f"缺 ['{missing}']" in caplog.text
    assert "多 []" in caplog.text
    _assert_original_tables_untouched(cold)


def test_views_refuses_valid_but_unlisted_manifest_entry(
    cold_scope_unviewed: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """额外条目自身完全合法，也绝不能把清单外物理表改名暴露成冷库视图。"""
    cold = cold_scope_unviewed
    manifest = json.loads((cold.pkg_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["tables"][_UNLISTED] = cold.unlisted_entry
    _write_manifest(cold.pkg_dir, manifest)
    assert cold.module.verify_package(cold.pkg_dir).ok

    code = _run(cold, "--views")

    assert code == cold.module.EXIT_REFUSED
    assert "缺 []" in caplog.text
    assert f"多 ['{_UNLISTED}']" in caplog.text
    _assert_original_tables_untouched(cold)


def test_drop_refuses_valid_but_unlisted_manifest_entry(
    cold_scope: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """额外条目自身完全合法，也绝不能扩大物理停车表的删除授权。"""
    cold = cold_scope
    entry = cold.unlisted_entry
    parquet = cold.pkg_dir / entry["file"]
    connection = duckdb.connect(str(cold.db_path))
    try:
        connection.execute(f"ALTER TABLE {_UNLISTED} RENAME TO {_UNLISTED}__cold_parked")
        connection.execute(
            f"CREATE VIEW {_UNLISTED} AS SELECT * FROM read_parquet("
            f"'{parquet.as_posix()}')"
        )
    finally:
        connection.close()
    manifest = json.loads((cold.pkg_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["tables"][_UNLISTED] = entry
    _write_manifest(cold.pkg_dir, manifest)
    assert cold.module.verify_package(cold.pkg_dir).ok

    code = _run(cold, "--drop")

    assert code == cold.module.EXIT_REFUSED
    assert _UNLISTED in caplog.text
    assert "缺 []" in caplog.text
    assert f"多 ['{_UNLISTED}']" in caplog.text
    _assert_switched_views_and_parks_survive(cold)
    kinds = _object_kinds(cold.db_path)
    assert kinds[_UNLISTED] == "VIEW"
    assert kinds[f"{_UNLISTED}__cold_parked"] == "BASE TABLE"


def test_drop_refuses_manifest_missing_a_switched_table(
    cold_scope: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """少登记一张授权表必须整体拒绝，不能静默漏删后仍报成功。"""
    cold = cold_scope
    missing = _SWITCHED[0]
    manifest = json.loads((cold.pkg_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["tables"].pop(missing)
    _write_manifest(cold.pkg_dir, manifest)
    assert cold.module.verify_package(cold.pkg_dir).ok

    code = _run(cold, "--drop")

    assert code == cold.module.EXIT_REFUSED
    assert f"缺 ['{missing}']" in caplog.text
    assert "多 []" in caplog.text
    _assert_switched_views_and_parks_survive(cold)


def test_drop_exact_switched_package_removes_only_authorized_parks(
    cold_scope: SimpleNamespace,
) -> None:
    """精确包正常删除；清单外的普通物理表不受 DDL 影响。"""
    cold = cold_scope

    assert _run(cold, "--drop") == cold.module.EXIT_OK

    kinds = _object_kinds(cold.db_path)
    for name in _SWITCHED:
        assert kinds[name] == "VIEW"
        assert f"{name}__cold_parked" not in kinds
    assert kinds[_UNLISTED] == "BASE TABLE"


# ─────────────── pending 协议：照常导出、算进总数，但绝不被写操作点名 ───────────────

_PENDING_SWITCHED = ("switched_alpha", "switched_beta")
_PENDING_ONLY = "pending_gamma"


def _count_rows(db_path: Path, name: str) -> int:
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        return int(connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
    finally:
        connection.close()


def _build_pending_scope_package(tmp_path: Path) -> SimpleNamespace:
    """2 张 switched + 1 张 pending；冷库包按清单契约**照常导出全部 3 张**。

    来源：cold_archive_split.py 的 ``ColdArchiveConfig.switched_tables()`` /
    ``pending_tables()`` docstring 与 config/cold_archive.yaml 的
    ``physical_switch`` 字段口径：pending = 已登记（照常导出、算进清单总数），
    但 schema.py 里 DDL 还在、主库仍是物理表，物理切换由主控按顺序执行。
    所以"包里有 pending 条目"是正常形态，而"写操作动了 pending 表"才是事故。
    """
    module = _load_module()
    config_path = tmp_path / "cold_archive_pending_scope.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "source_cutoff": "2025-03-31",
                "tables": [
                    {
                        "table": name,
                        "reason": "pending 协议测试：登记与物理切换是两件事",
                        "source_cutoff": "2025-03-31",
                        "physical_switch": (
                            "pending" if name == _PENDING_ONLY else "switched"
                        ),
                    }
                    for name in (*_PENDING_SWITCHED, _PENDING_ONLY)
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "pending_scope.duckdb"
    connection = duckdb.connect(str(db_path))
    try:
        for name in (*_PENDING_SWITCHED, _PENDING_ONLY):
            connection.execute(
                f"CREATE TABLE {name} (stock_code VARCHAR, report_date DATE, value DOUBLE)"
            )
            connection.execute(
                f"INSERT INTO {name} VALUES "
                f"('000001', DATE '2020-12-31', 1.5), "
                f"('600519', DATE '2021-12-31', 2.5)"
            )
    finally:
        connection.close()
    config = module.load_config(config_path)
    pkg_dir = tmp_path / "pending-pkg"
    module.export_package(module.TargetDatabase(db_path), config.tables, pkg_dir)
    return SimpleNamespace(
        module=module, config_path=config_path, db_path=db_path, pkg_dir=pkg_dir
    )


def test_authorized_write_tables_authorizes_only_switched_even_if_pending_in_package(
    cold_scope_unviewed: SimpleNamespace,
) -> None:
    """共享 helper：包里有 pending 条目是合法的，但写授权只能返回 switched 集合。"""
    cold = cold_scope_unviewed
    config = cold.module.load_config(cold.config_path)
    manifest = {"tables": {name: {} for name in (*_SWITCHED, _PENDING)}}

    authorized = cold.module.authorized_write_tables(
        config, manifest, mode="views", action="建视图"
    )

    assert authorized == tuple(sorted(_SWITCHED)), "写授权必须只含 switched_tables()"
    assert _PENDING not in authorized


def test_authorized_write_tables_refuses_unlisted_entry_with_shared_message(
    cold_scope_unviewed: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """同一 helper 的拒绝口径：清单外条目是"多"，且用统一措辞记录（不再有第二套比较）。"""
    cold = cold_scope_unviewed
    config = cold.module.load_config(cold.config_path)
    manifest = {"tables": {name: {} for name in (*_SWITCHED, _PENDING, _UNLISTED)}}

    authorized = cold.module.authorized_write_tables(
        config, manifest, mode="views", action="建视图"
    )

    assert authorized is None
    assert f"多 ['{_UNLISTED}']" in caplog.text
    assert "缺 []" in caplog.text


def test_views_accepts_exported_pending_entry_and_never_touches_pending_table(
    tmp_path: Path,
) -> None:
    """split 写操作路线：包里带 pending 条目（导出口径）仍可 --views，但只动 switched。

    旧实现要求包集合与 switched_tables() **严格相等**，会把正常导出的包（含 pending）
    误拒；反过来若按 config.tables 动手，又会把 pending 物理表提前转成只读视图。
    本用例同时钉住两个方向。
    """
    cold = _build_pending_scope_package(tmp_path)
    manifest = json.loads((cold.pkg_dir / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["tables"]) == {*_PENDING_SWITCHED, _PENDING_ONLY}

    code = cold.module.main(
        [
            "--views",
            "--config",
            str(cold.config_path),
            "--pkg",
            str(cold.pkg_dir),
            "--db",
            str(cold.db_path),
            "--yes",
        ]
    )

    assert code == cold.module.EXIT_OK
    kinds = _object_kinds(cold.db_path)
    for name in _PENDING_SWITCHED:
        assert kinds[name] == "VIEW"
        assert kinds[f"{name}__cold_parked"] == "BASE TABLE"
    assert kinds[_PENDING_ONLY] == "BASE TABLE", "pending 表不得被转成视图"
    assert f"{_PENDING_ONLY}__cold_parked" not in kinds, "pending 表不得被改名停车"
    assert _count_rows(cold.db_path, _PENDING_ONLY) == 2
