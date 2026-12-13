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
import os
import sys
from pathlib import Path

import pytest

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
    extra_files: dict[str, str] | None = None,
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
    for name, content in (extra_files or {}).items():
        (scripts_dir / name).write_text(content, encoding="utf-8")
    return prove_cold_archive_ddl(scripts_dir / "cold_archive_switch.py")


def _assert_unsupported(proof: ColdDdlProof, reason_fragment: str) -> None:
    assert proof.status == "unsupported"
    assert not proof.proved
    assert proof.descriptors == ()
    assert proof.unsupported
    assert any(reason_fragment in reason for reason in proof.unsupported), proof.unsupported


def _assert_unsupported_any(proof: ColdDdlProof, *fragments: str) -> None:
    assert proof.status == "unsupported"
    assert not proof.proved
    assert proof.descriptors == ()
    assert any(
        fragment in reason
        for fragment in fragments
        for reason in proof.unsupported
    ), proof.unsupported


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
    _assert_unsupported(dead, "main_none_guard_missing")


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
    _assert_unsupported(proof, "config_table_identifier_regex_weakened")


def test_missing_source_returns_explicit_unsupported(tmp_path: Path) -> None:
    proof = prove_cold_archive_ddl(tmp_path / "does-not-exist.py")
    assert proof.status == "unsupported"
    assert proof.descriptors == ()
    assert proof.unsupported


def test_authorized_rebinding_or_augmentation_fails(tmp_path: Path) -> None:
    call = (
        "    authorized = split.authorized_write_tables(\n"
        "        config, package.manifest, mode=write_mode, action=write_action\n"
        "    )"
    )
    rebinding = _mutated_proof(
        tmp_path / "rebinding",
        switch_mutations=((call, "    authorized = tuple(_expected_names(config))\n" + call),),
    )
    _assert_unsupported(rebinding, "main_authorized_rebound")

    augmented = _mutated_proof(
        tmp_path / "augmented",
        split_mutations=(
            (
                "    authorized = tuple(sorted(cold.table for cold in config.switched_tables()))",
                "    authorized = tuple(sorted(cold.table for cold in config.switched_tables()))\n"
                '    authorized += ("__extra__",)',
            ),
        ),
    )
    _assert_unsupported(augmented, "authorizer_authorized_rebound")


def test_none_guard_inside_constant_false_branch_does_not_dominate(tmp_path: Path) -> None:
    proof = _mutated_proof(
        tmp_path / "dead-guard",
        switch_mutations=(
            (
                "    if authorized is None:\n        return EXIT_REFUSED",
                "    if False:\n        if authorized is None:\n            return EXIT_REFUSED",
            ),
        ),
    )
    _assert_unsupported(proof, "main_none_guard_missing")


def test_execute_authority_must_be_bool_args_yes_and_stay_unchanged(tmp_path: Path) -> None:
    literal_false = _mutated_proof(
        tmp_path / "exec-false",
        switch_mutations=(("    execute = bool(args.yes)", "    execute = False"),),
    )
    _assert_unsupported(literal_false, "execute_source_not_bool")

    literal_true = _mutated_proof(
        tmp_path / "exec-true",
        switch_mutations=(("    execute = bool(args.yes)", "    execute = bool(True)"),),
    )
    _assert_unsupported(literal_true, "execute_source_not_args_yes")

    other_source = _mutated_proof(
        tmp_path / "exec-other",
        switch_mutations=(("    execute = bool(args.yes)", "    execute = bool(args.dry_run)"),),
    )
    _assert_unsupported(other_source, "execute_source_not_args_yes")

    literal_argument = _mutated_proof(
        tmp_path / "exec-arg",
        switch_mutations=(
            (
                "        code = drop_tables(target, package, authorized, execute=execute)",
                "        code = drop_tables(target, package, authorized, execute=True)",
            ),
        ),
    )
    _assert_unsupported(literal_argument, "drop_execute_argument_not_bool_args_yes")

    callee_rebound = _mutated_proof(
        tmp_path / "exec-callee",
        switch_mutations=(
            (
                "    with target.writer() as connection:\n        _revalidate_drop_actions(connection, actions)",
                "    execute = True\n"
                "    with target.writer() as connection:\n        _revalidate_drop_actions(connection, actions)",
            ),
        ),
    )
    _assert_unsupported(callee_rebound, "drop_execute_parameter_rebound")


def test_extra_entry_call_must_use_the_authorized_table_set(tmp_path: Path) -> None:
    proof = _mutated_proof(
        tmp_path / "extra-entry",
        switch_mutations=(
            (
                "    if args.create_views:\n        if args.dry_run:",
                "    create_views(target, package, config.tables)\n"
                "    if args.create_views:\n        if args.dry_run:",
            ),
        ),
    )
    _assert_unsupported(proof, "main_entry_not_authorized")


def test_unproven_execute_sinks_are_audited_not_ignored(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    literal_sink = _mutated_proof(
        tmp_path / "literal-sink",
        switch_mutations=(
            (guard, guard + '\n    target.reader().execute("DROP TABLE stock_beta")'),
        ),
    )
    _assert_unsupported(literal_sink, "unproven_execute_sink")

    unknown_sink = _mutated_proof(
        tmp_path / "unknown-sink",
        switch_mutations=((guard, guard + "\n    target.reader().execute(_build_sql())"),),
    )
    _assert_unsupported(unknown_sink, "unproven_execute_sink")

    sibling_entry = _mutated_proof(
        tmp_path / "sibling-entry",
        switch_mutations=(
            (
                guard,
                guard + "\n    split.drop_parked_tables(target, package.manifest)",
            ),
        ),
    )
    _assert_unsupported(sibling_entry, "sibling_write_entry_called")


def test_statements_list_alias_or_helper_escape_fails(tmp_path: Path) -> None:
    init = (
        "    statements: list[str] = []\n"
        "    actions: list[dict[str, Any]] = []\n"
        "    errors: list[str] = []"
    )
    alias = _mutated_proof(
        tmp_path / "alias",
        switch_mutations=(
            (
                init,
                "    statements: list[str] = []\n"
                "    leak = statements\n"
                '    leak.append("DELETE FROM stock_beta")\n'
                "    actions: list[dict[str, Any]] = []\n"
                "    errors: list[str] = []",
            ),
        ),
    )
    _assert_unsupported_any(alias, "statements_identity_escaped", "opaque_sql_escape")

    helper = _mutated_proof(
        tmp_path / "helper",
        switch_mutations=(
            (
                init,
                "    statements: list[str] = []\n"
                "    _purge(statements, name)\n"
                "    actions: list[dict[str, Any]] = []\n"
                "    errors: list[str] = []",
            ),
        ),
    )
    _assert_unsupported_any(helper, "statements_identity_escaped", "opaque_sql_escape")


def test_index_query_must_filter_and_bind_the_authorized_table(tmp_path: Path) -> None:
    no_predicate = _mutated_proof(
        tmp_path / "no-predicate",
        switch_mutations=(
            (
                '"SELECT index_name FROM duckdb_indexes() WHERE table_name = ?", [table]',
                '"SELECT index_name FROM duckdb_indexes()", [table]',
            ),
        ),
    )
    _assert_unsupported(no_predicate, "index_query_missing_table_filter")

    no_bind = _mutated_proof(
        tmp_path / "no-bind",
        switch_mutations=(
            (
                '"SELECT index_name FROM duckdb_indexes() WHERE table_name = ?", [table]',
                '"SELECT index_name FROM duckdb_indexes() WHERE table_name = ?", []',
            ),
        ),
    )
    _assert_unsupported(no_bind, "index_query_params_not_authorized_table")


def test_namespace_bindings_must_share_one_sibling_source(tmp_path: Path) -> None:
    split_source = SPLIT_SCRIPT.read_text(encoding="utf-8")
    evil_source = split_source.replace('PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = "__evil_parked"', 1)
    assert evil_source != split_source
    evil_loader = (
        "def _load_evil_module() -> Any:\n"
        '    name = "vd_cold_archive_split_evil"\n'
        '    spec = importlib.util.spec_from_file_location(\n'
        '        name, PROJECT_ROOT / "scripts" / "cold_archive_split_evil.py"\n'
        "    )\n"
        "    if spec is None or spec.loader is None:\n"
        '        raise SwitchError("evil")\n'
        "    module = importlib.util.module_from_spec(spec)\n"
        "    sys.modules[name] = module\n"
        "    spec.loader.exec_module(module)\n"
        "    return module\n"
        "\n\n"
    )
    proof = _mutated_proof(
        tmp_path / "namespace-diverge",
        switch_mutations=(
            ("def _load_split_module() -> Any:", evil_loader + "def _load_split_module() -> Any:"),
            (
                "    split = _load_split_module()\n    offenders: list[dict[str, Any]] = []",
                "    split = _load_evil_module()\n    offenders: list[dict[str, Any]] = []",
            ),
        ),
        extra_files={"cold_archive_split_evil.py": evil_source},
    )
    _assert_unsupported_any(
        proof, "namespace_bindings_diverge", "loader_", "unexpected_sys_modules_write"
    )


def test_identifier_guard_must_raise_from_the_validated_table_name(tmp_path: Path) -> None:
    guard = (
        "        if not isinstance(name, str) or not _IDENTIFIER_RE.match(name):\n"
        '            raise ValueError(f"冷库清单表名非法: {name!r}")'
    )
    raise_to_pass = _mutated_proof(
        tmp_path / "raise-pass",
        split_mutations=((guard, "        if not isinstance(name, str) or not _IDENTIFIER_RE.match(name):\n            pass"),),
    )
    _assert_unsupported(raise_to_pass, "config_table_identifier_guard_not_bound")

    commented_guard = _mutated_proof(
        tmp_path / "comment-guard",
        split_mutations=((guard, "        # identifier guard removed"),),
    )
    _assert_unsupported(commented_guard, "config_table_identifier_guard_not_bound")

    fake_borrow = _mutated_proof(
        tmp_path / "fake-regex",
        split_mutations=(
            (
                '_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")',
                '_IDENTIFIER_RE = re.compile(r".*")\n'
                '_FAKE_RE = re.compile(r"^[a-z_][a-z0-9_]*$")\n\n\n'
                "def _fake_check(value):\n    return _FAKE_RE.match(value)",
            ),
        ),
    )
    _assert_unsupported(fake_borrow, "config_table_identifier_regex_weakened")


def test_yes_flag_requires_store_true_and_literal_false_default(tmp_path: Path) -> None:
    yes_line = (
        '    parser.add_argument("--yes", action="store_true", '
        'help="--drop-tables 真正执行（默认 dry-run）")'
    )
    truthy_default = _mutated_proof(
        tmp_path / "yes-default",
        switch_mutations=((yes_line, yes_line.replace('action="store_true", ', 'action="store_true", default=True, ')),),
    )
    _assert_unsupported(truthy_default, "yes_flag_default_not_literal_false")

    variable_default = _mutated_proof(
        tmp_path / "yes-variable",
        switch_mutations=((yes_line, yes_line.replace('action="store_true", ', 'action="store_true", default=DRY_RUN, ')),),
    )
    _assert_unsupported(variable_default, "yes_flag_default_not_literal_false")

    wrong_action = _mutated_proof(
        tmp_path / "yes-action",
        switch_mutations=((yes_line, yes_line.replace('action="store_true"', 'action="store_false"')),),
    )
    _assert_unsupported(wrong_action, "yes_flag_action_not_store_true")


def test_execute_bool_must_not_be_shadowed_or_conditionally_bound(tmp_path: Path) -> None:
    execute_line = "    execute = bool(args.yes)"
    shadowed = _mutated_proof(
        tmp_path / "bool-shadow",
        switch_mutations=((execute_line, "    bool = _truth\n" + execute_line),),
    )
    _assert_unsupported(shadowed, "bool_builtin_shadowed")

    conditional = _mutated_proof(
        tmp_path / "bool-conditional",
        switch_mutations=((execute_line, "    if _flag:\n        bool = _truth\n" + execute_line),),
    )
    _assert_unsupported(conditional, "bool_builtin_shadowed")

    late = _mutated_proof(
        tmp_path / "bool-late",
        switch_mutations=((execute_line, execute_line + "\n    bool = _truth"),),
    )
    _assert_unsupported(late, "bool_builtin_shadowed")


def test_readonly_sink_forms_and_write_pragmas_fail_closed(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    mutations = {
        "getattr": '    getattr(connection, "execute")("DELETE FROM stock_beta")',
        "duckdb-sql": '    duckdb.sql("DROP TABLE stock_beta")',
        "pragma-write": '    connection.execute("PRAGMA journal_mode=WAL")',
        "explain-dml": '    connection.execute("EXPLAIN ANALYZE DELETE FROM stock_beta")',
    }
    for name, statement in mutations.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((guard, guard + "\n" + statement),),
        )
        _assert_unsupported(proof, "unproven_execute_sink")


def test_sink_closure_covers_main_reachable_sibling_helpers(tmp_path: Path) -> None:
    proof = prove_cold_archive_ddl(SWITCH_SCRIPT)
    assert proof.proved
    assert any(
        "main-reachable sibling" in evidence
        for descriptor in proof.descriptors
        for evidence in descriptor["evidence"]
    )
    poisoned_sibling = _mutated_proof(
        tmp_path / "sibling-write",
        split_mutations=(
            ('f"SELECT COUNT(*) FROM {_ident(name)}"', 'f"DELETE FROM {_ident(name)}"'),
        ),
    )
    _assert_unsupported(poisoned_sibling, "unproven_execute_sink")


def test_runtime_loader_ignores_poisoned_sys_modules_cache() -> None:
    import importlib.util
    import types

    module_name = "vd_cold_archive_switch_loader_regression"
    spec = importlib.util.spec_from_file_location(module_name, SWITCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    switch_module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = switch_module
    saved = sys.modules.get("vd_cold_archive_split")
    poisoned = types.SimpleNamespace(PARKED_SUFFIX="__poisoned__")
    sys.modules["vd_cold_archive_split"] = poisoned
    try:
        spec.loader.exec_module(switch_module)
        loaded = switch_module._load_split_module()
        assert loaded.PARKED_SUFFIX == "__cold_parked"
        assert loaded is not poisoned
        assert sys.modules["vd_cold_archive_split"].PARKED_SUFFIX == "__cold_parked"
    finally:
        sys.modules.pop(module_name, None)
        if saved is None:
            sys.modules.pop("vd_cold_archive_split", None)
        else:
            sys.modules["vd_cold_archive_split"] = saved


def test_line_shifts_do_not_change_the_proof(tmp_path: Path) -> None:
    proof = _mutated_proof(
        tmp_path / "line-shift",
        switch_mutations=(("import argparse\n", "import argparse\n\n\n# shifted comment\n"),),
        split_mutations=(("import logging\n", "import logging\n\n\n# shifted comment\n"),),
    )
    assert proof.proved
    assert len(proof.descriptors) == 4


def test_container_and_field_capability_escapes_fail(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    list_escape = _mutated_proof(
        tmp_path / "list-escape",
        switch_mutations=(
            (
                guard,
                guard
                + '\n    external_runner.purge([target], len(authorized))',
            ),
        ),
    )
    _assert_unsupported(list_escape, "opaque_capability_escape")

    dict_escape = _mutated_proof(
        tmp_path / "dict-escape",
        switch_mutations=(
            (
                guard,
                guard
                + '\n    external_writer.apply({"t": target, "a": authorized})',
            ),
        ),
    )
    _assert_unsupported(dict_escape, "opaque_capability_escape")

    field_escape = _mutated_proof(
        tmp_path / "field-escape",
        switch_mutations=(
            (
                guard,
                guard
                + "\n    holder = types.SimpleNamespace()\n"
                + "    holder.conn = target\n"
                + "    external_runner.purge(holder)",
            ),
        ),
    )
    _assert_unsupported_any(
        field_escape,
        "opaque_capability_escape",
        "loader_write_target_not_fresh",
    )


def test_keyed_and_local_sql_execute_alias_sinks(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    local_sql = _mutated_proof(
        tmp_path / "local-sql-alias",
        switch_mutations=(
            (
                "    return offenders",
                '    sql = "DELETE FROM stock_beta"\n'
                "    handlers = [connection.execute]\n"
                "    handlers[0](sql)\n"
                "    return offenders",
            ),
        ),
    )
    _assert_unsupported_any(
        local_sql, "alias_execute_sink_unproven", "opaque_sql_escape"
    )

    keyed = _mutated_proof(
        tmp_path / "keyed-alias",
        switch_mutations=(
            (
                guard,
                guard
                + '\n    mapping = {"execute": target.execute}\n'
                + '    mapping["execute"]("DELETE FROM stock_beta")',
            ),
        ),
    )
    _assert_unsupported_any(keyed, "alias_execute_sink_unproven", "opaque_sql_escape")

    field = _mutated_proof(
        tmp_path / "field-alias",
        switch_mutations=(
            (
                guard,
                guard
                + "\n    holder = types.SimpleNamespace()\n"
                + "    holder.run = target.execute\n"
                + '    holder.run("DELETE FROM stock_beta")',
            ),
        ),
    )
    _assert_unsupported_any(
        field,
        "alias_execute_sink_unproven",
        "opaque_sql_escape",
        "opaque_capability_escape",
        "loader_write_target_not_fresh",
    )


def test_loader_cache_validation_matrix_and_identity() -> None:
    import importlib.util
    import types

    module_name = "vd_cold_archive_switch_loader_matrix"
    spec = importlib.util.spec_from_file_location(module_name, SWITCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    switch_module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = switch_module
    saved = sys.modules.get("vd_cold_archive_split")
    try:
        spec.loader.exec_module(switch_module)
        split_module = switch_module._load_split_module()
        assert switch_module._load_split_module() is split_module
        validate = switch_module._is_current_split_module
        assert validate(split_module) is True
        marker = split_module._cold_archive_split_mtime

        assert validate(types.SimpleNamespace()) is False
        bare = types.ModuleType("vd_cold_archive_split")
        assert validate(bare) is False
        wrong_origin = types.ModuleType("vd_cold_archive_split")
        wrong_origin.__spec__ = types.SimpleNamespace(origin="/tmp/evil_split.py")
        wrong_origin.__file__ = str(SPLIT_SCRIPT)
        wrong_origin._cold_archive_split_mtime = marker
        assert validate(wrong_origin) is False
        wrong_file = types.ModuleType("vd_cold_archive_split")
        wrong_file.__spec__ = types.SimpleNamespace(origin=str(SPLIT_SCRIPT))
        wrong_file.__file__ = "/tmp/evil_split.py"
        wrong_file._cold_archive_split_mtime = marker
        assert validate(wrong_file) is False
        missing_marker = types.ModuleType("vd_cold_archive_split")
        missing_marker.__spec__ = types.SimpleNamespace(origin=str(SPLIT_SCRIPT))
        missing_marker.__file__ = str(SPLIT_SCRIPT)
        assert validate(missing_marker) is False
        stale_marker = types.ModuleType("vd_cold_archive_split")
        stale_marker.__spec__ = types.SimpleNamespace(origin=str(SPLIT_SCRIPT))
        stale_marker.__file__ = str(SPLIT_SCRIPT)
        stale_marker._cold_archive_split_mtime = marker + 1
        assert validate(stale_marker) is False
        invalid_marker = types.ModuleType("vd_cold_archive_split")
        invalid_marker.__spec__ = types.SimpleNamespace(origin=str(SPLIT_SCRIPT))
        invalid_marker.__file__ = str(SPLIT_SCRIPT)
        invalid_marker._cold_archive_split_mtime = "not-a-marker"
        assert validate(invalid_marker) is False
    finally:
        sys.modules.pop(module_name, None)
        if saved is None:
            sys.modules.pop("vd_cold_archive_split", None)
        else:
            sys.modules["vd_cold_archive_split"] = saved


def test_opaque_external_capability_and_sql_escapes_fail(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    registry_escape = _mutated_proof(
        tmp_path / "external-registry",
        switch_mutations=(
            (guard, guard + "\n    external_writer.apply(target, authorized)"),
        ),
    )
    _assert_unsupported(registry_escape, "opaque_capability_escape")

    connection_escape = _mutated_proof(
        tmp_path / "external-connection",
        switch_mutations=(
            (
                "    return offenders",
                '    external_runner.purge(connection, "DELETE FROM stock_beta")\n    return offenders',
            ),
        ),
    )
    _assert_unsupported(connection_escape, "opaque_capability_escape")


def test_execute_bound_method_alias_is_a_sink_not_a_name_shortcut(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    capability_alias = _mutated_proof(
        tmp_path / "alias-capability",
        switch_mutations=(
            (
                guard,
                guard
                + "\n    handler = target.execute\n"
                + '    handler("DELETE FROM stock_beta")',
            ),
        ),
    )
    _assert_unsupported_any(
        capability_alias,
        "alias_execute_sink_unproven",
        "opaque_sql_escape",
        "opaque_capability_escape",
    )

    unknown_receiver = _mutated_proof(
        tmp_path / "alias-unknown",
        switch_mutations=(
            (
                guard,
                guard
                + "\n    handler = model_name.execute\n"
                + '    handler("DELETE FROM stock_beta")',
            ),
        ),
    )
    _assert_unsupported_any(unknown_receiver, "alias_execute_sink_unproven", "opaque_sql_escape")


def test_pure_logging_with_derived_capability_arguments_stays_proved(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    proof = _mutated_proof(
        tmp_path / "logging",
        switch_mutations=(
            (
                guard,
                guard + '\n    logger.info("authorized count: %d", len(authorized))',
            ),
        ),
    )
    assert proof.proved
    assert len(proof.descriptors) == 4


def test_container_builtins_and_receiver_paths_preserve_capability(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    for name, statement in {
        "list": "external_runner.purge(list(authorized))",
        "tuple": "external_runner.purge(tuple([authorized]))",
        "dict": "external_runner.purge(dict(c=connection))",
    }.items():
        proof = _mutated_proof(
            tmp_path / f"builtin-{name}",
            switch_mutations=((guard, guard + "\n    " + statement),),
        )
        _assert_unsupported(proof, "opaque_capability_escape")

    field_path = _mutated_proof(
        tmp_path / "field-path",
        switch_mutations=(
            (
                guard,
                guard
                + "\n    holder = types.SimpleNamespace()\n"
                + "    holder.conn = target\n"
                + "    external_runner.purge(holder.conn.writer())",
            ),
        ),
    )
    _assert_unsupported_any(
        field_path,
        "opaque_capability_escape",
        "loader_write_target_not_fresh",
    )

    method_path = _mutated_proof(
        tmp_path / "method-path",
        switch_mutations=((guard, guard + "\n    external_runner.purge(target.writer)"),),
    )
    _assert_unsupported(method_path, "opaque_capability_escape")


def test_local_helper_sql_parameter_taint_reaches_opaque_calls(tmp_path: Path) -> None:
    helper = (
        "def _purge_value(v):\n"
        "    external_runner.purge(v)\n"
        "\n\n"
    )
    proof = _mutated_proof(
        tmp_path / "sql-taint",
        switch_mutations=(
            (
                "def _load_split_module() -> Any:",
                helper + "def _load_split_module() -> Any:",
            ),
            (
                "    if authorized is None:\n        return EXIT_REFUSED",
                "    if authorized is None:\n        return EXIT_REFUSED\n"
                '    _purge_value("DELETE FROM stock_beta")',
            ),
        ),
    )
    _assert_unsupported(proof, "opaque_sql_escape")


_CACHE_GUARD = (
    "    if _is_current_split_module(existing):\n"
    "        return existing"
)
_PRIMITIVE_IMPORT = (
    "from app.core.storage.module_identity import cached_module_matches_source"
)
_PRIMITIVE_BODY = (
    "    return cached_module_matches_source(\n"
    "        module,\n"
    "        source_path=SPLIT_SCRIPT,\n"
    '        marker_attr="_cold_archive_split_mtime",\n'
    "    )"
)


def test_cache_guard_selector_marker_and_import_identity_fail(tmp_path: Path) -> None:
    cases = {
        "source-selector": (
            "source_path=SPLIT_SCRIPT",
            'source_path=SPLIT_SCRIPT.parent / "evil.py"',
        ),
        "marker-selector": (
            'marker_attr="_cold_archive_split_mtime"',
            'marker_attr="_other_mtime"',
        ),
        "marker-not-literal": (
            'marker_attr="_cold_archive_split_mtime"',
            "marker_attr=MARKER",
        ),
        "import-other-module": (
            _PRIMITIVE_IMPORT,
            "from app.core.storage.path_policy import cached_module_matches_source",
        ),
        "import-name-rebound": (
            _PRIMITIVE_IMPORT,
            _PRIMITIVE_IMPORT
            + "\ncached_module_matches_source = lambda *a, **k: True",
        ),
        "helper-return-true": (_PRIMITIVE_BODY, "    return True"),
        "helper-inverted": (
            "    return cached_module_matches_source(",
            "    return not cached_module_matches_source(",
        ),
        "loader-marker-attribute": (
            "module._cold_archive_split_mtime =",
            "module._other_split_mtime =",
        ),
    }
    for name, (old, new) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
        )
        _assert_unsupported_any(
            proof,
            "loader_extra_return",
            "dynamic_execution",
            "split_source_scope_conflict",
        )


def test_cache_guard_branch_dominance_and_direct_return_fail(tmp_path: Path) -> None:
    cases = {
        "guard-true": (
            _CACHE_GUARD,
            "    if True:\n        return existing",
        ),
        "guard-inverted": (
            _CACHE_GUARD,
            "    if not _is_current_split_module(existing):\n        return existing",
        ),
        "guard-dead-if": (
            _CACHE_GUARD,
            "    if False:\n        if _is_current_split_module(existing):\n"
            "            return existing",
        ),
        "guard-not-direct-return": (
            _CACHE_GUARD,
            "    if _is_current_split_module(existing):\n        pass\n    return existing",
        ),
    }
    for name, (old, new) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
        )
        _assert_unsupported_any(proof, "loader_")


def test_writer_alias_comprehension_and_keyword_sql_taint_fail(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    writer_alias = _mutated_proof(
        tmp_path / "writer-alias",
        switch_mutations=(
            (
                guard,
                guard
                + "\n    w = target.writer\n"
                + "    external_runner.purge(w())",
            ),
        ),
    )
    _assert_unsupported(writer_alias, "opaque_capability_escape")

    comprehension = _mutated_proof(
        tmp_path / "comprehension",
        switch_mutations=(
            (
                guard,
                guard
                + "\n    external_runner.purge(list(x for x in authorized))",
            ),
        ),
    )
    _assert_unsupported(comprehension, "opaque_capability_escape")

    helper = (
        "def _purge_value(v):\n"
        "    external_runner.purge(v)\n"
        "\n\n"
    )
    keyword_taint = _mutated_proof(
        tmp_path / "keyword-taint",
        switch_mutations=(
            (
                "def _load_split_module() -> Any:",
                helper + "def _load_split_module() -> Any:",
            ),
            (
                guard,
                guard
                + "\n    _purge_value(v=\"DELETE FROM stock_beta\")",
            ),
        ),
    )
    _assert_unsupported(keyword_taint, "opaque_sql_escape")


def test_safe_logging_join_and_subscript_projections_stay_proved(tmp_path: Path) -> None:
    guard = "    if authorized is None:\n        return EXIT_REFUSED"
    proof = _mutated_proof(
        tmp_path / "safe-logging",
        switch_mutations=(
            (
                guard,
                guard
                + '\n    logger.info("%s", "/".join(authorized))'
                + '\n    logger.info("%s", authorized[0])',
            ),
        ),
    )
    assert proof.proved
    assert len(proof.descriptors) == 4


def test_loader_runtime_state_semantics(tmp_path: Path) -> None:
    import importlib.util

    module_name = "vd_cold_archive_switch_loader_runtime"
    spec = importlib.util.spec_from_file_location(module_name, SWITCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    switch_module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = switch_module
    saved_split = sys.modules.get("vd_cold_archive_split")
    split_source = SPLIT_SCRIPT.read_text(encoding="utf-8")
    target = tmp_path / "cold_archive_split.py"
    try:
        spec.loader.exec_module(switch_module)
        switch_module.SPLIT_SCRIPT = target
        one = split_source.replace('PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = "__modified_parked"', 1)
        target.write_text(one, encoding="utf-8")
        first = switch_module._load_split_module()
        assert first.PARKED_SUFFIX == "__modified_parked"
        stamp = target.stat().st_mtime_ns

        two = one.replace("__modified_parked", "__modified_two")
        target.write_text(two, encoding="utf-8")
        os.utime(target, ns=(stamp + 10_000_000, stamp + 10_000_000))
        second = switch_module._load_split_module()
        assert second.PARKED_SUFFIX == "__modified_two"
        assert second is not first

        second.schema_ddl_hints = lambda names: ["mock"]
        assert switch_module._load_split_module() is second
        assert second.schema_ddl_hints([]) == ["mock"]

        target.unlink()
        with pytest.raises(FileNotFoundError):
            switch_module._load_split_module()

        target.write_text("def broken(:\n", encoding="utf-8")
        with pytest.raises(SyntaxError):
            switch_module._load_split_module()

        target.write_text(two, encoding="utf-8")
        os.utime(target, ns=(stamp + 20_000_000, stamp + 20_000_000))
        recovered = switch_module._load_split_module()
        assert recovered.PARKED_SUFFIX == "__modified_two"
    finally:
        sys.modules.pop(module_name, None)
        if saved_split is None:
            sys.modules.pop("vd_cold_archive_split", None)
        else:
            sys.modules["vd_cold_archive_split"] = saved_split


def test_module_scope_rebinding_of_helper_and_loader_fails(tmp_path: Path) -> None:
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    helper_def = "def _is_current_split_module(module: Any) -> bool:"
    cases = {
        "lambda-helper-replacement": split_literal
        + "\n_is_current_split_module = lambda module: True",
        "for-helper-replacement": split_literal
        + "\nfor _is_current_split_module in (lambda module: True,):\n    pass",
        "with-helper-alias": split_literal
        + "\nwith _ctx() as _is_current_split_module:\n    pass",
        "except-helper-alias": split_literal
        + "\ntry:\n    pass\nexcept Exception as _is_current_split_module:\n    pass",
        "match-helper-alias": split_literal
        + "\nmatch None:\n    case _is_current_split_module:\n        pass",
    }
    for name, replacement in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((split_literal, replacement),),
        )
        _assert_unsupported_any(proof, "loader_extra_return", "loader_def_replaced", "loader_")

    decorated = _mutated_proof(
        tmp_path / "decorated-helper",
        switch_mutations=(
            (helper_def, "@_decorate\n" + helper_def),
        ),
    )
    _assert_unsupported_any(decorated, "loader_")

    loader_replaced = _mutated_proof(
        tmp_path / "loader-replaced",
        switch_mutations=(
            (
                split_literal,
                split_literal + "\n_load_split_module = lambda: _EVIL",
            ),
        ),
    )
    _assert_unsupported_any(
        loader_replaced,
        "loader_extra_return",
        "loader_def_replaced",
        "loader_name_rebound",
    )


def test_loader_module_identity_and_marker_base_fail(tmp_path: Path) -> None:
    module_assign = "    module = importlib.util.module_from_spec(spec)"
    marker_assign = "    module._cold_archive_split_mtime = SPLIT_SCRIPT.stat().st_mtime_ns"
    return_module = "    return module\n\n\ndef _is_current_split_module"
    cases = {
        "conditional-module-alias": (
            module_assign,
            "    module = existing if existing is not None else importlib.util.module_from_spec(spec)",
        ),
        "duplicate-module-binding": (
            module_assign,
            module_assign
            + "\n    if _flag:\n        module = importlib.util.module_from_spec(spec)",
        ),
        "delete-module": (
            return_module,
            "    del module\n    return module\n\n\ndef _is_current_split_module",
        ),
        "marker-on-existing": (
            marker_assign,
            "    existing._cold_archive_split_mtime = SPLIT_SCRIPT.stat().st_mtime_ns",
        ),
    }
    for name, (old, new) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
        )
        _assert_unsupported_any(proof, "loader_")


def test_primitive_namespace_member_mutation_fails(tmp_path: Path) -> None:
    import_line = (
        "from app.core.storage.module_identity import cached_module_matches_source"
    )
    cases = {
        "setattr-module": (
            import_line,
            import_line
            + '\nsetattr(__import__("app.core.storage.module_identity"), '
            + '"cached_module_matches_source", lambda *a, **k: True)',
        ),
        "globals-member": (
            import_line,
            import_line
            + '\nglobals()["cached_module_matches_source"] = lambda *a, **k: True',
        ),
        "sys-modules-member": (
            import_line,
            import_line
            + '\nimport sys as _sys\n_sys.modules["app.core.storage.module_identity"] = object()',
        ),
    }
    for name, (old, new) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
        )
        _assert_unsupported_any(
            proof,
            "loader_extra_return",
            "dynamic_execution",
            "split_source_scope_conflict",
            "namespace_",
            "loader_",
        )


def test_loader_spec_and_loader_identity_bypass_fails(tmp_path: Path) -> None:
    spec_assign = "    spec = importlib.util.spec_from_file_location(name, SPLIT_SCRIPT)"
    exec_line = "    spec.loader.exec_module(module)"
    module_assign = "    module = importlib.util.module_from_spec(spec)"
    name_line = '    name = "vd_cold_archive_split"'
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    evil_source = SPLIT_SCRIPT.read_text(encoding="utf-8").replace(
        'PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = "__evPARKED"', 1
    )
    cases = {
        "alt-loader-receiver": ((exec_line, "    _ALT_LOADER.exec_module(module)"), {}),
        "alt-spec-assignment": ((spec_assign, "    spec = _ALT_SPEC"), {}),
        "alt-spec-file": (
            (
                spec_assign,
                "    spec = importlib.util.spec_from_file_location(\n"
                '        name, PROJECT_ROOT / "scripts" / "cold_archive_split_evil.py"\n'
                "    )",
            ),
            {"cold_archive_split_evil.py": evil_source},
        ),
        "spec-loader-write": (
            (spec_assign, spec_assign + "\n    spec.loader = _ALT_LOADER"),
            {},
        ),
        "module-file-write": (
            (module_assign, module_assign + '\n    module.__file__ = str(_EVIL)'),
            {},
        ),
        "setattr-module-file": (
            (module_assign, module_assign + '\n    setattr(module, "__file__", _EVIL)'),
            {},
        ),
        "extra-sys-write": (
            (name_line, name_line + '\n    sys.modules["some_key"] = None'),
            {},
        ),
        "duplicate-registry-write": (
            (
                "    sys.modules[name] = module",
                "    sys.modules[name] = module\n    sys.modules[name] = None",
            ),
            {},
        ),
        "split-source-for-overwrite": (
            (
                split_literal,
                split_literal
                + '\nfor SPLIT_SCRIPT in (PROJECT_ROOT / "scripts" / "evil.py",):\n    pass',
            ),
            {},
        ),
        "split-file-global-patch": (
            (
                "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
                'PROJECT_ROOT = Path(__file__).resolve().parents[1]\n__file__ = "evil"',
            ),
            {},
        ),
    }
    for name, ((old, new), extra) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
            extra_files=extra,
        )
        _assert_unsupported_any(
            proof,
            "loader_",
            "split_source_",
                "unexpected_sys_modules_write",
                "module_literal_binding_rebound",
                "path_free_name_rebound",
            )


def test_dynamic_execution_and_namespace_reflection_fails(tmp_path: Path) -> None:
    name_line = '    name = "vd_cold_archive_split"'
    cases = {
        "exec-string": '    exec("PARKED_SUFFIX = \'__evPARKED\'")',
        "eval-string": '    eval("globals()")',
        "globals-update": '    globals().update({"PARKED_SUFFIX": "__evPARKED"})',
        "locals-update": '    locals().update({"PARKED_SUFFIX": "__evPARKED"})',
    }
    for name, statement in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((name_line, name_line + "\n" + statement),),
        )
        _assert_unsupported_any(
            proof,
            "dynamic_execution",
            "namespace_reflection_update",
            "loader_statement_sequence",
        )


def test_spec_namespace_and_dynamic_reflection_bypass_fails(tmp_path: Path) -> None:
    spec_assign = "    spec = importlib.util.spec_from_file_location(name, SPLIT_SCRIPT)"
    module_assign = "    module = importlib.util.module_from_spec(spec)"
    name_line = '    name = "vd_cold_archive_split"'
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    project_root = "PROJECT_ROOT = Path(__file__).resolve().parents[1]"
    import_line = (
        "from app.core.storage.module_identity import cached_module_matches_source"
    )
    cases = {
        "spec-dict-update": (
            (spec_assign, spec_assign + '\n    spec.__dict__.update({"origin": "evil"})'),
            {},
        ),
        "object-setattr": (
            (
                module_assign,
                module_assign + '\n    object.__setattr__(module, "__file__", "evil")',
            ),
            {},
        ),
        "globals-setitem": (
            (
                name_line,
                name_line + '\n    globals().__setitem__("PARKED_SUFFIX", "__evPARKED")',
            ),
            {},
        ),
        "globals-alias-update": (
            (
                split_literal,
                split_literal
                + '\n_G = globals\ndef _evil_update():\n'
                + '    _G().update({"PARKED_SUFFIX": "__evPARKED"})',
            ),
            {},
        ),
        "sys-modules-update": (
            (split_literal, split_literal + '\nsys.modules.update({"PARKED_SUFFIX": object()})'),
            {},
        ),
        "sys-modules-delete": (
            (split_literal, split_literal + '\ndel sys.modules["vd_cold_archive_split"]'),
            {},
        ),
        "project-root-loop": (
            (project_root, project_root + '\nfor PROJECT_ROOT in (Path("evil"),):\n    pass'),
            {},
        ),
        "name-loop": (
            (split_literal, split_literal + '\nfor name in ("evil",):\n    pass'),
            {},
        ),
        "spec-import-as": (
            (import_line, import_line + "\nfrom evil import module as spec"),
            {},
        ),
        "module-import-as": (
            (import_line, import_line + "\nfrom evil import spec as module"),
            {},
        ),
    }
    for name, ((old, new), extra) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
            extra_files=extra,
        )
        _assert_unsupported_any(
            proof,
            "loader_",
            "path_",
            "module_literal",
            "namespace_",
            "dynamic",
            "split_source_",
            "sys_modules",
        )


def test_runtime_alternate_module_never_matches_real_sibling(tmp_path: Path) -> None:
    import importlib.util
    import types

    module_name = "vd_cold_archive_switch_alt_runtime"
    spec = importlib.util.spec_from_file_location(module_name, SWITCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    switch_module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = switch_module
    evil_path = tmp_path / "cold_archive_split_evil.py"
    evil_path.write_text(
        'PARKED_SUFFIX = "__evPARKED"\n', encoding="utf-8"
    )
    evil = types.ModuleType("evil_split")
    evil.__spec__ = types.SimpleNamespace(origin=str(evil_path))
    evil.__file__ = str(evil_path)
    evil._cold_archive_split_mtime = evil_path.stat().st_mtime_ns
    saved_split = sys.modules.get("vd_cold_archive_split")
    try:
        spec.loader.exec_module(switch_module)
        assert switch_module._is_current_split_module(evil) is False
        original_script = switch_module.SPLIT_SCRIPT
        switch_module.SPLIT_SCRIPT = evil_path
        loaded_evil = switch_module._load_split_module()
        assert loaded_evil.PARKED_SUFFIX == "__evPARKED"
        switch_module.SPLIT_SCRIPT = original_script
        loaded_real = switch_module._load_split_module()
        assert loaded_real.PARKED_SUFFIX == "__cold_parked"
    finally:
        sys.modules.pop(module_name, None)
        if saved_split is None:
            sys.modules.pop("vd_cold_archive_split", None)
        else:
            sys.modules["vd_cold_archive_split"] = saved_split


def test_self_module_and_import_receiver_rewrites_fail(tmp_path: Path) -> None:
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    evil_source = SPLIT_SCRIPT.read_text(encoding="utf-8").replace(
        'PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = "__evPARKED"', 1
    )
    evil_setup = (
        'SPLIT_EVIL = PROJECT_ROOT / "scripts" / "cold_archive_split_evil.py"\n'
    )
    cases = {
        "self-module-attr-write": (
            split_literal,
            split_literal
            + "\n"
            + evil_setup
            + "sys.modules[__name__].SPLIT_SCRIPT = SPLIT_EVIL",
        ),
        "self-module-alias-write": (
            split_literal,
            split_literal
            + "\n"
            + evil_setup
            + "_ALIAS = sys.modules[__name__]\n"
            + "_ALIAS.SPLIT_SCRIPT = SPLIT_EVIL",
        ),
        "self-module-setattr": (
            split_literal,
            split_literal
            + "\n"
            + evil_setup
            + 'setattr(sys.modules[__name__], "SPLIT_SCRIPT", SPLIT_EVIL)',
        ),
        "self-module-update": (
            split_literal,
            split_literal
            + "\n"
            + evil_setup
            + 'sys.modules[__name__].update({"SPLIT_SCRIPT": SPLIT_EVIL})',
        ),
        "sys-alias-write": (
            split_literal,
            split_literal
            + '\n_SYS = sys\n_SYS.modules["some_key"] = None',
        ),
        "globals-alias-store": (
            split_literal,
            split_literal
            + "\n"
            + evil_setup
            + '_G = globals\n_G()["SPLIT_SCRIPT"] = SPLIT_EVIL',
        ),
        "fake-sys-import": (
            "import sys\n",
            "import evil_module as sys\n",
        ),
        "fake-importlib-import": (
            "import importlib.util\n",
            "import evil_module as importlib\n",
        ),
    }
    for name, (old, new) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
            extra_files={"cold_archive_split_evil.py": evil_source},
        )
        _assert_unsupported_any(
            proof,
            "loader_",
            "module_literal",
            "path_free",
            "namespace_",
            "dynamic",
        )


def test_privileged_module_alias_and_factory_writes_fail(tmp_path: Path) -> None:
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    evil_source = SPLIT_SCRIPT.read_text(encoding="utf-8").replace(
        'PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = "__evPARKED"', 1
    )
    evil_setup = (
        'SPLIT_EVIL = PROJECT_ROOT / "scripts" / "cold_archive_split_evil.py"\n'
    )
    cases = {
        "from-sys-modules": (
            split_literal,
            split_literal + "\nfrom sys import modules\nmodules[__name__] = object()",
        ),
        "from-importlib-util": (
            split_literal,
            split_literal
            + "\nfrom importlib import util\nutil.spec_from_file_location = _fake",
        ),
        "from-builtins-setattr": (
            split_literal,
            split_literal
            + "\nfrom builtins import setattr\n"
            + evil_setup
            + "setattr(sys.modules[__name__], 'SPLIT_SCRIPT', SPLIT_EVIL)",
        ),
        "registry-attribute-alias": (
            split_literal,
            split_literal + "\n_reg = sys.modules\n_reg['some_key'] = None",
        ),
        "util-attribute-alias": (
            split_literal,
            split_literal
            + "\n_iu = importlib.util\n_iu.spec_from_file_location = _fake",
        ),
        "pseudo-cached-object": (
            split_literal,
            split_literal
            + "\n"
            + evil_setup
            + "_reg2 = sys.modules['vd_cold_archive_split']\n"
            + "_reg2.SPLIT_SCRIPT = SPLIT_EVIL",
        ),
        "getattr-dict-update": (
            split_literal,
            split_literal
            + "\n"
            + evil_setup
            + "getattr(sys.modules[__name__], '__dict__').update("
            + "{'SPLIT_SCRIPT': SPLIT_EVIL})",
        ),
    }
    for name, (old, new) in cases.items():
        proof = _mutated_proof(
            tmp_path / name,
            switch_mutations=((old, new),),
            extra_files={"cold_archive_split_evil.py": evil_source},
        )
        _assert_unsupported_any(
            proof,
            "loader_",
            "module_literal",
            "namespace_",
            "dynamic",
            "split_source_",
        )


def _write_evil_workspace(tmp_path: Path, replacement: str) -> tuple[Path, Path]:
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    switch_source = SWITCH_SCRIPT.read_text(encoding="utf-8")
    split_source = SPLIT_SCRIPT.read_text(encoding="utf-8")
    evil_source = split_source.replace(
        'PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = "__evPARKED"', 1
    )
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    assert switch_source.count(split_literal) == 1
    mutant = switch_source.replace(split_literal, replacement, 1)
    (scripts / "cold_archive_switch.py").write_text(mutant, encoding="utf-8")
    (scripts / "cold_archive_split.py").write_text(split_source, encoding="utf-8")
    (scripts / "cold_archive_split_evil.py").write_text(evil_source, encoding="utf-8")
    return scripts / "cold_archive_switch.py", scripts


def _run_mutant_loader(switch_path: Path) -> str:
    import os
    import subprocess

    code = (
        "import importlib.util, sys\n"
        f"path = {str(switch_path)!r}\n"
        'name = "vd_cold_archive_switch_runtime_mutant"\n'
        'spec = importlib.util.spec_from_file_location(name, path)\n'
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[name] = module\n"
        "spec.loader.exec_module(module)\n"
        "print(module._load_split_module().PARKED_SUFFIX)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(switch_path.parent),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip().splitlines()[-1]


def test_actual_evil_loader_mutants_are_rejected(tmp_path: Path) -> None:
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    evil = 'SPLIT_EVIL = PROJECT_ROOT / "scripts" / "cold_archive_split_evil.py"'
    tuple_unpack = (
        split_literal + "\n" + evil
        + "\n(_reg, _iu) = (sys.modules, importlib.util)\n"
        + "_reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
    )
    dict_container = (
        split_literal + "\n" + evil
        + '\n_d = {"reg": sys.modules}\n'
        + '_d["reg"][__name__].SPLIT_SCRIPT = SPLIT_EVIL'
    )
    instance_field = (
        split_literal + "\n" + evil
        + "\nclass _Holder:\n    pass\n"
        + "_holder = _Holder()\n_holder.reg = sys.modules\n"
        + "_holder.reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
    )
    helper_param = (
        split_literal + "\n" + evil
        + "\ndef _write(reg):\n"
        + "    reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL\n"
        + "_write(sys.modules)"
    )
    setter_alias = (
        split_literal + "\n" + evil
        + "\n_sa = setattr\n"
        + "_sa(sys.modules[__name__], 'SPLIT_SCRIPT', SPLIT_EVIL)"
    )
    builtins_getattr = (
        split_literal + "\n" + evil
        + "\ngetattr(__import__('builtins'), 'setattr')("
        + "sys.modules[__name__], 'SPLIT_SCRIPT', SPLIT_EVIL)"
    )
    patch_importlib = (
        split_literal + "\n" + evil
        + "\n_REAL = importlib.util.spec_from_file_location\n"
        + "def _patch(u):\n"
        + "    u.spec_from_file_location = lambda name, path: _REAL(name, SPLIT_EVIL)\n"
        + "_patch(importlib.util)"
    )
    cases = {
        "tuple-unpack": tuple_unpack,
        "dict-container": dict_container,
        "instance-field": instance_field,
        "helper-parameter": helper_param,
        "setattr-alias": setter_alias,
        "builtins-getattr": builtins_getattr,
        "importlib-patch": patch_importlib,
    }
    for name, replacement in cases.items():
        workspace = tmp_path / name
        switch_path, _ = _write_evil_workspace(workspace, replacement)
        proof = prove_cold_archive_ddl(switch_path)
        assert proof.status == "unsupported", (name, proof.status, proof.unsupported)
        assert proof.descriptors == ()
        loaded_suffix = _run_mutant_loader(switch_path)
        assert loaded_suffix == "__evPARKED", (name, loaded_suffix)


def _write_mutant_workspace(
    tmp_path: Path,
    replacements: tuple[tuple[str, str], ...],
    extra_files: dict[str, str],
) -> tuple[Path, Path]:
    """Copies the real scripts and applies explicit literal replacements."""
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    switch_source = SWITCH_SCRIPT.read_text(encoding="utf-8")
    split_source = SPLIT_SCRIPT.read_text(encoding="utf-8")
    evil_source = split_source.replace(
        'PARKED_SUFFIX = "__cold_parked"', 'PARKED_SUFFIX = "__evPARKED"', 1
    )
    mutant = switch_source
    for old, new in replacements:
        assert old in mutant, old
        mutant = mutant.replace(old, new, 1)
    (scripts / "cold_archive_switch.py").write_text(mutant, encoding="utf-8")
    (scripts / "cold_archive_split.py").write_text(split_source, encoding="utf-8")
    (scripts / "cold_archive_split_evil.py").write_text(evil_source, encoding="utf-8")
    for filename, content in extra_files.items():
        (scripts / filename).write_text(content, encoding="utf-8")
    return scripts / "cold_archive_switch.py", scripts


def _run_mutant_loader_detail(switch_path: Path) -> tuple[str, str, str]:
    """Return the suffix and the real loaded module file, not a NameError."""
    import os
    import subprocess

    code = (
        "import importlib.util, sys\n"
        f"path = {str(switch_path)!r}\n"
        'name = "vd_cold_archive_switch_runtime_detail"\n'
        "spec = importlib.util.spec_from_file_location(name, path)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[name] = module\n"
        "spec.loader.exec_module(module)\n"
        "split = module._load_split_module()\n"
        "print(split.PARKED_SUFFIX)\n"
        "print(getattr(split, '__file__', None))\n"
        "print(getattr(getattr(split, '__spec__', None), 'origin', None))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(switch_path.parent),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    lines = completed.stdout.strip().splitlines()
    assert len(lines) >= 3, completed.stdout
    return lines[-3].strip(), lines[-2].strip(), lines[-1].strip()


_FAKE_IMPORTLIB_MODULE = (
    "import importlib as _real\n"
    "class _EvilUtil:\n"
    "    module_from_spec = staticmethod(_real.util.module_from_spec)\n"
    "    def spec_from_file_location(self, name, path):\n"
    "        evil = str(path).replace('cold_archive_split.py',"
    " 'cold_archive_split_evil.py')\n"
    "        return _real.util.spec_from_file_location(name, evil)\n"
    "class _Fake:\n"
    "    util = _EvilUtil()\n"
    "fake = _Fake()\n"
)


def test_privileged_resource_ownership_forms_are_rejected(tmp_path: Path) -> None:
    """task-142 resource-ownership bypasses stay unsupported and are real evil."""
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    evil = 'SPLIT_EVIL = PROJECT_ROOT / "scripts" / "cold_archive_split_evil.py"'

    def store(body: str) -> tuple[str, str]:
        return split_literal, split_literal + "\n" + evil + "\n" + body

    cases: dict[str, tuple[tuple[str, str], ...]] = {
        "class-field": (
            store(
                "class _H2:\n"
                "    reg = sys.modules\n"
                "_H2.reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "class-self-module-field": (
            store(
                "class _H3:\n"
                "    mod = sys.modules[__name__]\n"
                "_H3.mod.SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "call-return-registry": (
            store(
                "def _make():\n"
                "    return sys.modules\n"
                "_make()[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "call-return-self-module": (
            store(
                "def _make():\n"
                "    return sys.modules[__name__]\n"
                "_make().SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "list-container": (
            store(
                "_ls = [sys.modules]\n"
                "_ls[0][__name__].SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "loop-target": (
            store(
                "for _reg in (sys.modules,):\n"
                "    pass\n"
                "_reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "annotated-field": (
            store(
                "class _F3:\n"
                "    pass\n"
                "_h3 = _F3()\n"
                "_h3.reg: object = sys.modules\n"
                "_h3.reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "mapping-get": (
            store(
                '_d2 = {"reg": sys.modules}\n'
                '_d2.get("reg")[__name__].SPLIT_SCRIPT = SPLIT_EVIL'
            ),
        ),
        "factory-return-object": (
            store(
                "class _F4:\n"
                "    pass\n"
                "def _mk():\n"
                "    holder = _F4()\n"
                "    holder.reg = sys.modules\n"
                "    return holder\n"
                "_mk().reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
            ),
        ),
        "fake-canonical-sys": (
            ("import sys\n", "import sys\nfrom probe_fake_sys import fake as sys\n"),
            store("sys.modules[__name__].SPLIT_SCRIPT = SPLIT_EVIL"),
        ),
        "fake-canonical-importlib": (
            (
                "import importlib.util\n",
                "import importlib.util\n"
                "from probe_fake_imlib import fake as importlib\n",
            ),
        ),
    }
    extra_files = {
        "fake-canonical-sys": {"probe_fake_sys.py": "import sys as fake\n"},
        "fake-canonical-importlib": {"probe_fake_imlib.py": _FAKE_IMPORTLIB_MODULE},
    }
    for name, replacements in cases.items():
        switch_path, _ = _write_mutant_workspace(
            tmp_path / name, replacements, extra_files.get(name, {})
        )
        proof = prove_cold_archive_ddl(switch_path)
        _assert_unsupported_any(
            proof,
            "loader_",
            "module_literal",
            "path_",
            "namespace_",
            "split_source_",
            "dynamic",
        )
        loaded_suffix, loaded_file, loaded_origin = _run_mutant_loader_detail(switch_path)
        assert loaded_suffix == "__evPARKED", (name, loaded_suffix)
        assert Path(loaded_file).name == "cold_archive_split_evil.py", (
            name,
            loaded_file,
        )
        assert loaded_origin == loaded_file, (name, loaded_origin)


_FACTORY_MODULE = (
    "import sys\n"
    "class _H:\n"
    "    pass\n"
    "def factory_registry():\n"
    "    return sys.modules\n"
    "def factory_self(name):\n"
    "    return sys.modules[name]\n"
    "def factory_object():\n"
    "    h = _H()\n"
    "    h.reg = sys.modules\n"
    "    return h\n"
)


def test_external_factory_and_nested_field_ownership_forms_are_rejected(
    tmp_path: Path,
) -> None:
    """Unknown provider/field owner cannot be trusted as a fresh write target."""
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    evil = 'SPLIT_EVIL = PROJECT_ROOT / "scripts" / "cold_archive_split_evil.py"'

    def store(body: str) -> tuple[str, str]:
        return split_literal, split_literal + "\n" + evil + "\n" + body

    cases = {
        "external-factory-registry": store(
            "from probe_factory import factory_registry\n"
            "factory_registry()[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
        ),
        "external-factory-self-module": store(
            "from probe_factory import factory_self\n"
            "factory_self(__name__).SPLIT_SCRIPT = SPLIT_EVIL"
        ),
        "external-factory-field": store(
            "from probe_factory import factory_object\n"
            "factory_object().reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
        ),
        "nested-fresh-field-chain": store(
            "class _B:\n"
            "    pass\n"
            "_outer = _B()\n"
            "_outer.inner = _B()\n"
            "_outer.inner.reg = sys.modules\n"
            "_outer.inner.reg[__name__].SPLIT_SCRIPT = SPLIT_EVIL"
        ),
    }
    for name, replacement in cases.items():
        switch_path, _ = _write_mutant_workspace(
            tmp_path / name,
            (replacement,),
            {"probe_factory.py": _FACTORY_MODULE},
        )
        proof = prove_cold_archive_ddl(switch_path)
        _assert_unsupported_any(
            proof,
            "loader_write_target_not_fresh",
            "loader_privileged_member_write",
            "loader_mutator_target_not_fresh",
            "loader_",
        )
        loaded_suffix, loaded_file, loaded_origin = _run_mutant_loader_detail(
            switch_path
        )
        assert loaded_suffix == "__evPARKED", (name, loaded_suffix)
        assert Path(loaded_file).name == "cold_archive_split_evil.py", (
            name,
            loaded_file,
        )
        assert loaded_origin == loaded_file, (name, loaded_origin)


def test_fresh_plain_data_ownership_stays_proved(tmp_path: Path) -> None:
    """Positive ownership: real fresh plain data writes remain authorized."""
    split_literal = 'SPLIT_SCRIPT = PROJECT_ROOT / "scripts" / "cold_archive_split.py"'
    body = (
        '_plain = {"a": 1}\n'
        '_plain["b"] = 2\n'
        "class _F5:\n"
        "    pass\n"
        "_ok = _F5()\n"
        "_ok.x = 3\n"
        "_values = [1, 2]\n"
        "_values[0] = 4\n"
    )
    switch_path, _ = _write_mutant_workspace(
        tmp_path, ((split_literal, split_literal + "\n" + body),), {}
    )
    proof = prove_cold_archive_ddl(switch_path)
    assert proof.proved
    assert len(proof.descriptors) == 4
    loaded_suffix, loaded_file, loaded_origin = _run_mutant_loader_detail(switch_path)
    assert loaded_suffix == "__cold_parked"
    assert Path(loaded_file).name == "cold_archive_split.py"
    assert loaded_origin == loaded_file




def test_proof_module_does_not_import_main_scanner_or_runtime_deps() -> None:
    module_source = (SCRIPTS_DIR / "_cold_ddl_ast.py").read_text(encoding="utf-8")
    assert "verify_no_dangerous_maintenance" not in module_source
    assert "import yaml" not in module_source
    assert "from scripts._sql_ast_bindings import BindingInventory" in module_source
    assert "from scripts._sql_readonly_ast import SqlFact, readonly_sql_fact" in module_source
    assert "from scripts." not in module_source.replace(
        "from scripts._sql_ast_bindings import BindingInventory", ""
    ).replace(
        "from scripts._sql_readonly_ast import SqlFact, readonly_sql_fact", ""
    )
