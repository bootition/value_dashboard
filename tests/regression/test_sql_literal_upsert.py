"""Bounded literal/upsert SQL proofs for the maintenance scanner audit.

W8: scripts/_sql_literal_ast.py was landed before this test imported it;
this module only consumes the pure-AST helpers and never opens the formal
database, runs maintenance, or touches the production scanner.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts._sql_literal_ast import (
    InsertTarget,
    LiteralText,
    ProvenSql,
    StockCodeInListProof,
    SymbolicBoolean,
    UnknownArgument,
    Unsupported,
    evaluate_call_site_sql,
    evaluate_literal_sql,
    parse_insert_target,
    prove_stock_code_in_list,
)

SCRIPTS = Path(__file__).parents[2] / "scripts"
FETCH = "fetch_balance_sheet_subjects.py"
REPAIR = "repair_insurance_contract_liability.py"
HISTORY = "repair_insurance_contract_liabilities_history.py"

INSERT_HEAD = (
    "INSERT INTO balance_sheet ("
    "stock_code, report_date, fixed_assets_gross, accumulated_depreciation, "
    "other_current_assets, receivables_financing, long_term_payables, "
    "investment_property, development_expenditure)"
)
CONFLICT_HEAD = "ON CONFLICT (stock_code, report_date) DO UPDATE SET"


def _tree(filename: str) -> ast.Module:
    return ast.parse(
        (SCRIPTS / filename).read_text(encoding="utf-8"), filename=filename
    )


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def _calls_to(tree: ast.Module, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    ]


def _owner_of(tree: ast.Module, call: ast.Call) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and any(
            child is call for child in ast.walk(node)
        ):
            return node
    raise AssertionError("call has no enclosing function")


def _build_write_sql_result() -> ProvenSql:
    result = evaluate_literal_sql(
        _tree(FETCH),
        "build_write_sql",
        {"only_missing": SymbolicBoolean("fetch.write_batch.only_missing")},
    )
    assert isinstance(result, ProvenSql), result
    return result


# ---------------------------------------------------------------------------
# 1. Real fetch builder: complete outcome set and genuine INSERT target.
# ---------------------------------------------------------------------------


def test_real_balance_sheet_builder_keeps_every_boolean_outcome() -> None:
    result = _build_write_sql_result()
    assert len(result.candidates) == 2
    assert result.conditions == ("boolean:fetch.write_batch.only_missing",)
    for sql in result.candidates:
        assert sql.splitlines()[0] == INSERT_HEAD
        assert CONFLICT_HEAD in sql
        assert sql.count("COALESCE(") == 7
        assert "DO NOTHING" not in sql
    new_wins = [
        sql
        for sql in result.candidates
        if "COALESCE(balance_sheet.fixed_assets_gross, excluded.fixed_assets_gross)"
        in sql
    ]
    missing_wins = [
        sql
        for sql in result.candidates
        if "COALESCE(excluded.fixed_assets_gross, balance_sheet.fixed_assets_gross)"
        in sql
    ]
    assert len(new_wins) == len(missing_wins) == 1
    assert new_wins[0].count("COALESCE(balance_sheet.") == 7
    assert missing_wins[0].count("COALESCE(excluded.") == 7
    prefixes = {sql.split(CONFLICT_HEAD)[0] for sql in result.candidates}
    assert len(prefixes) == 1
    assert "_bs_subjects s" in prefixes.pop()
    assert "JOIN balance_sheet b" in result.candidates[0]


def test_real_builder_without_argument_binding_is_unsupported() -> None:
    result = evaluate_literal_sql(_tree(FETCH), "build_write_sql")
    assert isinstance(result, Unsupported), result
    assert "unbound" in result.reason


def test_real_insert_target_is_balance_sheet_never_the_do_update_set() -> None:
    result = _build_write_sql_result()
    for sql in result.candidates:
        target = parse_insert_target(sql)
        assert isinstance(target, InsertTarget), target
        assert target.table == "balance_sheet"
        assert target.schema is None
        assert target.conflict_action == "do_update"


def test_real_call_site_binds_the_owner_parameter() -> None:
    tree = _tree(FETCH)
    call = next(call for call in _calls_to(tree, "build_write_sql"))
    owner = _owner_of(tree, call)
    assert owner.name == "write_batch"
    result = evaluate_call_site_sql(
        tree,
        call,
        owner,
        {"only_missing": SymbolicBoolean("fetch.write_batch.only_missing")},
    )
    assert isinstance(result, ProvenSql), result
    assert len(result.candidates) == 2
    unknown = evaluate_call_site_sql(
        tree,
        call,
        owner,
        {"only_missing": UnknownArgument("fetch.write_batch.only_missing")},
    )
    assert isinstance(unknown, ProvenSql), unknown
    assert unknown.conditions == ("unknown:fetch.write_batch.only_missing",)
    wrong_owner = evaluate_call_site_sql(
        tree,
        call,
        _function(tree, "db_fingerprint"),
        {"only_missing": SymbolicBoolean("x")},
    )
    assert isinstance(wrong_owner, Unsupported)
    assert "not inside" in wrong_owner.reason
    foreign_binding = evaluate_call_site_sql(
        tree,
        call,
        owner,
        {"codes": LiteralText("x")},
    )
    assert isinstance(foreign_binding, Unsupported)
    assert "non-owner" in foreign_binding.reason


# ---------------------------------------------------------------------------
# 2. INSERT target parsing robustness.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "table", "conflict"),
    [
        ("INSERT INTO balance_sheet (a) VALUES (1)", "balance_sheet", None),
        (
            'insert into "balance_sheet" (a) values (1) '
            "on conflict (a) do nothing",
            "balance_sheet",
            "do_nothing",
        ),
        (
            "INSERT /* note */ INTO main.balance_sheet (a) SELECT 1;",
            "balance_sheet",
            None,
        ),
        (
            "INSERT INTO balance_sheet (a) VALUES "
            "('x; DROP TABLE evil; INSERT INTO evil') "
            "ON CONFLICT (a) DO UPDATE SET evil_table.a = excluded.a",
            "balance_sheet",
            "do_update",
        ),
        (
            "INSERT INTO balance_sheet (a) VALUES (1) "
            "ON CONFLICT (a) DO UPDATE SET a = excluded.a "
            "WHERE balance_sheet.a IS NULL RETURNING a",
            "balance_sheet",
            "do_update",
        ),
        (
            "-- INSERT INTO evil\nINSERT INTO balance_sheet (a) VALUES (1)",
            "balance_sheet",
            None,
        ),
    ],
)
def test_parse_insert_target_returns_the_insert_table(
    sql: str, table: str, conflict: str | None,
) -> None:
    target = parse_insert_target(sql)
    assert isinstance(target, InsertTarget), target
    assert target.table == table
    assert target.conflict_action == conflict


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE balance_sheet SET a = 1",
        "SELECT 'INSERT INTO balance_sheet'",
        "/* INSERT INTO balance_sheet */ DELETE FROM balance_sheet",
        "INSERT INTO scratch.balance_sheet (a) VALUES (1)",
        "INSERT INTO model.main.balance_sheet (a) VALUES (1)",
        "INSERT INTO balance_sheet (a) VALUES (1); DELETE FROM balance_sheet",
        "INSERT INTO balance_sheet (a) VALUES (1) ON CONFLICT (a) DO GARBAGE",
        "INSERT INTO balance_sheet (a) VALUES (1) ON CONFLICT (a) DO UPDATE",
        "INSERT INTO (a) VALUES (1)",
        "INSERT INTO balance_sheet (a) USING source_table",
        "INSERT OR GARBAGE INTO balance_sheet (a) VALUES (1)",
        "INSERT INTO balance_sheet",
        "INSERT INTO balance_sheet (a VALUES (1)",
        "INSERT INTO balance_sheet (a) VALUES (1) "
        "ON CONFLICT DO UPDATE SET a = 1 ON CONFLICT DO NOTHING",
    ],
)
def test_parse_insert_target_refuses_unknown_or_multi_statement_sql(sql: str) -> None:
    target = parse_insert_target(sql)
    assert isinstance(target, Unsupported), target
    assert target.reason


# ---------------------------------------------------------------------------
# 3. Stock-code IN suffix proof.
# ---------------------------------------------------------------------------


def test_real_repair_in_suffix_is_proven_from_the_validator_body() -> None:
    proof = prove_stock_code_in_list(_tree(REPAIR), "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert proof.function == "build_update_sql"
    assert proof.validator == "normalize_codes"
    assert proof.parameter == "codes"
    assert proof.column == "b.stock_code"
    assert proof.separator == ", "
    assert proof.element_template == "'{code}'"
    assert proof.narrowing == "and_suffix"
    assert proof.base_constant == "UPDATE_REPAIR_SQL"
    assert proof.clause_template.endswith("AND b.stock_code IN ({in_list})")
    evidence = " ".join(proof.evidence)
    assert "code.isdigit()" in evidence
    assert "len(code) != 6" in evidence
    assert "zfill(6)" in evidence


@pytest.mark.parametrize("name", ["scope_predicate", "update_sql", "count_sql"])
def test_real_history_variable_in_fragments_stay_unsupported(name: str) -> None:
    proof = prove_stock_code_in_list(_tree(HISTORY), name)
    assert isinstance(proof, Unsupported), proof
    assert proof.reason


def test_real_history_owner_call_site_does_not_guess_caller_values() -> None:
    tree = _tree(HISTORY)
    call = next(call for call in _calls_to(tree, "update_sql"))
    owner = _owner_of(tree, call)
    result = evaluate_call_site_sql(
        tree, call, owner, {"codes": UnknownArgument("cli.codes")}
    )
    assert isinstance(result, Unsupported), result


def _guard_variant(test_source: str) -> ast.Module:
    tree = _tree(REPAIR)
    validator = _function(tree, "normalize_codes")
    loop = next(node for node in validator.body if isinstance(node, ast.For))
    loop.body[1].test = ast.parse(test_source, mode="eval").body
    return tree


@pytest.mark.parametrize(
    "guard",
    [
        "len(code) != 6",
        "not code.isdigit() and len(code) != 6",
        "not (code.isdigit() or len(code) != 6)",
        "not code.isdigit() or len(code) < 6",
    ],
)
def test_lax_validator_guards_are_never_proven(guard: str) -> None:
    proof = prove_stock_code_in_list(_guard_variant(guard), "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def test_skipping_instead_of_raising_is_never_proven() -> None:
    tree = _tree(REPAIR)
    validator = _function(tree, "normalize_codes")
    loop = next(node for node in validator.body if isinstance(node, ast.For))
    loop.body[1].body = [ast.Continue()]
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def test_validator_name_alone_does_not_relax_the_proof() -> None:
    tree = _tree(REPAIR)
    validator = _function(tree, "normalize_codes")
    replacement = ast.parse(
        "def normalize_codes(codes):\n    return sorted(codes)\n"
    ).body[0]
    assert isinstance(replacement, ast.FunctionDef)
    validator.body = replacement.body
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "normalization loop" in proof.reason


# ---------------------------------------------------------------------------
# 4. Bounded combinations, no coercion, owner ownership.
# ---------------------------------------------------------------------------


def _budget_module(conditions: str) -> ast.Module:
    variables = list(conditions)
    expressions = [
        f'("{variable.upper()}" if {variable} else "{variable}")'
        for variable in variables
    ]
    body = " + ".join(expressions)
    return ast.parse(
        f"def build_sql({', '.join(variables)}):\n    return {body}\n"
    )


def test_over_budget_expansion_refuses_instead_of_truncating() -> None:
    tree = _budget_module("abcdefg")
    bindings = {name: SymbolicBoolean(f"budget.{name}") for name in "abcdefg"}
    result = evaluate_literal_sql(tree, "build_sql", bindings)
    assert isinstance(result, Unsupported), result
    assert "combination budget" in result.reason


def test_exactly_budget_sized_expansion_is_complete() -> None:
    tree = _budget_module("abcdef")
    bindings = {name: SymbolicBoolean(f"budget.{name}") for name in "abcdef"}
    result = evaluate_literal_sql(tree, "build_sql", bindings)
    assert isinstance(result, ProvenSql), result
    assert len(result.candidates) == 64
    assert len(set(result.candidates)) == 64


_COERCION_SOURCES = (
    "def build_sql(n):\n    return f\"UPDATE balance_sheet SET x = {int(n)}\"\n",
    "def build_sql(n):\n    return f\"UPDATE balance_sheet SET x = {n}\"\n",
    "def build_sql(n):\n    sql = \"UPDATE balance_sheet SET x = 1\"\n"
    "    sql = sql + n\n    return sql\n",
)


@pytest.mark.parametrize("source", _COERCION_SOURCES)
def test_unknown_argument_is_never_coerced_or_materialized(source: str) -> None:
    result = evaluate_literal_sql(
        ast.parse(source), "build_sql", {"n": UnknownArgument("cli.n")}
    )
    assert isinstance(result, Unsupported), result
    assert result.reason


OWNER_MODULE = (
    "def _sql_for(code):\n"
    "    return f\"UPDATE balance_sheet SET note = '{code}' WHERE 1 = 1\"\n"
    "\n"
    "def caller(code):\n"
    "    return _sql_for(code)\n"
    "\n"
    "def unrelated():\n"
    "    code = \"601318\"\n"
    "    return _sql_for(code)\n"
    "\n"
    "def rebinding(code):\n"
    "    code = \"201318\"\n"
    "    return _sql_for(code)\n"
)


def test_owner_call_site_uses_owner_bindings_only() -> None:
    tree = ast.parse(OWNER_MODULE)
    caller = _function(tree, "caller")
    call = next(call for call in _calls_to(tree, "_sql_for"))
    result = evaluate_call_site_sql(
        tree, call, caller, {"code": LiteralText("601318")}
    )
    assert isinstance(result, ProvenSql), result
    assert "601318" in result.candidates[0]
    unknown = evaluate_call_site_sql(
        tree, call, caller, {"code": UnknownArgument("cli.code")}
    )
    assert isinstance(unknown, Unsupported), unknown


def test_rebound_owner_local_and_rebound_callee_parameter_are_refused() -> None:
    tree = ast.parse(OWNER_MODULE)
    related = _function(tree, "unrelated")
    related_call = next(
        call
        for call in _calls_to(tree, "_sql_for")
        if _owner_of(tree, call) is related
    )
    result = evaluate_call_site_sql(tree, related_call, related)
    assert isinstance(result, Unsupported), result
    assert "rebound" in result.reason
    rebound_callee = ast.parse(
        "def build_sql(code):\n"
        "    code = \"601318\"\n"
        "    return f\"UPDATE balance_sheet SET note = {code}\"\n"
    )
    rebound_result = evaluate_literal_sql(
        rebound_callee, "build_sql", {"code": LiteralText("201318")}
    )
    assert isinstance(rebound_result, Unsupported), rebound_result


def test_helper_does_not_import_the_scanner_or_execute_code() -> None:
    source = (SCRIPTS / "_sql_literal_ast.py").read_text(encoding="utf-8")
    assert "verify_no_dangerous_maintenance" not in source
    assert "importlib" not in source
    assert "eval(" not in source
    assert "exec(" not in source
