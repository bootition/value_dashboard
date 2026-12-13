"""冷库物理切换 DDL 授权有界 AST 证明（task-88，2026-12-13）。

覆盖：
- 真实 scripts/cold_archive_switch.py 的四个 DDL 调用点被证成结构化 descriptor：
  create 侧（~551）的 DROP INDEX / ALTER TABLE RENAME / CREATE VIEW 必须各自
  识别目标实体，不得被当成无写入危害，也不得冒充 DROP TABLE 检查；drop 侧
  （~655）的 DROP TABLE 目标必须是「有权限表 + __cold_parked」。
- 证明读取真实 sibling 定义：SPLIT_SCRIPT 字面路径 → cold_archive_split.py 的
  PARKED_SUFFIX / switched_tables / manifest present/required/allowed /
  None 拒绝；不按 _load_split_module 或函数名放行。
- fail-closed 反例：直接改真实源码副本（raw _ident、死 None guard、
  switched→config.tables、present=set(allowed)、未知 append、DELETE 冒充
  DROP、去掉 suffix、外部 namespace alias、弱化 identifier regex）都必须
  unsupported 且 descriptors == []。

本文件不 import 主导航扫描器，证明模块也不 import 它（防循环）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts._cold_ddl_ast import (  # noqa: E402
    EXPECTED_OPERATIONS,
    ColdDdlProof,
    prove_cold_archive_ddl,
)

SWITCH_SCRIPT = SCRIPTS_DIR / "cold_archive_switch.py"
SPLIT_SCRIPT = SCRIPTS_DIR / "cold_archive_split.py"


def _mutated_proof(
    tmp_path: Path,
    *,
    switch_mutations: tuple[tuple[str, str], ...] = (),
    split_mutations: tuple[tuple[str, str], ...] = (),
) -> ColdDdlProof:
    """Copy the REAL sources, apply one exact mutation each, then prove the copy.

    The copies live in <tmp>/scripts/ so the literal
    Path(__file__).resolve().parents[1] / "scripts" / ... resolution still
    points at the copied sibling. No production file is touched.
    """
    switch_source = SWITCH_SCRIPT.read_text(encoding="utf-8")
    split_source = SPLIT_SCRIPT.read_text(encoding="utf-8")
    for old, new in switch_mutations:
        assert switch_source.count(old) == 1, f"mutation must be unique: {old!r}"
        switch_source = switch_source.replace(old, new, 1)
    for old, new in split_mutations:
        assert split_source.count(old) == 1, f"mutation must be unique: {old!r}"
        split_source = split_source.replace(old, new, 1)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "cold_archive_switch.py").write_text(switch_source, encoding="utf-8")
    (scripts_dir / "cold_archive_split.py").write_text(split_source, encoding="utf-8")
    return prove_cold_archive_ddl(scripts_dir / "cold_archive_switch.py")


def _assert_unsupported(proof: ColdDdlProof, reason_fragment: str) -> None:
    assert proof.status == "unsupported"
    assert not proof.proved
    assert proof.descriptors == ()
    assert proof.unsupported
    assert any(reason_fragment in reason for reason in proof.unsupported), proof.unsupported


_QUOTE = chr(39)
_DQUOTE = chr(34)


def _ident_return(*, escape: bool) -> str:
    """Exact source text of the real _ident return, rebuilt without quote soup."""
    quoted = _QUOTE + _DQUOTE + _QUOTE
    if not escape:
        return "    return " + quoted + " + name + " + quoted
    return (
        "    return "
        + quoted
        + " + name.replace("
        + quoted
        + ", "
        + _QUOTE
        + _DQUOTE
        + _DQUOTE
        + _QUOTE
        + ") + "
        + quoted
    )


def test_real_cold_switch_ddl_proofs_are_structured_and_distinct() -> None:
    proof = prove_cold_archive_ddl(SWITCH_SCRIPT)

    assert proof.proved
    assert proof.status == "proved"
    assert proof.unsupported == ()
    assert proof.split_path == str(SPLIT_SCRIPT.resolve())
    assert len(proof.descriptors) == len(EXPECTED_OPERATIONS)

    by_operation = {item["operation"]: item for item in proof.descriptors}
    assert set(by_operation) == set(EXPECTED_OPERATIONS)
    # 551 的三条 DDL 不能被折叠成一个 DROP TABLE 检查，也不能被漏掉。
    create_operations = {
        item["operation"]
        for item in proof.descriptors
        if item["authority"]["entrypoint"] == "create_views"
    }
    assert create_operations == {"drop_index", "alter_table_rename", "create_view"}
    assert "drop_table" not in create_operations

    for descriptor in proof.descriptors:
        assert json.loads(json.dumps(descriptor)) == descriptor  # 可序列化
        authority = descriptor["authority"]
        assert authority["table_set"] == "config.switched_tables()"
        assert authority["inventory_set"].startswith("config.tables")
        assert authority["manifest_required"] == "switched_tables"
        assert authority["manifest_present"] == "manifest['tables']"
        assert authority["manifest_allowed"] == "config.tables"
        assert authority["none_rejection_dominates"] is True
        assert descriptor["evidence"]
        assert isinstance(descriptor["site"]["execute_line"], int)

    drop = by_operation["drop_table"]
    assert drop["target"]["entity"] == "table"
    assert drop["target"]["suffix"] == "__cold_parked"
    assert drop["target"]["name"].endswith("__cold_parked")
    assert drop["target"]["requires_parked_suffix"] is True

    rename = by_operation["alter_table_rename"]
    assert rename["target"]["entity"] == "table"
    assert rename["target"]["from"] == "<authorized_table>"
    assert rename["target"]["to"] == "<authorized_table>__cold_parked"

    drop_index = by_operation["drop_index"]
    assert drop_index["target"]["entity"] == "index"
    assert drop_index["target"]["enclosing_table"] == "<authorized_table>"
    assert by_operation["create_view"]["target"]["entity"] == "view"
    # create 的三条语句来自同一个 execute 循环（同一个事务），但语义各自独立。
    create_execute_lines = {
        item["site"]["execute_line"]
        for item in proof.descriptors
        if item["authority"]["entrypoint"] == "create_views"
    }
    assert len(create_execute_lines) == 1
    assert drop["site"]["execute_line"] not in create_execute_lines
    # drop 的 DDL 必须由 --yes/execute 门禁支配；create 侧无该门禁。
    assert "execute" in drop["authority"]["dry_run_gate"]
    for operation in ("drop_index", "alter_table_rename", "create_view"):
        assert by_operation[operation]["authority"]["dry_run_gate"] is None


def test_parked_suffix_must_be_a_real_literal_definition(tmp_path: Path) -> None:
    empty_suffix = _mutated_proof(
        tmp_path / "empty",
        split_mutations=(('PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = ""'),),
    )
    _assert_unsupported(empty_suffix, "parked_suffix")

    alias_suffix = _mutated_proof(
        tmp_path / "alias",
        split_mutations=(('PARKED_SUFFIX = "__cold_parked"', "PARKED_SUFFIX = OTHER_SUFFIX"),),
    )
    _assert_unsupported(alias_suffix, "not_a_literal_constant")


def test_raw_or_non_escaping_ident_definition_fails(tmp_path: Path) -> None:
    raw = _mutated_proof(
        tmp_path / "raw",
        switch_mutations=(
            (_ident_return(escape=True), "    return name"),
        ),
    )
    _assert_unsupported(raw, "escape_helper")

    unescaped = _mutated_proof(
        tmp_path / "unescaped",
        switch_mutations=(
            (_ident_return(escape=True), _ident_return(escape=False)),
        ),
    )
    _assert_unsupported(unescaped, "escape_helper_does_not_escape")


def test_dead_none_guard_does_not_authorize_ddl(tmp_path: Path) -> None:
    dead = _mutated_proof(
        tmp_path / "dead",
        switch_mutations=(
            (
                "    if authorized is None:\n        return EXIT_REFUSED",
                '    if authorized is None:\n        logger.error("missing authorization")',
            ),
        ),
    )
    _assert_unsupported(dead, "main_none_rejection_missing")


def test_authorized_must_come_from_switched_tables_not_config_tables(tmp_path: Path) -> None:
    proof = _mutated_proof(
        tmp_path / "switched",
        split_mutations=(
            (
                "authorized = tuple(sorted(cold.table for cold in config.switched_tables()))",
                "authorized = tuple(sorted(cold.table for cold in config.tables))",
            ),
        ),
    )
    _assert_unsupported(proof, "authorizer_not_switched_tables")


def test_manifest_present_must_be_read_from_manifest_not_allowed_set(tmp_path: Path) -> None:
    proof = _mutated_proof(
        tmp_path / "present",
        split_mutations=(
            ('present = set(manifest.get("tables") or {})', "present = set(allowed)"),
        ),
    )
    _assert_unsupported(proof, "scope_helper_present_not_manifest")


def test_unknown_or_swapped_sql_append_fails(tmp_path: Path) -> None:
    delete_swap = _mutated_proof(
        tmp_path / "delete",
        switch_mutations=(
            ('statements.append(f"DROP TABLE {_ident(parked)}")', 'statements.append(f"DELETE FROM {_ident(parked)}")'),
        ),
    )
    _assert_unsupported(delete_swap, "sql_template_not_allowed")

    # DROP TABLE 不能直接落在授权表名上：必须带 __cold_parked 停车后缀。
    missing_suffix = _mutated_proof(
        tmp_path / "no-suffix",
        switch_mutations=(
            ('statements.append(f"DROP TABLE {_ident(parked)}")', 'statements.append(f"DROP TABLE {_ident(name)}")'),
        ),
    )
    _assert_unsupported(missing_suffix, "sql_template_not_allowed")

    unknown_append = _mutated_proof(
        tmp_path / "unknown",
        switch_mutations=(
            ('statements.append(f"DROP TABLE {_ident(parked)}")', "statements.append(build_statement(parked))"),
        ),
    )
    _assert_unsupported(unknown_append, "append_not_sql_literal")


def test_external_namespace_alias_fails(tmp_path: Path) -> None:
    proof = _mutated_proof(
        tmp_path / "external",
        switch_mutations=(
            (
                "    split = _load_split_module()\n    pkg_dir = pkg_dir.expanduser().resolve()",
                '    split = importlib.import_module("cold_archive_split")\n    pkg_dir = pkg_dir.expanduser().resolve()',
            ),
        ),
    )
    _assert_unsupported(proof, "namespace_binding_not_loader_call")


def test_weakened_identifier_regex_fails_closed(tmp_path: Path) -> None:
    proof = _mutated_proof(
        tmp_path / "regex",
        split_mutations=(
            ('_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")', '_IDENTIFIER_RE = re.compile(r".*")'),
        ),
    )
    _assert_unsupported(proof, "config_table_identifier_regex_not_verified")


def test_missing_source_returns_explicit_unsupported(tmp_path: Path) -> None:
    proof = prove_cold_archive_ddl(tmp_path / "does-not-exist.py")
    assert proof.status == "unsupported"
    assert proof.descriptors == ()
    assert proof.unsupported


def test_proof_module_does_not_import_main_scanner_or_runtime_deps() -> None:
    module_source = (SCRIPTS_DIR / "_cold_ddl_ast.py").read_text(encoding="utf-8")
    assert "verify_no_dangerous_maintenance" not in module_source
    assert "import yaml" not in module_source
    assert "from scripts." not in module_source
