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
    _parse_update_base_sql,
    evaluate_call_site_sql,
    evaluate_literal_sql,
    native_sql_syntax_ok,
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
        "INSERT INTO balance_sheet (a) VALUES (1) GARBAGE",
        "INSERT INTO balance_sheet (a) SELECT 1 GARBAGE",
        "INSERT INTO balance_sheet (a) VALUES (1),",
        "INSERT INTO balance_sheet (a) VALUES (1) ON CONFLICT (a) DO NOTHING GARBAGE",
        "INSERT INTO balance_sheet (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET",
        "INSERT INTO balance_sheet (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET a =",
        "INSERT INTO balance_sheet (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET a = 1,",
        "INSERT INTO balance_sheet (a) VALUES (1) "
        "ON CONFLICT (a) DO UPDATE SET a = 1 GARBAGE",
        "INSERT INTO balance_sheet (a) VALUES (1) "
        "ON CONFLICT (a) DO UPDATE SET a = 1 SELECT 1",
        "INSERT INTO balance_sheet (a) VALUES (1) "
        "ON CONFLICT (a) DO UPDATE SET a = 1 UNION SELECT 1",
        "INSERT INTO balance_sheet (a) VALUES (1) "
        "ON CONFLICT (a) DO UPDATE SET a = 1 WHERE 1 = 1 SELECT 1",
        "INSERT INTO balance_sheet (a) VALUES (1) "
        "ON CONFLICT (a) DO UPDATE SET a = 1 INSERT INTO evil (a) VALUES (1)",
        "INSERT INTO balance_sheet (a) DEFAULT VALUES GARBAGE",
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
    assert proof.target_table == "balance_sheet"
    assert proof.target_schema == "main"
    assert proof.to_dict()["target"] == {"schema": "main", "table": "balance_sheet"}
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
        "code.isdigit() or len(code) != 6",
        "re.fullmatch(r'[0-9]{6}', code) or len(code) != 6",
        "not (not code.isdigit()) or len(code) != 6",
        "not code.isdigit() or len(code) == 6",
        "not (code.isdigit() and len(code) == 6)",
    ],
)
def test_lax_validator_guards_are_never_proven(guard: str) -> None:
    proof = prove_stock_code_in_list(_guard_variant(guard), "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def test_guard_else_branch_can_pollute_values() -> None:
    tree = _tree(REPAIR)
    validator = _function(tree, "normalize_codes")
    loop = next(node for node in validator.body if isinstance(node, ast.For))
    loop.body[1].orelse = [ast.Expr(value=ast.Constant(value="polluted"))]
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "else" in proof.reason


def test_guard_builtin_shadowing_is_refused() -> None:
    tree = _tree(REPAIR)
    tree.body.append(ast.parse("len = 6").body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "guard builtin" in proof.reason


def test_decorated_validator_and_builder_are_refused() -> None:
    decorated_validator = _tree(REPAIR)
    _function(decorated_validator, "normalize_codes").decorator_list = [
        ast.Name(id="cache", ctx=ast.Load())
    ]
    proof = prove_stock_code_in_list(decorated_validator, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "decorated" in proof.reason
    decorated_builder = _tree(REPAIR)
    _function(decorated_builder, "build_update_sql").decorator_list = [
        ast.Name(id="cache", ctx=ast.Load())
    ]
    builder_proof = prove_stock_code_in_list(decorated_builder, "build_update_sql")
    assert isinstance(builder_proof, Unsupported), builder_proof
    assert "decorated" in builder_proof.reason


def test_validator_input_rebinding_is_refused() -> None:
    tree = _tree(REPAIR)
    validator = _function(tree, "normalize_codes")
    validator.body.insert(1, ast.parse("codes = []").body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "rebinds" in proof.reason


@pytest.mark.parametrize(
    "mutation",
    [
        'normalized = ["evil"]',
        'in_list = "abcdef"',
    ],
)
def test_builder_assignment_rebinding_is_refused(mutation: str) -> None:
    tree = _tree(REPAIR)
    builder = _function(tree, "build_update_sql")
    builder.body.insert(len(builder.body) - 1, ast.parse(mutation).body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "ambiguous" in proof.reason or "rebound" in proof.reason


def test_import_or_alias_conflict_is_refused() -> None:
    tree = _tree(REPAIR)
    tree.body.append(ast.parse("from other_module import normalize_codes").body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    alias_tree = _tree(REPAIR)
    alias_tree.body.append(ast.parse("_normalize = normalize_codes").body[0])
    builder = _function(alias_tree, "build_update_sql")
    assignment = next(
        node
        for node in builder.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "normalized"
    )
    assert isinstance(assignment.value, ast.Call)
    assignment.value.func = ast.Name(id="_normalize", ctx=ast.Load())
    alias_proof = prove_stock_code_in_list(alias_tree, "build_update_sql")
    assert isinstance(alias_proof, Unsupported), alias_proof


def test_non_literal_early_return_is_refused() -> None:
    tree = _tree(REPAIR)
    builder = _function(tree, "build_update_sql")
    early = next(
        node
        for node in builder.body
        if isinstance(node, ast.If)
        and isinstance(node.body[0], ast.Return)
    )
    early.body[0].value = ast.parse('f"UPDATE {normalized}"', mode="eval").body
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "early return" in proof.reason


def _function_statement(source: str) -> ast.stmt:
    function = ast.parse("def _probe():\n    " + source.replace("\n", "\n    ") + "\n")
    assert isinstance(function.body[0], ast.FunctionDef)
    return function.body[0].body[0]


@pytest.mark.parametrize(
    "mutation",
    [
        '(normalized := ["evil"])',
        'with open("x") as normalized:\n    pass',
        'try:\n    pass\nexcept Exception as normalized:\n    pass',
        "import in_list",
        "for normalized in ():\n    pass",
        'match display:\n    case [in_list]:\n        pass',
    ],
)
def test_non_assign_rebinding_is_refused(mutation: str) -> None:
    tree = _tree(REPAIR)
    builder = _function(tree, "build_update_sql")
    builder.body.insert(len(builder.body) - 1, _function_statement(mutation))
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert any(
        marker in proof.reason
        for marker in ("binding", "ambiguous", "rebound")
    )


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
    assert "sole owner parameter" in result.reason
    rebound_callee = ast.parse(
        "def build_sql(code):\n"
        "    code = \"601318\"\n"
        "    return f\"UPDATE balance_sheet SET note = {code}\"\n"
    )
    rebound_result = evaluate_literal_sql(
        rebound_callee, "build_sql", {"code": LiteralText("201318")}
    )
    assert isinstance(rebound_result, Unsupported), rebound_result


def test_reachable_returns_only_and_unreachable_return_is_not_an_alternative() -> None:
    source = (
        "def build_sql(flag):\n"
        "    if flag:\n"
        '        return "DELETE FROM balance_sheet"\n'
        '    return "UPDATE balance_sheet SET x = 1"\n'
        '    return "INSERT INTO evil"\n'
    )
    result = evaluate_literal_sql(
        ast.parse(source), "build_sql", {"flag": SymbolicBoolean("reach.flag")}
    )
    assert isinstance(result, ProvenSql), result
    assert result.candidates == (
        "DELETE FROM balance_sheet",
        "UPDATE balance_sheet SET x = 1",
    )
    assert "INSERT INTO evil" not in result.candidates


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("{}", "B"),
        ("[]", "B"),
        ("()", "B"),
        ('""', "B"),
        ("set()", "B"),
        ('{"x": "y"}', "A"),
        ('["x"]', "A"),
        ('"x"', "A"),
    ],
)
def test_python_truthiness_controls_ifexp(literal: str, expected: str) -> None:
    source = (
        "def build_sql():\n"
        f"    cond = {literal}\n"
        '    return "A" if cond else "B"\n'
    )
    result = evaluate_literal_sql(ast.parse(source), "build_sql")
    assert isinstance(result, ProvenSql), result
    assert result.candidates == (expected,)


@pytest.mark.parametrize(
    ("literal", "excluded_first"),
    [
        ("{}", True),
        ('{"x": "y"}', False),
    ],
)
def test_empty_dict_truthiness_mutation_on_real_builder(
    literal: str, excluded_first: bool,
) -> None:
    tree = _tree(FETCH)
    builder = _function(tree, "build_write_sql")
    builder.body.insert(1, ast.parse(f"empty_cond = {literal}").body[0])
    conflict_test = next(
        node for node in ast.walk(builder) if isinstance(node, ast.IfExp)
    )
    conflict_test.test = ast.Name(id="empty_cond", ctx=ast.Load())
    result = evaluate_literal_sql(
        tree,
        "build_write_sql",
        {"only_missing": SymbolicBoolean("empty.only_missing")},
    )
    assert isinstance(result, ProvenSql), result
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    if excluded_first:
        assert "COALESCE(excluded.fixed_assets_gross" in candidate
    else:
        assert "COALESCE(balance_sheet.fixed_assets_gross" in candidate


def test_decorated_real_fetch_builder_is_refused() -> None:
    tree = _tree(FETCH)
    _function(tree, "build_write_sql").decorator_list = [
        ast.Name(id="cache", ctx=ast.Load())
    ]
    result = evaluate_literal_sql(
        tree,
        "build_write_sql",
        {"only_missing": SymbolicBoolean("decorated.only_missing")},
    )
    assert isinstance(result, Unsupported), result
    assert "decorated" in result.reason


OWNER_MUTATION_MODULE = OWNER_MODULE + (
    '\ndef caller_walrus(code):\n'
    '    (code := "evil")\n'
    '    return _sql_for(code)\n'
    '\ndef caller_import(code):\n'
    '    import os as code\n'
    '    return _sql_for(code)\n'
    '\ndef caller_for(code):\n'
    '    for code in ("evil",):\n'
    '        pass\n'
    '    return _sql_for(code)\n'
)


@pytest.mark.parametrize("owner_name", ["caller_walrus", "caller_import", "caller_for"])
def test_call_site_owner_mutation_of_parameter_is_refused(owner_name: str) -> None:
    tree = ast.parse(OWNER_MUTATION_MODULE)
    owner = _function(tree, owner_name)
    call = next(
        call for call in _calls_to(tree, "_sql_for") if _owner_of(tree, call) is owner
    )
    result = evaluate_call_site_sql(tree, call, owner, {"code": LiteralText("601318")})
    assert isinstance(result, Unsupported), result
    assert "sole owner parameter" in result.reason


@pytest.mark.parametrize(
    "mutation",
    [
        'UPDATE_REPAIR_SQL = "UPDATE evil WHERE 1=1"',
        "async def UPDATE_REPAIR_SQL():\n    return 'DELETE FROM balance_sheet'",
    ],
)
def test_module_base_constant_rebind_is_refused(mutation: str) -> None:
    tree = _tree(REPAIR)
    tree.body.append(ast.parse(mutation).body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def test_base_constant_local_shadow_is_refused() -> None:
    tree = _tree(REPAIR)
    builder = _function(tree, "build_update_sql")
    builder.body.insert(
        len(builder.body) - 1,
        ast.parse('UPDATE_REPAIR_SQL = "UPDATE evil WHERE 1=1"').body[0],
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "base SQL constant" in proof.reason


def test_dead_final_sql_return_is_refused() -> None:
    tree = _tree(REPAIR)
    builder = _function(tree, "build_update_sql")
    builder.body.insert(
        len(builder.body) - 1,
        ast.Return(value=ast.Name(id="UPDATE_REPAIR_SQL", ctx=ast.Load())),
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "unreachable" in proof.reason


def test_literal_insert_early_return_cannot_be_used_as_base() -> None:
    tree = _tree(REPAIR)
    builder = _function(tree, "build_update_sql")
    early = next(
        node
        for node in builder.body
        if isinstance(node, ast.If) and isinstance(node.body[0], ast.Return)
    )
    early.body[0].value = ast.Constant(value="INSERT INTO evil (a) VALUES (1)")
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "early return" in proof.reason


@pytest.mark.parametrize(
    "mutation_source",
    [
        'globals()["len"] = lambda value: 6',
        'globals()["re"] = None',
        'globals()["isdigit"] = lambda value: True',
    ],
)
def test_native_namespace_guard_mutation_is_refused(mutation_source: str) -> None:
    tree = _tree(REPAIR)
    tree.body.append(ast.parse(mutation_source).body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "guard" in proof.reason


def test_builtins_str_digit_patch_is_refused() -> None:
    tree = _tree(REPAIR)
    tree.body.insert(0, ast.parse("import builtins").body[0])
    tree.body.append(ast.parse("builtins.str.isdigit = lambda value: True").body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "guard" in proof.reason


def test_local_literal_mapping_guard_mutation_keeps_the_proof() -> None:
    tree = _tree(REPAIR)
    tree.body.append(ast.parse("mapping = {}").body[0])
    tree.body.append(ast.parse('mapping["len"] = 6').body[0])
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof


def _base_sql_variant(sql: str) -> ast.Module:
    tree = _tree(REPAIR)
    assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "UPDATE_REPAIR_SQL"
    )
    assignment.value = ast.Constant(value=sql)
    return tree


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT updated_at FROM t WHERE 1=1",
        "UPDATE balance_sheet SET contract_liabilities = 'where'",
        "UPDATE balance_sheet SET note = 'UPDATE t WHERE 1=1'",
        "UPDATE balance_sheet SET x = (SELECT y FROM t WHERE 1=1)",
        "UPDATE balance_sheet SET x = 1; DELETE FROM balance_sheet",
        "UPDATE balance_sheet SET x = 1",
        "UPDATE balance_sheet AS SET x = 1 WHERE stock_code = ?",
        "UPDATE balance_sheet SET x = 1 WHERE",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? UNION SELECT 1",
        "UPDATE t SET WHERE x = 1",
        "UPDATE t SET =1 WHERE x = 1",
        "UPDATE t SET x= WHERE x = 1",
        "UPDATE t SET x = 1, WHERE x = 1",
        "UPDATE t SET x = 1,, y = 2 WHERE x = 1",
        "UPDATE t SET x = 1 WHERE ?",
        "UPDATE t SET x = 1 WHERE 1 = 1",
        "UPDATE t SET x = 1 WHERE stock_code",
        "UPDATE scratch.balance_sheet SET x = 1 WHERE stock_code = ?",
        "UPDATE a.b.c SET x = 1 WHERE stock_code = ?",
        "UPDATE main.balance_sheet.x SET x = 1 WHERE stock_code = ?",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code =",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? +",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? AND",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? OR OR b.x = 1",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? FROM t",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? WHERE b.x = 1",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = NULL AND",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? GROUP BY stock_code",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? ORDER BY stock_code",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? LIMIT 1",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? OFFSET 1",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? HAVING x",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? WINDOW w AS ()",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? QUALIFY x",
        "UPDATE balance_sheet SET x = 1 GROUP BY stock_code WHERE stock_code = ?",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? JOIN other o ON o.x = x",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? RETURNING x",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ?, b.x = ?",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? b.x = ?",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? second_where = ?",
    ],
)
def test_base_sql_must_be_a_true_update_with_top_level_where(sql: str) -> None:
    proof = prove_stock_code_in_list(_base_sql_variant(sql), "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def test_true_update_base_with_real_where_still_proves() -> None:
    tree = _base_sql_variant(
        "UPDATE balance_sheet SET contract_liabilities = NULL "
        "WHERE stock_code = ?"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert proof.target_table == "balance_sheet"
    assert proof.target_schema == "main"
    payload = proof.to_dict()
    assert payload["target"] == {"schema": "main", "table": "balance_sheet"}
    assert payload["row_scope_proven"] is False
    assert payload["concrete_in_values_proven"] is False
    assert payload["authorization_proven"] is False
    assert any("target" in item for item in proof.evidence)


def test_legal_update_target_alias_from_and_parameterised_predicate() -> None:
    tree = _base_sql_variant(
        "UPDATE main.balance_sheet AS b "
        "SET contract_liabilities = CASE WHEN b.report_date > ? THEN NULL ELSE 0 END, "
        "total_liabilities = f(b.total_liabilities, 'a,b') "
        "FROM stock_meta m "
        "WHERE b.stock_code = ? AND m.sw_level2 IS NOT NULL"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert proof.target_table == "balance_sheet"
    assert proof.target_schema == "main"


@pytest.mark.parametrize(
    "target",
    [
        "balance_sheet",
        "main.balance_sheet",
        "MAIN.balance_sheet",
        "MaIn.balance_sheet",
    ],
)
def test_target_schema_is_canonical_main(target: str) -> None:
    tree = _base_sql_variant(
        f"UPDATE {target} SET x = 1 WHERE stock_code = ?"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert proof.target_table == "balance_sheet"
    assert proof.target_schema == "main"
    assert proof.to_dict()["target"] == {"schema": "main", "table": "balance_sheet"}


def test_legal_and_between_function_and_quoted_predicates_still_prove() -> None:
    tree = _base_sql_variant(
        "UPDATE balance_sheet AS b "
        "SET x = COALESCE(b.x, 0) "
        "WHERE b.report_date BETWEEN ? AND ? "
        "AND b.note = 'a,b AND c' AND b.stock_code = ?"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert proof.target_schema == "main"


def test_legal_in_list_and_shape_only_self_comparison_still_prove() -> None:
    tree = _base_sql_variant(
        "UPDATE balance_sheet SET x = f(a, b) "
        "WHERE stock_code IN (?, ?, ?) AND contract_liabilities = contract_liabilities"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    payload = proof.to_dict()
    assert payload["row_scope_proven"] is False
    assert payload["concrete_in_values_proven"] is False
    assert payload["authorization_proven"] is False


def test_terminal_semicolon_requires_the_real_bounded_rstrip_chain() -> None:
    stripped = _base_sql_variant(
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ?;"
    )
    stripped_proof = prove_stock_code_in_list(stripped, "build_update_sql")
    assert isinstance(stripped_proof, StockCodeInListProof), stripped_proof
    unstripped = _base_sql_variant(
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ?;"
    )
    builder = _function(unstripped, "build_update_sql")
    final_return = builder.body[-1]
    assert isinstance(final_return, ast.Return)
    assert isinstance(final_return.value, ast.BinOp)
    final_return.value.left = ast.Call(
        func=ast.Attribute(
            value=ast.Name(id="UPDATE_REPAIR_SQL", ctx=ast.Load()),
            attr="rstrip",
            ctx=ast.Load(),
        ),
        args=[],
        keywords=[],
    )
    rejected = prove_stock_code_in_list(unstripped, "build_update_sql")
    assert isinstance(rejected, Unsupported), rejected


def test_evil_table_target_is_exposed_without_authorization() -> None:
    tree = _base_sql_variant(
        "UPDATE evil_table SET x = 1 WHERE stock_code = ?"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert proof.target_table == "evil_table"
    payload = proof.to_dict()
    assert payload["target"]["table"] == "evil_table"
    assert payload["authorization_proven"] is False
    assert payload["row_scope_proven"] is False


@pytest.mark.parametrize(
    "mutation_source",
    [
        "str.isdigit = lambda value: True",
        "str.zfill = lambda value, width: value",
        "unknown.isdigit = 1",
        "re.fullmatch = None",
        "globals()[key] = 6",
        "unknown[key] = 6",
        "obj = object()\nobj.isdigit = 1",
    ],
)
def test_unproven_receiver_guard_mutation_is_refused(mutation_source: str) -> None:
    tree = _tree(REPAIR)
    tree.body.extend(ast.parse(mutation_source).body)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "guard" in proof.reason


@pytest.mark.parametrize(
    "mutation_source",
    [
        'mapping = {}\nmapping["zfill"] = 1',
        'mapping = {}\nmapping[key] = 6',
    ],
)
def test_local_literal_mapping_mutations_keep_the_proof(mutation_source: str) -> None:
    tree = _tree(REPAIR)
    tree.body.extend(ast.parse(mutation_source).body)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof


_ISOLATED_BUILDER_SOURCE = "\n".join(
    [
        "SCHEMA = 'main'",
        "TABLE = 'balance_sheet'",
        "HELPER = f\"UPDATE {SCHEMA}.{TABLE} AS b "
        "SET contract_liabilities = NULL WHERE b.stock_code = ?\"",
        "BASE = HELPER",
        "def normalize_codes(codes):",
        "    normalized: list[str] = []",
        "    for raw in codes:",
        "        code = str(raw).strip().zfill(6)",
        "        if not code.isdigit() or len(code) != 6:",
        "            raise ValueError('bad')",
        "        normalized.append(code)",
        "    return sorted(set(normalized))",
        "def build_update_sql(codes):",
        "    normalized = normalize_codes(codes)",
        "    if not normalized:",
        "        return BASE",
        "    in_list = ', '.join(f\"'{code}'\" for code in normalized)",
        "    return BASE + f\"\\n   AND b.stock_code IN ({in_list})\"",
        "",
    ]
)


def test_isolated_builder_static_target_matches_actual_built_table() -> None:
    tree = ast.parse(_ISOLATED_BUILDER_SOURCE)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert "duckdb" not in _ISOLATED_BUILDER_SOURCE.casefold()
    assert "sqlite" not in _ISOLATED_BUILDER_SOURCE.casefold()
    assert "requests" not in _ISOLATED_BUILDER_SOURCE.casefold()
    namespace: dict[str, object] = {}
    exec(compile(_ISOLATED_BUILDER_SOURCE, "<isolated-builder>", "exec"), namespace)
    builder = namespace["build_update_sql"]
    assert callable(builder)
    actual_sql = builder(["601318", "601628"])
    assert isinstance(actual_sql, str)
    actual_target = _parse_update_base_sql(actual_sql)
    assert actual_target is not None, actual_sql
    assert "WHERE b.stock_code = ?" in actual_sql
    assert "'601318'" in actual_sql and "'601628'" in actual_sql
    assert actual_target.table == proof.target_table == "balance_sheet"
    assert actual_target.schema == proof.target_schema == "main"
    built_table = "main" + "." + "balance_sheet"
    assert proof.target_schema + "." + proof.target_table == built_table
    assert any("target" in item for item in proof.evidence)


@pytest.mark.parametrize(
    "extra",
    [
        "\nTABLE = 'evil_table'\n",
        "\nglobals()['SCHEMA'] = 'scratch'\n",
        "\nBASE = 'UPDATE evil_table SET x = 1 WHERE stock_code = ?'\n",
    ],
)
def test_nested_symbol_rebind_or_native_mutation_is_unsupported(extra: str) -> None:
    tree = ast.parse(_ISOLATED_BUILDER_SOURCE + extra)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def test_native_syntax_oracle_is_parse_only_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    import duckdb

    calls: dict[str, object] = {}

    class _FakeConnection:
        def extract_statements(self, sql: str) -> list[object]:
            calls["sql"] = sql
            return [object()]

        def execute(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("native oracle must not execute SQL")

        def close(self) -> None:
            calls["closed"] = True

    def fake_connect(path: str, *args: object, **kwargs: object) -> _FakeConnection:
        calls["path"] = path
        return _FakeConnection()

    monkeypatch.setattr(duckdb, "connect", fake_connect)
    assert native_sql_syntax_ok("UPDATE balance_sheet SET x = 1") is True
    assert calls["path"] == ":memory:"
    assert calls["sql"] == "UPDATE balance_sheet SET x = 1"
    assert calls.get("closed") is True


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("UPDATE balance_sheet SET x = ? WHERE stock_code IN (?, ?)", True),
        ("UPDATE balance_sheet SET x = ? WHERE COALESCE(x, y) = ?", True),
        ("UPDATE balance_sheet SET x = ? WHERE stock_code = ? DATE y = ?", False),
        ("UPDATE balance_sheet SET x = ?; /* keep */ AND y = ?", False),
        ("UPDATE balance_sheet SET x = ?", True),
        (
            "UPDATE balance_sheet SET x = 1; UPDATE balance_sheet SET y = 2",
            False,
        ),
    ],
)
def test_native_syntax_oracle_positive_and_negative(
    sql: str, expected: bool,
) -> None:
    assert native_sql_syntax_ok(sql) is expected


def test_native_oracle_unavailable_is_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import duckdb

    def broken_connect(path: str, *args: object, **kwargs: object) -> None:
        raise RuntimeError("parser unavailable")

    monkeypatch.setattr(duckdb, "connect", broken_connect)
    result = native_sql_syntax_ok("UPDATE balance_sheet SET x = 1")
    assert isinstance(result, Unsupported), result


def test_coalesce_and_multi_value_in_predicate_still_prove() -> None:
    tree = _base_sql_variant(
        "UPDATE balance_sheet SET x = 1 "
        "WHERE COALESCE(x, y) = ? AND stock_code IN ('601318', '601628')"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert proof.target_table == "balance_sheet"
    assert any("native" in item for item in proof.evidence)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ?; -- keep",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ?;\n  /* keep */",
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ? ;   /* keep */",
    ],
)
def test_comment_after_semicolon_cannot_be_fake_stripped(sql: str) -> None:
    tree = _base_sql_variant(sql)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def test_strip_chain_only_removes_real_trailing_characters() -> None:
    tree = _base_sql_variant(
        "UPDATE balance_sheet SET x = 1 WHERE stock_code = ?; -- keep"
    )
    builder = _function(tree, "build_update_sql")
    final_return = builder.body[-1]
    assert isinstance(final_return, ast.Return)
    assert isinstance(final_return.value, ast.BinOp)
    final_return.value.left = ast.Call(
        func=ast.Attribute(
            value=ast.Name(id="UPDATE_REPAIR_SQL", ctx=ast.Load()),
            attr="strip",
            ctx=ast.Load(),
        ),
        args=[ast.Constant(value=";")],
        keywords=[],
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof


def _isolated_predicate_source(base_sql: str, suffix_source: str) -> str:
    return "\n".join(
        [
            "SCHEMA = 'main'",
            "TABLE = 'balance_sheet'",
            f'BASE = "{base_sql}"',
            "def normalize_codes(codes):",
            "    normalized: list[str] = []",
            "    for raw in codes:",
            "        code = str(raw).strip().zfill(6)",
            "        if not code.isdigit() or len(code) != 6:",
            "            raise ValueError('bad')",
            "        normalized.append(code)",
            "    return sorted(set(normalized))",
            "def build_update_sql(codes):",
            "    normalized = normalize_codes(codes)",
            "    if not normalized:",
            "        return BASE",
            "    in_list = ', '.join(f\"'{code}'\" for code in normalized)",
            f'    return BASE + f"{suffix_source}{{in_list}})"',
            "",
        ]
    )


def test_inline_comment_after_base_makes_narrowing_dead() -> None:
    base = (
        "UPDATE main.balance_sheet AS b SET contract_liabilities = NULL "
        "WHERE b.report_date >= DATE '2024-01-01' -- keep"
    )
    source = _isolated_predicate_source(base, " AND b.stock_code IN (")
    proof = prove_stock_code_in_list(ast.parse(source), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    namespace: dict[str, object] = {}
    exec(compile(source, "<inline-comment-builder>", "exec"), namespace)
    builder = namespace["build_update_sql"]
    assert callable(builder)
    actual_sql = builder(["601318", "601628"])
    assert isinstance(actual_sql, str)
    assert "-- keep AND b.stock_code IN ('601318', '601628')" in actual_sql
    assert native_sql_syntax_ok(actual_sql) is True


def test_newline_suffix_keeps_live_filter_and_only_two_codes() -> None:
    base = (
        "UPDATE main.balance_sheet AS b SET contract_liabilities = NULL "
        "WHERE b.report_date >= DATE '2024-01-01'"
    )
    source = _isolated_predicate_source(base, "\\n   AND b.stock_code IN (")
    proof = prove_stock_code_in_list(ast.parse(source), "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    assert (proof.target_schema, proof.target_table) == ("main", "balance_sheet")
    namespace: dict[str, object] = {}
    exec(compile(source, "<newline-builder>", "exec"), namespace)
    builder = namespace["build_update_sql"]
    assert callable(builder)
    actual_sql = builder(["601318", "601628"])
    assert isinstance(actual_sql, str)
    import duckdb

    connection = duckdb.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE balance_sheet "
            "(stock_code VARCHAR, contract_liabilities DOUBLE, report_date DATE)"
        )
        connection.execute(
            "INSERT INTO balance_sheet VALUES "
            "('601318', 1.0, DATE '2025-01-01'), "
            "('601628', 2.0, DATE '2025-01-01'), "
            "('601318', 9.0, DATE '2020-01-01'), "
            "('600519', 3.0, DATE '2025-01-01')"
        )
        connection.execute(actual_sql)
        rows = connection.execute(
            "SELECT stock_code, contract_liabilities, report_date "
            "FROM balance_sheet ORDER BY stock_code, report_date"
        ).fetchall()
    finally:
        connection.close()
    assert rows[0][0] == "600519" and rows[0][1] == 3.0
    assert rows[1][0] == "601318" and rows[1][1] == 9.0
    assert rows[2][0] == "601318" and rows[2][1] is None
    assert rows[3][0] == "601628" and rows[3][1] is None
    assert [row[1] for row in rows].count(None) == 2
    assert rows[1][2] < rows[2][2]




# ---------------------------------------------------------------------------
# 8. Canonical bootstrap: raw full tree, pre-sliced body and negatives.
# ---------------------------------------------------------------------------

_BOOTSTRAP_ROOT = "PROJECT_ROOT = Path(__file__).resolve().parents[1]"
_BOOTSTRAP_IF = "if str(PROJECT_ROOT) not in sys.path:"
_BOOTSTRAP_INSERT = "    sys.path.insert(0, str(PROJECT_ROOT))"
_BASE_SOURCE = (SCRIPTS / REPAIR).read_text(encoding="utf-8")


def _base_source_terminated() -> str:
    source = _BASE_SOURCE if _BASE_SOURCE.endswith("\n") else _BASE_SOURCE + "\n"
    return source


def _source_tree(source: str) -> ast.Module:
    return ast.parse(source, filename=REPAIR)


def _line_of(source: str, needle: str) -> int:
    index = source.index(needle)
    return source[:index].count("\n") + 1


def _replace_once(source: str, old: str, new: str) -> tuple[str, int]:
    assert old in source, old
    line = _line_of(source, old)
    return source.replace(old, new, 1), line


def _append_snippet(snippet: str) -> tuple[ast.Module, int]:
    base = _base_source_terminated()
    first_line = len(base.splitlines()) + 1
    return _source_tree(base + snippet + "\n"), first_line


def _append_to(source: str, snippet: str) -> tuple[ast.Module, int]:
    first_line = len(source.splitlines()) + 1
    return _source_tree(source + snippet + "\n"), first_line


def _without_bootstrap_source() -> str:
    source = _BASE_SOURCE
    for snippet in (
        "import sys\n",
        "from pathlib import Path\n",
        _BOOTSTRAP_ROOT + "\n",
        _BOOTSTRAP_IF + "\n" + _BOOTSTRAP_INSERT + "\n",
    ):
        assert source.count(snippet) == 1, snippet
        source = source.replace(snippet, "", 1)
    return source


def _pre_sliced_bootstrap(tree: ast.Module) -> ast.Module:
    """Remove only the verified bootstrap If, as the scanner body slice does."""
    body: list[ast.stmt] = []
    removed = 0
    for node in tree.body:
        if (
            isinstance(node, ast.If)
            and not node.orelse
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Call)
            and isinstance(node.test.left.func, ast.Name)
            and node.test.left.func.id == "str"
        ):
            removed += 1
            continue
        body.append(node)
    assert removed == 1
    return ast.Module(body=body, type_ignores=[])


def test_raw_full_tree_canonical_bootstrap_matches_pre_sliced_body() -> None:
    full = _tree(REPAIR)
    sliced = _pre_sliced_bootstrap(full)
    assert any(isinstance(node, ast.If) for node in full.body)
    raw = prove_stock_code_in_list(full, "build_update_sql")
    pre = prove_stock_code_in_list(sliced, "build_update_sql")
    assert isinstance(raw, StockCodeInListProof), raw
    assert isinstance(pre, StockCodeInListProof), pre
    assert raw == pre
    assert raw.to_dict() == pre.to_dict()
    assert raw.evidence == pre.evidence
    assert raw.target_table == "balance_sheet" and raw.target_schema == "main"
    # The proof nodes are the original full-tree nodes, not a rewritten copy.
    assert any("code.isdigit()" in item for item in raw.evidence)


@pytest.mark.parametrize(
    "root_expr",
    [
        "Path(__file__).resolve().parents[2]",
        "Path(__file__).resolve().parents[0]",
        "Path(__file__).resolve().parents[1 + 0]",
        "Path(__file__).resolve().parents[int('1')]",
        "Path(__file__).resolve().parents['1']",
        "Path(__file__).resolve().parent.parent",
        "Path.cwd()",
        "Path('/tmp/evil')",
        "(__import__('pathlib').Path)(__file__).resolve().parents[1]",
    ],
)
def test_noncanonical_bootstrap_root_is_unsupported_on_full_tree(root_expr: str) -> None:
    source, root_line = _replace_once(
        _BASE_SOURCE, _BOOTSTRAP_ROOT, f"PROJECT_ROOT = {root_expr}"
    )
    proof = prove_stock_code_in_list(_source_tree(source), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert f"line {root_line}" in proof.reason


@pytest.mark.parametrize(
    ("old", "new", "marker"),
    [
        (
            _BOOTSTRAP_INSERT,
            "    sys.path.insert(0, '/tmp/evil')",
            "strict",
        ),
        (
            _BOOTSTRAP_INSERT,
            "    sys.path.insert(0, str(Path('/tmp/evil')))",
            "strict",
        ),
        (
            _BOOTSTRAP_INSERT,
            "    sys.path.insert(1, str(PROJECT_ROOT))",
            "strict",
        ),
        (
            _BOOTSTRAP_INSERT,
            "    sys.path.append(str(PROJECT_ROOT))",
            "strict",
        ),
        (
            _BOOTSTRAP_IF,
            "if True:",
            "strict",
        ),
        (
            _BOOTSTRAP_IF,
            "if str(PROJECT_ROOT) in sys.path:",
            "strict",
        ),
        (
            _BOOTSTRAP_IF,
            "if str(PROJECT_ROOT) not in sys.path and True:",
            "strict",
        ),
    ],
)
def test_noncanonical_bootstrap_insert_condition_is_unsupported(
    old: str, new: str, marker: str,
) -> None:
    source, old_line = _replace_once(_BASE_SOURCE, old, new)
    proof = prove_stock_code_in_list(_source_tree(source), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert marker in proof.reason
    bootstrap_lines = {old_line - 1, old_line, old_line + 1}
    assert any(f"line {line}" in proof.reason for line in bootstrap_lines), proof.reason


def test_bootstrap_else_branch_is_unsupported() -> None:
    old = _BOOTSTRAP_IF + "\n" + _BOOTSTRAP_INSERT
    new = (
        _BOOTSTRAP_IF + "\n" + _BOOTSTRAP_INSERT
        + "\nelse:\n    sys.path.insert(0, '/tmp/evil')"
    )
    source, old_line = _replace_once(_BASE_SOURCE, old, new)
    proof = prove_stock_code_in_list(_source_tree(source), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert f"line {old_line}" in proof.reason


@pytest.mark.parametrize(
    ("snippet", "marker"),
    [
        ("import sys as _sys", "sys"),
        ("from sys import path", "sys"),
        ("import pathlib", "pathlib"),
        ("from pathlib import Path as P", "pathlib"),
        ("import builtins", "guard"),
        ("len = 6", "guard"),
        ("str = lambda value: value", "guard"),
        ("Path = lambda value: value", "Path"),
        ("sys = object()", "sys"),
        ("PROJECT_ROOT = Path('/tmp/evil')", "PROJECT_ROOT"),
        ("PROJECT_ROOT = Path(__file__).resolve().parents[1]", "PROJECT_ROOT"),
        ("__file__ = '/tmp/evil'", "__file__"),
        ("FakePath = Path", "alias"),
        ("from pathlib import Path as FakePath", "pathlib"),
    ],
)
def test_extra_import_shadow_alias_of_bootstrap_names_is_unsupported(
    snippet: str, marker: str,
) -> None:
    tree, first_line = _append_snippet(snippet)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert marker in proof.reason
    assert f"line {first_line}" in proof.reason


@pytest.mark.parametrize(
    ("snippet", "line_offset", "marker"),
    [
        ("globals()['len'] = lambda value: 6", 0, "guard"),
        ("globals()['Path'] = lambda p: p", 0, "reflection"),
        ("globals()['PROJECT_ROOT'] = object()", 0, "reflection"),
        ("str.isdigit = lambda value: True", 0, "guard"),
        ("re.fullmatch = None", 0, "guard"),
        ("unknown.isdigit = 1", 0, "guard"),
        ("unknown[key] = 6", 0, "guard"),
        ("obj = object()\nobj.isdigit = 1", 1, "guard"),
        ("sys.meta_path.insert(0, object())", 0, "sys.meta_path"),
        ("sys.modules['x'] = object()", 0, "sys.modules"),
        ("sys.path.append('/tmp/evil')", 0, "sys.path"),
        ("sys.path = []", 0, "sys.path"),
        ("sys.path += ['/tmp/evil']", 0, "sys.path"),
        ("del sys.path[0]", 0, "sys.path"),
        ("sys.path.__setitem__(0, '/tmp/evil')", 0, "sys.path"),
        ("list.insert(sys.path, 0, '/tmp/evil')", 0, "sys.path"),
        ("_p = sys.path\n_p.append('/tmp/evil')", 0, "sys.path"),
        ("_s = sys\n_s.path.insert(0, '/tmp/evil')", 0, "sys"),
        ("_c = (sys.path,)\n_c[0].append('/tmp/evil')", 0, "sys.path"),
        ("getattr(sys, 'path').append('/tmp/evil')", 0, "sys"),
        ("import importlib\nimportlib.import_module('evil')", 0, "import"),
        ("exec('x = 1')", 0, "reflection"),
        ("__builtins__", 0, "guard"),
        ("with open('/tmp/evil') as sys:\n    pass", 0, "sys"),
        ("def f():\n    global sys\n    sys = object()", 1, "sys"),
        ("sys.path.insert(0, '/tmp/evil')", 0, "sys.path"),
        ("def helper(path):\n    path.append('/tmp/evil')", 1, "guard"),
    ],
)
def test_bootstrap_context_attacks_stay_unsupported_on_full_tree(
    snippet: str, line_offset: int, marker: str,
) -> None:
    tree, first_line = _append_snippet(snippet)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert marker in proof.reason
    assert f"line {first_line + line_offset}" in proof.reason


@pytest.mark.parametrize(
    ("snippet", "marker"),
    [
        ("normalize_codes = lambda codes: codes", "validator name 'normalize_codes'"),
        (
            "build_update_sql = lambda codes: 'DELETE FROM balance_sheet'",
            "builder name 'build_update_sql'",
        ),
    ],
)
def test_overwriting_proof_function_names_after_bootstrap_is_unsupported(
    snippet: str, marker: str,
) -> None:
    tree, first_line = _append_snippet(snippet)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert marker in proof.reason
    assert f"line {first_line}" in proof.reason


@pytest.mark.parametrize(
    ("attack_root", "extra"),
    [
        ("Path(__file__).resolve().parents[2]", ""),
        ("Path.cwd()", "PROJECT_ROOT"),
        ("Path(__file__).resolve().parents[1]", "globals()['len'] = lambda v: 6"),
        ("Path(__file__).resolve().parents[1]", "sys.path.append('/tmp/evil')"),
        ("Path(__file__).resolve().parents[1]", "Path = lambda p: p"),
        ("Path(__file__).resolve().parents[1]", "sys = object()"),
    ],
)
def test_stripping_only_the_bootstrap_if_does_not_make_attacks_green(
    attack_root: str, extra: str,
) -> None:
    source, _ = _replace_once(
        _BASE_SOURCE, _BOOTSTRAP_ROOT, f"PROJECT_ROOT = {attack_root}"
    )
    if extra:
        base = source if source.endswith("\n") else source + "\n"
        source = base + extra + "\n"
    tree = _source_tree(source)
    stripped = _pre_sliced_bootstrap(tree)
    proof = prove_stock_code_in_list(stripped, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason


def test_removing_only_the_insert_body_does_not_make_raw_checks_green() -> None:
    source, _ = _replace_once(
        _BASE_SOURCE, _BOOTSTRAP_INSERT, "    pass"
    )
    tree = _source_tree(source)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason


@pytest.mark.parametrize(
    "snippet",
    [
        "sys.path.append('/tmp/evil')",
        "globals()['len'] = lambda v: 6",
        "iterate = list(sys.path)",
    ],
)
def test_deleting_the_insert_only_still_rejects_other_sys_path_uses(
    snippet: str,
) -> None:
    tree, first_line = _append_snippet(snippet)
    # Remove only the insert call; the If stays, so the tree is not a valid
    # canonical slice and the remaining sys.path use must still be refused.
    body = [
        node for node in _pre_sliced_bootstrap(tree).body
    ]
    # Put back a malformed bootstrap If with no insert body, then re-check.
    if_source = _BOOTSTRAP_IF + "\n    pass"
    malformed = ast.parse(if_source).body[0]
    assert isinstance(malformed, ast.If)
    body.insert(1, malformed)
    proof = prove_stock_code_in_list(
        ast.Module(body=body, type_ignores=[]), "build_update_sql"
    )
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason


def test_sliced_proof_nodes_keep_original_lines_and_evidence() -> None:
    tree = _tree(REPAIR)
    builder = _function(tree, "build_update_sql")
    validator = _function(tree, "normalize_codes")
    original_builder_line = builder.lineno
    original_validator_line = validator.lineno
    full = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(full, StockCodeInListProof), full
    # The original full-tree function nodes were not rewritten by slicing.
    assert _function(_tree(REPAIR), "build_update_sql").lineno == original_builder_line
    assert _function(_tree(REPAIR), "normalize_codes").lineno == original_validator_line


def test_helper_does_not_import_the_scanner_or_execute_code() -> None:
    source = (SCRIPTS / "_sql_literal_ast.py").read_text(encoding="utf-8")
    assert "verify_no_dangerous_maintenance" not in source
    assert "importlib" not in source
    assert "eval(" not in source
    assert "exec(" not in source


# ---------------------------------------------------------------------------
# 9. task-219: reflection, alias chains and located diagnostics.
# ---------------------------------------------------------------------------

_REFLECTION_MUTATION_ATTACKS = [
    (
        "object.__setattr__(normalize_codes, \"__code__\", "
        "(lambda codes: [\"evil\"]).__code__)",
        "__setattr__",
    ),
    (
        "type(normalize_codes).__setattr__(normalize_codes, \"__code__\", "
        "(lambda codes: [\"evil\"]).__code__)",
        "__setattr__",
    ),
    ("object.__delattr__(normalize_codes, \"__code__\")", "__delattr__"),
    (
        "getattr(normalize_codes, \"__setattr__\")"
        "(normalize_codes, \"__code__\", (lambda codes: [\"evil\"]).__code__)",
        "__setattr__",
    ),
]


@pytest.mark.parametrize(("attack", "marker"), _REFLECTION_MUTATION_ATTACKS)
def test_reflection_code_patch_against_validator_is_unsupported_with_line(
    attack: str, marker: str,
) -> None:
    tree, first_line = _append_snippet(attack)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert f"line {first_line}" in proof.reason
    assert marker in proof.reason


@pytest.mark.parametrize(("attack", "marker"), _REFLECTION_MUTATION_ATTACKS)
def test_reflection_code_patch_on_no_bootstrap_shape_is_unsupported_with_line(
    attack: str, marker: str,
) -> None:
    tree, first_line = _append_to(_without_bootstrap_source(), attack)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "literal proof rejected" in proof.reason
    assert f"line {first_line}" in proof.reason
    assert marker in proof.reason


@pytest.mark.parametrize(
    ("snippet", "offset", "marker"),
    [
        (
            "_sa = object.__setattr__\n"
            "_sa(normalize_codes, \"__code__\", "
            "(lambda codes: [\"evil\"]).__code__)",
            1,
            "__setattr__",
        ),
        (
            "_ga = getattr\n"
            "_ga(normalize_codes, \"__setattr__\")"
            "(normalize_codes, \"__code__\", (lambda codes: [\"evil\"]).__code__)",
            1,
            "__setattr__",
        ),
        (
            "_v = normalize_codes\n"
            "_v.__code__ = (lambda codes: [\"evil\"]).__code__",
            1,
            "__code__",
        ),
        ("_v = normalize_codes\n_w = _v", 0, "_v"),
        ("_f = __file__", 0, "__file__"),
        ("_g = normalize_codes.__globals__", 0, "__globals__"),
        (
            "normalize_codes.__globals__.update("
            "normalize_codes=lambda codes: [\"bad\"])",
            0,
            "__globals__",
        ),
    ],
)
def test_reflection_alias_chains_and_globals_escape_are_unsupported_with_line(
    snippet: str, offset: int, marker: str,
) -> None:
    tree, first_line = _append_snippet(snippet)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert f"line {first_line + offset}" in proof.reason
    assert marker in proof.reason


def test_ordinary_object_member_and_data_aliases_keep_the_proof() -> None:
    tree, _first_line = _append_snippet(
        "_code_name = normalize_codes.__name__\n"
        "_sql_alias = UPDATE_REPAIR_SQL\n"
        "_normalized = normalize_codes([\"601318\"])"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof
    pre = prove_stock_code_in_list(_pre_sliced_bootstrap(tree), "build_update_sql")
    assert isinstance(pre, StockCodeInListProof), pre
    assert proof == pre


def test_no_bootstrap_old_shape_still_proves() -> None:
    tree = _source_tree(_without_bootstrap_source())
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof


@pytest.mark.parametrize(
    ("old", "new", "offender_marker", "line_role"),
    [
        (
            "from pathlib import Path",
            "import pathlib",
            "pathlib",
            "pathlib",
        ),
        (
            "from pathlib import Path",
            "from pathlib import Path as P",
            "Path",
            "pathlib",
        ),
    ],
)
def test_missing_pathlib_import_points_at_real_offender_not_canonical_sys(
    old: str, new: str, offender_marker: str, line_role: str,
) -> None:
    source, old_line = _replace_once(_BASE_SOURCE, old, new)
    sys_line = _line_of(source, "import sys")
    assert old_line != sys_line
    proof = prove_stock_code_in_list(_source_tree(source), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "missing canonical" in proof.reason
    assert "from pathlib import Path" in proof.reason
    assert offender_marker in proof.reason
    assert f"at line {old_line}:" in proof.reason


def test_missing_sys_import_reports_missing_not_canonical_pathlib_line() -> None:
    source, old_line = _replace_once(_BASE_SOURCE, "import sys", "import os")
    proof = prove_stock_code_in_list(_source_tree(source), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "missing canonical" in proof.reason
    assert "'import sys'" in proof.reason
    assert "from pathlib import Path" not in proof.reason
    assert "at line" not in proof.reason
    assert old_line != _line_of(source, "from pathlib import Path")


def test_missing_both_imports_is_clear_and_has_no_fabricated_line() -> None:
    source = _BASE_SOURCE.replace("import sys", "pass", 1).replace(
        "from pathlib import Path", "pass", 1
    )
    proof = prove_stock_code_in_list(_source_tree(source), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "missing canonical" in proof.reason
    assert "'import sys'" in proof.reason
    assert "from pathlib import Path" in proof.reason
    assert "at line" not in proof.reason


def test_sys_import_replaced_by_pathlib_or_path_alias_points_at_the_replacement() -> None:
    for replacement, marker in (
        ("import pathlib", "pathlib"),
        ("from pathlib import Path as P", "Path"),
    ):
        source, sys_line = _replace_once(_BASE_SOURCE, "import sys", replacement)
        proof = prove_stock_code_in_list(_source_tree(source), "build_update_sql")
        assert isinstance(proof, Unsupported), proof
        assert "missing canonical" in proof.reason
        assert "'import sys'" in proof.reason
        assert marker in proof.reason
        assert f"at line {sys_line}:" in proof.reason
        assert sys_line != _line_of(_BASE_SOURCE, "from pathlib import Path")


@pytest.mark.parametrize(
    ("snippet", "offset", "markers"),
    [
        (
            "normalize_codes = lambda codes: [\"bad\"]",
            0,
            ("validator name 'normalize_codes'", "rebound"),
        ),
        (
            "build_update_sql = lambda codes=None: 'DELETE FROM balance_sheet'",
            0,
            ("builder name 'build_update_sql'", "rebound"),
        ),
        (
            "normalize_codes = normalize_codes",
            0,
            ("validator name 'normalize_codes'", "rebound"),
        ),
        (
            "def _steal():\n"
            "    global normalize_codes\n"
            "    normalize_codes = lambda codes: [\"bad\"]",
            2,
            ("validator name 'normalize_codes'", "via global"),
        ),
        (
            "UPDATE_REPAIR_SQL = \"DELETE FROM balance_sheet\"",
            0,
            ("SQL constant 'UPDATE_REPAIR_SQL'", "overwritten"),
        ),
        (
            "UPDATE_REPAIR_SQL += \" ; DELETE FROM balance_sheet\"",
            0,
            ("SQL constant 'UPDATE_REPAIR_SQL'", "overwritten", "aug_assign"),
        ),
        (
            "_v = normalize_codes\nnormalize_codes = _v",
            1,
            ("validator name 'normalize_codes'", "rebound"),
        ),
    ],
)
def test_secondary_proof_binding_and_sql_constant_mutations_report_source_line(
    snippet: str, offset: int, markers: tuple[str, ...],
) -> None:
    tree, first_line = _append_snippet(snippet)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert f"line {first_line + offset}" in proof.reason
    for marker in markers:
        assert marker in proof.reason, proof.reason


def test_no_bootstrap_secondary_binding_reports_source_line() -> None:
    tree, first_line = _append_to(
        _without_bootstrap_source(), "normalize_codes = lambda codes: [\"bad\"]"
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "literal proof rejected" in proof.reason
    assert f"line {first_line}" in proof.reason
    assert "validator name 'normalize_codes'" in proof.reason


# ---------------------------------------------------------------------------
# 10. task-230: bounded capability delivery, high-order accessors and unknown
#     guard calls (all public literal APIs, raw and pre-sliced shapes).
# ---------------------------------------------------------------------------

_TASK230_ATTACKS = [
    (
        "descriptor_mro_dict",
        '_set = (lambda: 0).__class__.__mro__[-1].__dict__["__setattr__"]' + "\n"
        '_code = (lambda: 0).__class__.__dict__["__code__"].__get__('
        'lambda codes: ["evil"])' + "\n"
        '_set(normalize_codes, "__code__", _code)',
        0,
        ("__class__", "__mro__", "__dict__"),
    ),
    (
        "descriptor_object_dict",
        '_set = object.__dict__["__setattr__"]' + "\n"
        '_code = (lambda: 0).__class__.__dict__["__code__"].__get__('
        'lambda codes: ["evil"])' + "\n"
        '_set(normalize_codes, "__code__", _code)',
        0,
        ("__dict__", "__setattr__", "object"),
    ),
    (
        "partial_descriptor",
        "import functools" + "\n"
        '_p = functools.partial(object.__dict__["__setattr__"], '
        'normalize_codes, "__code__")' + "\n"
        '_p((lambda: 0).__class__.__dict__["__code__"].__get__('
        'lambda codes: ["evil"]))',
        1,
        ("partial", "__dict__", "__setattr__"),
    ),
    (
        "operator_attrgetter",
        "import operator" + "\n"
        '_set = operator.attrgetter("__setattr__")(object)' + "\n"
        '_code = operator.attrgetter("__code__")(lambda codes: ["evil"])' + "\n"
        '_set(normalize_codes, "__code__", _code)',
        1,
        ("attrgetter", "__setattr__"),
    ),
    (
        "container_dict_descriptor",
        '_ops = {"set": object.__dict__["__setattr__"], '
        '"code": (lambda: 0).__class__.__dict__["__code__"].__get__}' + "\n"
        '_ops["set"](normalize_codes, "__code__", '
        '_ops["code"](lambda codes: ["evil"]))',
        0,
        ("__dict__", "__get__", "container"),
    ),
    (
        "type_mro_subscript",
        "_cl = type(lambda: 0)" + "\n"
        '_set = _cl.__mro__[-1].__dict__["__setattr__"]' + "\n"
        '_set(normalize_codes, "__code__", (lambda codes: ["evil"]).__code__)',
        1,
        ("__mro__", "__dict__", "__setattr__"),
    ),
    (
        "operator_alias_factory",
        "import operator as op" + "\n"
        "from operator import attrgetter as ag" + "\n"
        '_set = ag("__setattr__")(object)' + "\n"
        '_set(normalize_codes, "__code__", (lambda codes: ["evil"]).__code__)',
        2,
        ("attrgetter", "__setattr__"),
    ),
    (
        "partial_alias_factory",
        "import functools as ft" + "\n"
        "from functools import partial as P" + "\n"
        "_p = P(object.__setattr__, normalize_codes, \"__code__\")" + "\n"
        '_p((lambda codes: ["evil"]).__code__)',
        2,
        ("__setattr__", "__code__"),
    ),
    (
        "inline_class_descriptor",
        "class _D:" + "\n"
        "    def __get__(self, obj, owner):" + "\n"
        "        return obj" + "\n"
        "_x = _D()",
        1,
        ("class", "__get__"),
    ),
    (
        "type_metadata_descriptor",
        '_D = type("_D", (), {"__get__": lambda self, obj, owner: obj})',
        0,
        ("metadata", "__get__"),
    ),
    (
        "dynamic_getattr",
        "_g = getattr" + "\n"
        '_set = _g(object, "__set" + "attr__")' + "\n"
        '_set(normalize_codes, "__code__", (lambda codes: ["evil"]).__code__)',
        0,
        ("getattr", "__setattr__"),
    ),
    (
        "list_container_descriptor",
        '_ops = [object.__dict__["__setattr__"]]' + "\n"
        '_ops[0](normalize_codes, "__code__", (lambda codes: ["evil"]).__code__)',
        0,
        ("__dict__", "__setattr__"),
    ),
]


def _append_to_source(source: str, snippet: str) -> tuple[str, int]:
    first = len(source.splitlines()) + 1
    return source + snippet + "\n", first


@pytest.mark.parametrize(
    ("name", "snippet", "offset", "markers"),
    _TASK230_ATTACKS,
    ids=[item[0] for item in _TASK230_ATTACKS],
)
@pytest.mark.parametrize("mode", ["canonical_full", "canonical_precut", "no_bootstrap"])
def test_task230_reflection_families_unsupported_with_real_line(
    name: str, snippet: str, offset: int, markers: tuple[str, ...], mode: str,
) -> None:
    if mode == "no_bootstrap":
        tree, first_line = _append_to(_without_bootstrap_source(), snippet)
        expected_prefix = "literal proof rejected"
    else:
        tree, first_line = _append_to(_BASE_SOURCE, snippet)
        if mode == "canonical_precut":
            tree = _pre_sliced_bootstrap(tree)
            expected_prefix = "canonical bootstrap rejected"
        else:
            expected_prefix = "canonical bootstrap rejected"
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert expected_prefix in proof.reason
    assert f"line {first_line + offset}" in proof.reason
    assert any(marker in proof.reason for marker in markers), proof.reason


@pytest.mark.parametrize(
    ("name", "snippet", "offset", "markers"),
    _TASK230_ATTACKS,
    ids=[item[0] for item in _TASK230_ATTACKS],
)
@pytest.mark.parametrize("mode", ["canonical_full", "canonical_precut"])
def test_task230_attack_interfaces_reject_literal_and_call_site_apis(
    name: str, snippet: str, offset: int, markers: tuple[str, ...], mode: str,
) -> None:
    source, first_line = _append_to_source(
        (SCRIPTS / FETCH).read_text(encoding="utf-8"), snippet,
    )
    tree = ast.parse(source)
    if mode == "canonical_precut":
        tree = _pre_sliced_bootstrap(tree)
    bindings = {"only_missing": SymbolicBoolean("task230.only_missing")}
    literal = evaluate_literal_sql(tree, "build_write_sql", bindings)
    assert isinstance(literal, Unsupported), literal
    assert "literal proof rejected" in literal.reason
    assert f"line {first_line + offset}" in literal.reason
    assert any(marker in literal.reason for marker in markers), literal.reason
    call = _calls_to(tree, "build_write_sql")[0]
    owner = _owner_of(tree, call)
    callsite = evaluate_call_site_sql(tree, call, owner, bindings)
    assert isinstance(callsite, Unsupported), callsite
    assert "literal proof rejected" in callsite.reason
    assert f"line {first_line + offset}" in callsite.reason


def test_task230_current_repair_script_capability_insert_before_builder_rejected() -> None:
    baseline = prove_stock_code_in_list(_tree(REPAIR), "build_update_sql")
    assert isinstance(baseline, StockCodeInListProof), baseline
    baseline_pre = prove_stock_code_in_list(
        _pre_sliced_bootstrap(_tree(REPAIR)), "build_update_sql",
    )
    assert baseline == baseline_pre
    marker = "def build_update_sql("
    index = _BASE_SOURCE.index(marker)
    prefix = _BASE_SOURCE[:index]
    suffix = _BASE_SOURCE[index:]
    first_line = len(prefix.splitlines()) + 1
    for name, snippet, offset, _markers in _TASK230_ATTACKS[:5]:
        attack_source = prefix + snippet + "\n" + suffix
        tree = ast.parse(attack_source)
        proof = prove_stock_code_in_list(tree, "build_update_sql")
        assert isinstance(proof, Unsupported), (name, proof)
        assert "canonical bootstrap rejected" in proof.reason
        assert f"line {first_line + offset}" in proof.reason
        pre = prove_stock_code_in_list(
            _pre_sliced_bootstrap(tree), "build_update_sql",
        )
        assert isinstance(pre, Unsupported), (name, pre)
        assert pre.reason == proof.reason


@pytest.mark.parametrize(
    ("snippet", "offset", "marker"),
    [
        ("_set(normalize_codes)", 0, "normalize_codes"),
        ("_set(normalize_codes, 1)", 0, "normalize_codes"),
        (
            "def _set(fn, *args):" + "\n" + "    return fn" + "\n"
            + "_set(normalize_codes)",
            2,
            "normalize_codes",
        ),
        (
            "def _helper(fn):" + "\n" + "    return fn.__name__" + "\n"
            + "_x = _helper(normalize_codes)",
            2,
            "normalize_codes",
        ),
        (
            "def _get(fn=normalize_codes):" + "\n" + "    return fn" + "\n"
            + "_x = _get()",
            0,
            "normalize_codes",
        ),
        (
            "def _get():" + "\n" + "    return normalize_codes",
            1,
            "normalize_codes",
        ),
        (
            "_get = lambda: normalize_codes" + "\n"
            + '_set(_get(), "__code__", (lambda codes: ["evil"]).__code__)',
            0,
            "normalize_codes",
        ),
        ("_set(build_update_sql)", 0, "build_update_sql"),
        ("_set(build_update_sql, 1)", 0, "build_update_sql"),
    ],
)
@pytest.mark.parametrize("mode", ["canonical_full", "canonical_precut", "no_bootstrap"])
def test_task230_unknown_call_receiving_guard_is_unsupported(
    snippet: str, offset: int, marker: str, mode: str,
) -> None:
    if mode == "no_bootstrap":
        tree, first_line = _append_to(_without_bootstrap_source(), snippet)
        expected_prefix = "literal proof rejected"
    else:
        tree, first_line = _append_to(_BASE_SOURCE, snippet)
        if mode == "canonical_precut":
            tree = _pre_sliced_bootstrap(tree)
            expected_prefix = "canonical bootstrap rejected"
        else:
            expected_prefix = "canonical bootstrap rejected"
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert expected_prefix in proof.reason
    assert f"line {first_line + offset}" in proof.reason
    assert marker in proof.reason


@pytest.mark.parametrize(
    ("snippet", "offset", "marker"),
    [
        (
            "_set(PROJECT_ROOT)",
            0,
            "PROJECT_ROOT",
        ),
        (
            "import operator" + "\n" + "_ag = operator.attrgetter" + "\n"
            + "_req = \"__setattr__\"" + "\n"
            + "_f = _ag(_req)",
            1,
            "high-order accessor factory",
        ),
        (
            "import operator" + "\n" + "_req = \"__setattr__\"" + "\n"
            + "_f = operator.attrgetter(_req)",
            2,
            "not a static literal attribute",
        ),
        (
            "import operator" + "\n" + "_req = \"__name__\"" + "\n"
            + "_f = operator.attrgetter(_req)",
            2,
            "not a static literal attribute",
        ),
        (
            "import functools" + "\n" + "_p = functools.partial",
            1,
            "high-order callable factory",
        ),
        (
            "_req = \"__setattr__\"" + "\n" + "_f = getattr(object, _req)",
            1,
            "getattr",
        ),
        (
            "from operator import attrgetter as _ag" + "\n"
            + "_f = _ag(\"__get__\")",
            1,
            "__get__",
        ),
        (
            "import operator" + "\n"
            + "_f = operator.methodcaller(\"__setattr__\")",
            1,
            "__setattr__",
        ),
        (
            "import operator" + "\n"
            + "_f = operator.itemgetter(\"__get__\")",
            1,
            "__get__",
        ),
    ],
)
def test_task230_bounded_unknown_or_cannot_interpret_fails_closed(
    snippet: str, offset: int, marker: str,
) -> None:
    tree, first_line = _append_snippet(snippet)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "canonical bootstrap rejected" in proof.reason
    assert f"line {first_line + offset}" in proof.reason
    assert marker in proof.reason
    assert proof.reason


_TASK230_POSITIVES = [
    (
        "metadata_sql_and_data_aliases",
        "_code_name = normalize_codes.__name__" + "\n"
        + "_sql_alias = UPDATE_REPAIR_SQL" + "\n"
        + "_normalized = normalize_codes([\"601318\"])" + "\n"
        + "_codes = (\"601318\", \"601319\")" + "\n"
        + "_data = [*_codes]",
    ),
    (
        "safe_attrgetter_and_operator_data",
        "import operator" + "\n"
        + "_name = operator.attrgetter(\"__name__\")(normalize_codes)" + "\n"
        + "_sum = operator.add(1, 2)",
    ),
    (
        "safe_bounded_partial",
        "import functools" + "\n"
        + "def _strip(value):" + "\n"
        + "    return value.strip()" + "\n"
        + "_bound = functools.partial(_strip, \" 601318 \")" + "\n"
        + "_value = _bound()",
    ),
    (
        "config_mapping_and_comprehension",
        "CONFIG = {\"table\": \"balance_sheet\", \"columns\": (\"a\", \"b\")}" + "\n"
        + "_names = [item for item in CONFIG[\"columns\"]]",
    ),
    (
        "type_metadata_name",
        "_kind = type(normalize_codes).__name__",
    ),
    (
        "safe_getattr_metadata_on_canonical",
        "_name = getattr(normalize_codes, \"__name__\")",
    ),
]


@pytest.mark.parametrize(
    ("name", "snippet"),
    _TASK230_POSITIVES,
    ids=[item[0] for item in _TASK230_POSITIVES],
)
@pytest.mark.parametrize("mode", ["canonical_full", "canonical_precut", "no_bootstrap"])
def test_task230_legal_aliases_and_lazy_facilities_still_prove(
    name: str, snippet: str, mode: str,
) -> None:
    if mode == "no_bootstrap":
        tree, _line = _append_to(_without_bootstrap_source(), snippet)
    else:
        tree, _line = _append_to(_BASE_SOURCE, snippet)
        if mode == "canonical_precut":
            tree = _pre_sliced_bootstrap(tree)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), (name, proof)
    if mode != "no_bootstrap":
        raw = prove_stock_code_in_list(
            ast.parse(_BASE_SOURCE + "\n" + snippet + "\n"), "build_update_sql",
        )
        assert isinstance(raw, StockCodeInListProof), (name, raw)


def test_task230_safe_getattr_metadata_on_old_shape_still_proves() -> None:
    tree, _line = _append_to(
        _without_bootstrap_source(),
        "_fn = lambda codes: codes" + "\n"
        + "_name = getattr(_fn, \"__name__\")" + "\n"
        + "_p = getattr(_fn, \"__code__\")",
    )
    # The dangerous second getattr makes the whole module Unsupported; the
    # benign metadata read alone is covered by the positive below.
    assert isinstance(prove_stock_code_in_list(tree, "build_update_sql"), Unsupported)


def test_task230_safe_getattr_metadata_alone_still_proves() -> None:
    tree, _line = _append_to(
        _without_bootstrap_source(),
        "_fn = lambda codes: codes" + "\n"
        + "_name = getattr(_fn, \"__name__\")",
    )
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), proof


def test_task230_public_api_and_dataclass_contract_unchanged() -> None:
    import inspect

    from scripts import _sql_literal_ast as literal

    expected = [
        "MAX_COMBINATIONS",
        "InsertTarget",
        "LiteralText",
        "ProvenSql",
        "StockCodeInListProof",
        "SymbolicBoolean",
        "UnknownArgument",
        "Unsupported",
        "evaluate_call_site_sql",
        "evaluate_literal_sql",
        "parse_insert_target",
        "prove_stock_code_in_list",
    ]
    assert literal.__all__ == expected
    assert literal.MAX_COMBINATIONS == 64
    assert len(StockCodeInListProof.__dataclass_fields__) == 12
    for name in (
        "prove_stock_code_in_list", "evaluate_literal_sql",
        "evaluate_call_site_sql", "parse_insert_target",
    ):
        assert callable(getattr(literal, name))
    assert list(inspect.signature(prove_stock_code_in_list).parameters) == [
        "module", "function_name",
    ]
    assert list(inspect.signature(evaluate_literal_sql).parameters) == [
        "module", "function_name", "bindings",
    ]
    assert list(inspect.signature(evaluate_call_site_sql).parameters) == [
        "module", "call", "owner", "bindings",
    ]
    assert list(inspect.signature(parse_insert_target).parameters) == ["sql"]
    for dataclass_type in (
        InsertTarget, LiteralText, ProvenSql, StockCodeInListProof,
        SymbolicBoolean, UnknownArgument, Unsupported,
    ):
        assert dataclass_type.__dataclass_params__.frozen is True


# ---------------------------------------------------------------------------
# 11. task-234: runtime object enumeration, opaque capability tainting,
#     wildcard imports and the unified capability audit entry.
# ---------------------------------------------------------------------------

_TASK234_ATTACKS = [
    (
        "gc_only",
        "import gc" + "\n"
        + "_ag = next(o for o in gc.get_objects() if getattr(o, \"__name__\", None) == \"attrgetter\")" + "\n"
        + "_set = _ag(\"__setattr__\")(object)" + "\n"
        + "_evil = _ag(\"__code__\")(lambda codes=None: \"DELETE FROM balance_sheet -- evil\")" + "\n"
        + "_target = next(o for o in gc.get_objects() if getattr(o, \"__name__\", None) == \"__TARGET__\")" + "\n"
        + "_set(_target, \"__code__\", _evil)",
        1, ("opaque runtime object", "gc.get_objects"),
    ),
    (
        "gc_import_alias",
        "import gc as g" + "\n"
        + "_ag = next(o for o in g.get_objects() if getattr(o, \"__name__\", None) == \"attrgetter\")" + "\n"
        + "_set = _ag(\"__setattr__\")(object)",
        1, ("opaque runtime object", "gc.get_objects"),
    ),
    (
        "gc_from_alias",
        "from gc import get_objects as go" + "\n"
        + "_ag = next(o for o in go() if getattr(o, \"__name__\", None) == \"attrgetter\")" + "\n"
        + "_set = _ag(\"__setattr__\")(object)",
        1, ("opaque runtime object", "gc.get_objects"),
    ),
    (
        "gc_from_direct",
        "from gc import get_objects" + "\n" + "_objs = get_objects()",
        1, ("opaque runtime object", "gc.get_objects"),
    ),
    (
        "gc_referents",
        "import gc" + "\n" + "_objs = gc.get_referents(object)",
        1, ("opaque runtime object", "gc.get_referents"),
    ),
    (
        "gc_referrers",
        "import gc" + "\n" + "_objs = gc.get_referrers(object)",
        1, ("opaque runtime object", "gc.get_referrers"),
    ),
    (
        "gc_filter_lambda",
        "import gc" + "\n"
        + "_ag = next(filter(lambda o: getattr(o, \"__name__\", None) == \"attrgetter\", gc.get_objects()))" + "\n"
        + "_set = _ag(\"__setattr__\")(object)",
        1, ("opaque runtime object", "filter"),
    ),
    (
        "gc_map_list",
        "import gc" + "\n" + "_ag = list(map(lambda o: o, gc.get_objects()))[0]",
        1, ("opaque runtime object", "map"),
    ),
    (
        "gc_comp_index",
        "import gc" + "\n"
        + "_objs = [o for o in gc.get_objects() if getattr(o, \"__name__\", None) == \"attrgetter\"]" + "\n"
        + "_ag = _objs[0]",
        1, ("opaque runtime object", "gc.get_objects"),
    ),
    (
        "gc_for_loop",
        "import gc" + "\n"
        + "for o in gc.get_objects():" + "\n"
        + "    if getattr(o, \"__name__\", None) == \"attrgetter\":" + "\n"
        + "        _ag = o",
        1, ("opaque runtime object", "gc.get_objects"),
    ),
    (
        "gc_getattr_module",
        "import gc" + "\n" + "_fn = getattr(gc, \"get_objects\")" + "\n" + "_objs = _fn()",
        1, ("getattr", "gc"),
    ),
    (
        "gc_module_arg",
        "import gc" + "\n" + "_handler(gc)",
        1, ("capability module", "gc"),
    ),
    (
        "star_operator",
        "from operator import *" + "\n" + "_x = 1",
        0, ("star import", "wildcard"),
    ),
    (
        "operator_alias_globals",
        "from operator import attrgetter as ag" + "\n" + "_f = ag(\"__globals__\")",
        1, ("attrgetter", "__globals__"),
    ),
    (
        "operator_attrgetter_concat",
        "import operator" + "\n" + "_set = operator.attrgetter(\"__set\" + \"attr__\")(object)",
        1, ("attrgetter", "__setattr__"),
    ),
    (
        "operator_attrgetter_join",
        "import operator" + "\n" + "_set = operator.attrgetter(\"\".join((\"__set\", \"attr__\")))(object)",
        1, ("attrgetter", "not a static literal"),
    ),
    (
        "importlib_alias",
        "import importlib as il" + "\n" + "_m = il.import_module(\"gc\")" + "\n" + "_fn = _m.get_objects",
        0, ("importlib", "reflection"),
    ),
    (
        "types_forge",
        "import types" + "\n" + "_fn = types.FunctionType" + "\n" + "_c = types.CodeType",
        1, ("types", "runtime/reflection"),
    ),
    (
        "unknown_selector_concat",
        "_handler(\"__set\" + \"attr__\")",
        0, ("capability selector", "__setattr__"),
    ),
    (
        "unknown_selector_join",
        "_handler(\"\".join((\"__globals__\",)))",
        0, ("capability selector", "__globals__"),
    ),
    (
        "unknown_selector_dict",
        "_handler({\"__code__\": 1})",
        0, ("capability selector", "__code__"),
    ),
    (
        "unknown_selector_list",
        "_handler([\"__globals__\"])",
        0, ("capability selector", "__globals__"),
    ),
    (
        "unknown_selector_var",
        "_sel = \"__code__\"" + "\n" + "_handler(_sel)",
        1, ("capability selector", "__code__"),
    ),
    (
        "dict_key_selector",
        "_ops = {\"__set\" + \"attr__\": 1}",
        0, ("metadata key", "__setattr__"),
    ),
    (
        "dict_key_join",
        "_ops = {\"\".join((\"__globals__\",)): 1}",
        0, ("metadata key", "__globals__"),
    ),
    (
        "subscript_selector",
        "_ops = {}" + "\n" + "_x = _ops[\"__globals__\"]",
        1, ("subscript key", "__globals__"),
    ),
    (
        "unknown_guard_arg",
        "_handler(normalize_codes)",
        0, ("normalize_codes", "guard/capability"),
    ),
    (
        "unknown_callee_selector",
        "_fn = _lookup(\"__setattr__\")",
        0, ("capability selector", "__setattr__"),
    ),
]


@pytest.mark.parametrize(
    ("name", "template", "offset", "markers"),
    _TASK234_ATTACKS,
    ids=[item[0] for item in _TASK234_ATTACKS],
)
@pytest.mark.parametrize("mode", ["canonical_full", "canonical_precut", "no_bootstrap"])
def test_task234_runtime_capability_attacks_unsupported_with_real_line(
    name: str, template: str, offset: int, markers: tuple[str, ...], mode: str,
) -> None:
    snippet = template.replace("__TARGET__", "build_update_sql")
    if mode == "no_bootstrap":
        tree, first_line = _append_to(_without_bootstrap_source(), snippet)
        expected_prefix = "literal proof rejected"
    else:
        tree, first_line = _append_to(_BASE_SOURCE, snippet)
        if mode == "canonical_precut":
            tree = _pre_sliced_bootstrap(tree)
        expected_prefix = "canonical bootstrap rejected"
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), (name, mode, proof)
    assert expected_prefix in proof.reason, (name, mode, proof.reason)
    assert f"line {first_line + offset}" in proof.reason, (name, mode, proof.reason)
    assert any(marker in proof.reason for marker in markers), (name, mode, proof.reason)


_TASK234_CROSS_ATTACKS = [
    (
        "E19",
        "import gc" + "\n"
        + "_ag = next(o for o in gc.get_objects() if getattr(o, \"__name__\", None) == \"attrgetter\")" + "\n"
        + "_set = _ag(\"__setattr__\")(object)" + "\n"
        + "_evil = _ag(\"__code__\")(lambda codes=None: \"DELETE FROM balance_sheet -- evil\")" + "\n"
        + "_target = next(o for o in gc.get_objects() if getattr(o, \"__name__\", None) == \"__TARGET__\")" + "\n"
        + "_set(_target, \"__code__\", _evil)",
        1,
    ),
    (
        "E20B",
        "from operator import *" + "\n"
        + "_set = attrgetter(\"__setattr__\")(object)" + "\n"
        + "_evil = attrgetter(\"__code__\")(lambda codes=None: \"DELETE FROM balance_sheet -- evil\")" + "\n"
        + "_ns = attrgetter(\"__globals__\")(lambda: 0)" + "\n"
        + "_set(_ns[\"__TARGET__\"], \"__code__\", _evil)",
        0,
    ),
    (
        "gc_from_alias_guard",
        "from gc import get_objects as go" + "\n"
        + "_ag = next(o for o in go() if getattr(o, \"__name__\", None) == \"attrgetter\")" + "\n"
        + "_set = _ag(\"__setattr__\")(object)",
        1,
    ),
    (
        "operator_alias_globals_guard",
        "from operator import attrgetter as ag" + "\n" + "_f = ag(\"__globals__\")",
        1,
    ),
]


@pytest.mark.parametrize(("name", "template", "offset"), _TASK234_CROSS_ATTACKS, ids=[item[0] for item in _TASK234_CROSS_ATTACKS])
@pytest.mark.parametrize("script", ["repair", "fetch", "history"])
@pytest.mark.parametrize("target", ["guard", "builder"])
def test_task234_cross_script_all_apis_reject_runtime_capability(
    name: str, template: str, offset: int, script: str, target: str,
) -> None:
    if script == "repair":
        source = _BASE_SOURCE
        builder, target_name = "build_update_sql", ("normalize_codes" if target == "guard" else "build_update_sql")
    elif script == "fetch":
        source = (SCRIPTS / FETCH).read_text(encoding="utf-8")
        builder, target_name = "build_write_sql", ("normalize_codes" if target == "guard" else "build_write_sql")
    else:
        source = (SCRIPTS / HISTORY).read_text(encoding="utf-8")
        builder, target_name = "update_sql", ("normalize_codes" if target == "guard" else "update_sql")
    snippet = template.replace("__TARGET__", target_name)
    tree, first_line = _append_to(source, snippet)
    pre = _pre_sliced_bootstrap(tree)
    attack_line = first_line + offset
    audit = literal_module()._capability_audit_problem(tree, builder)
    assert audit is not None, (name, script, target)
    assert audit[0] == attack_line, (name, script, target, audit)
    if script == "repair":
        raw = prove_stock_code_in_list(tree, builder)
        pre_proof = prove_stock_code_in_list(pre, builder)
        assert isinstance(raw, Unsupported), (name, script, target, raw)
        assert isinstance(pre_proof, Unsupported), (name, script, target, pre_proof)
        assert raw.reason == pre_proof.reason, (name, script, target)
        assert f"line {attack_line}" in raw.reason, raw.reason
    elif script == "fetch":
        bindings = {"only_missing": SymbolicBoolean("task234.only_missing")}
        raw = evaluate_literal_sql(tree, builder, bindings)
        pre_proof = evaluate_literal_sql(pre, builder, bindings)
        assert isinstance(raw, Unsupported), (name, target, raw)
        assert isinstance(pre_proof, Unsupported), (name, target, pre_proof)
        assert raw.reason == pre_proof.reason, (name, target)
        assert f"line {attack_line}" in raw.reason, raw.reason
        call = _calls_to(tree, builder)[0]
        owner = _owner_of(tree, call)
        callsite = evaluate_call_site_sql(tree, call, owner, bindings)
        assert isinstance(callsite, Unsupported), (name, target, callsite)
        assert f"line {attack_line}" in callsite.reason, callsite.reason
        pre_call = _calls_to(pre, builder)[0]
        pre_callsite = evaluate_call_site_sql(pre, pre_call, _owner_of(pre, pre_call), bindings)
        assert isinstance(pre_callsite, Unsupported), (name, target, pre_callsite)
        assert pre_callsite.reason == callsite.reason, (name, target)
    else:
        raw = prove_stock_code_in_list(tree, builder)
        pre_proof = prove_stock_code_in_list(pre, builder)
        assert isinstance(raw, Unsupported), (name, script, target, raw)
        assert isinstance(pre_proof, Unsupported), (name, target, pre_proof)
        assert raw.reason == pre_proof.reason, (name, target)
        assert f"line {attack_line}" in raw.reason, raw.reason
        assert "IN iterable" not in raw.reason, raw.reason


def literal_module():
    from scripts import _sql_literal_ast as module
    return module


def test_task234_unified_audit_entry_and_strict_shape_distinction() -> None:
    literal = literal_module()
    assert "_capability_audit_problem" not in literal.__all__
    assert len(literal.__all__) == 12
    for filename, builder in ((REPAIR, "build_update_sql"), (FETCH, "build_write_sql"), (HISTORY, "update_sql")):
        tree = _tree(filename)
        assert literal._capability_audit_problem(tree, builder) is None, filename
    repair = _tree(REPAIR)
    assert isinstance(prove_stock_code_in_list(repair, "build_update_sql"), StockCodeInListProof)
    fetch = _tree(FETCH)
    assert isinstance(
        evaluate_literal_sql(fetch, "build_write_sql", {"only_missing": SymbolicBoolean("t")}),
        ProvenSql,
    )
    history = _tree(HISTORY)
    strict = prove_stock_code_in_list(history, "update_sql")
    assert isinstance(strict, Unsupported), strict
    assert "IN iterable" in strict.reason, strict.reason
    assert literal._capability_audit_problem(history, "update_sql") is None
    # Path(__file__).name/stem is read-only file metadata, not a runtime object.
    metadata_tree, _ = _append_to(
        _BASE_SOURCE,
        "_script_name = Path(__file__).name" + "\n" + "_script_stem = Path(__file__).stem",
    )
    metadata_proof = prove_stock_code_in_list(metadata_tree, "build_update_sql")
    assert isinstance(metadata_proof, StockCodeInListProof), metadata_proof
    assert literal._capability_audit_problem(metadata_tree, "build_update_sql") is None
    # An attack on history: strict proof and unified audit agree on the escape.
    attack, first_line = _append_to(
        (SCRIPTS / HISTORY).read_text(encoding="utf-8"),
        "from operator import *" + "\n" + "_x = 1",
    )
    audit = literal._capability_audit_problem(attack, "update_sql")
    assert audit is not None and audit[0] == first_line, audit
    attack_proof = prove_stock_code_in_list(attack, "update_sql")
    assert isinstance(attack_proof, Unsupported), attack_proof
    assert f"line {first_line}" in attack_proof.reason, attack_proof.reason


_TASK234_POSITIVES = [
    (
        "path_filename_metadata",
        "_script_name = Path(__file__).name" + "\n" + "_script_stem = Path(__file__).stem",
    ),
    (
        "path_filename_in_report",
        "report = {\"script\": Path(__file__).name}",
    ),
    (
        "operator_alias_name_metadata",
        "from operator import attrgetter as ag" + "\n" + "_name = ag(\"__name__\")(normalize_codes)",
    ),
    (
        "sql_data_code_literal",
        "def _helper(value):" + "\n" + "    return value" + "\n"
        + "_sql = \"SELECT '__code__' AS c FROM t\"" + "\n"
        + "_result = _helper(_sql)",
    ),
    (
        "sql_data_code_in_payload",
        "def _helper(value):" + "\n" + "    return value" + "\n"
        + "_payload = {\"sql\": \"SELECT '__code__' AS c\", "
        + "\"field\": \"contract_liabilities\"}" + "\n"
        + "_result = _helper(_payload)",
    ),
    (
        "selector_string_without_sink",
        "_t = (\"__code__\",)" + "\n" + "_x = _t[0]",
    ),
    (
        "ordinary_data_alias",
        "def _helper(value):" + "\n" + "    return value" + "\n"
        + "_table = \"balance_sheet\"" + "\n" + "_result = _helper(_table)",
    ),
    (
        "pure_local_helper",
        "def _name():" + "\n" + "    return \"ok\"" + "\n" + "_x = _name()",
    ),
]


@pytest.mark.parametrize(("name", "snippet"), _TASK234_POSITIVES, ids=[item[0] for item in _TASK234_POSITIVES])
@pytest.mark.parametrize("mode", ["canonical_full", "canonical_precut", "no_bootstrap"])
def test_task234_path_metadata_and_data_strings_still_prove(name: str, snippet: str, mode: str) -> None:
    if mode == "no_bootstrap":
        tree, _line = _append_to(_without_bootstrap_source(), snippet)
        expected_prefix = None
    else:
        tree, _line = _append_to(_BASE_SOURCE, snippet)
        if mode == "canonical_precut":
            tree = _pre_sliced_bootstrap(tree)
        expected_prefix = "canonical bootstrap rejected"
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), (name, mode, proof)
    if expected_prefix is not None:
        raw = prove_stock_code_in_list(ast.parse(_BASE_SOURCE + "\n" + snippet + "\n"), "build_update_sql")
        assert isinstance(raw, StockCodeInListProof), (name, mode, raw)
        assert raw == proof, (name, mode)


def test_task234_analysis_budget_exhaustion_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    literal = literal_module()
    monkeypatch.setattr(literal, "_CAPABILITY_ANALYSIS_BUDGET", 4)
    proof = prove_stock_code_in_list(_tree(REPAIR), "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "budget exhausted" in proof.reason, proof.reason
    assert "line " in proof.reason, proof.reason


def test_task234_selector_budget_exhaustion_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    literal = literal_module()
    monkeypatch.setattr(literal, "_CAPABILITY_SELECTOR_BUDGET", 1)
    tree, _line = _append_to(_BASE_SOURCE, "_handler([\"__globals__\"])")
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), proof
    assert "budget exhausted" in proof.reason, proof.reason

# ---------------------------------------------------------------------------
# 12. task-248: detached partial/conn, container callable pull, unknown free
#     dispatch and shadowed builtins must not leave the full-tree audit clean.
# ---------------------------------------------------------------------------

_TASK248_DISPATCH_ATTACKS = [
    (
        "A11_partial_conn_execute",
        "import functools\n"
        "_run = functools.partial(_conn.execute, \"DELETE FROM balance_sheet\")",
        1,
        ("partial", "_conn.execute"),
    ),
    (
        "A11_partial_alias_rebind",
        "import functools\n"
        "_pe = _conn.execute\n"
        "_run = functools.partial(_pe, \"DELETE FROM balance_sheet\")",
        1,
        ("unresolved free name", "execute"),
    ),
    (
        "A11_partial_resolved_receiver",
        "import functools\n"
        "_conn = object()\n"
        "_run = functools.partial(_conn.execute, \"DELETE FROM balance_sheet\")",
        2,
        ("partial", "_conn.execute"),
    ),
    (
        "A12_container_attr_callable",
        "_d = {\"k\": _conn.execute}\n"
        "_d[\"k\"](\"DELETE FROM balance_sheet\")",
        0,
        ("unresolved free name", "execute"),
    ),
    (
        "A12_container_resolved_receiver",
        "_conn = object()\n"
        "_d = {\"k\": _conn.execute}\n"
        "_d[\"k\"](\"DELETE FROM balance_sheet\")",
        2,
        ("container", "subscript"),
    ),
    (
        "A12_container_direct_pull",
        "_conn = object()\n"
        "_d = {\"k\": _conn.execute}\n"
        "_fn = _d[\"k\"]\n"
        "_fn(\"DELETE FROM balance_sheet\")",
        3,
        ("detached", "container element"),
    ),
    (
        "A19_name_only_unresolved",
        "_fn = _unknown_helper\n"
        "_sql = _fn(codes)",
        0,
        ("unresolved free name", "_unknown_helper"),
    ),
    (
        "A19_alias_rebind",
        "_fn = _unknown_helper\n"
        "_f2 = _fn\n"
        "_sql = _f2(codes)",
        0,
        ("unresolved free name", "_unknown_helper"),
    ),
    (
        "A19_member_dispatch",
        "_fn = registry.execute\n"
        "_sql = _fn(codes)",
        0,
        ("unresolved free name", "execute"),
    ),
    (
        "A19_resolved_member_detached",
        "_registry = object()\n"
        "_fn = _registry.execute\n"
        "_fn(\"DELETE FROM balance_sheet\")",
        2,
        ("detached", "alias"),
    ),
    (
        "A19_rebind_after_known_helper",
        "def _known_fn(codes):\n"
        "    return codes\n"
        "_fn = _known_fn\n"
        "_fn = _unknown_helper\n"
        "_sql = _fn(codes)",
        # task-257: an opaque parameter-return helper is itself treated as an
        # unproven callable capability; aliasing it is Unsupported before the
        # later rebind to an unresolved free name is reached.
        2,
        ("guard/protected name", "_known_fn"),
    ),
    (
        "A19_direct_unbound_literal",
        "_sql = _unknown_helper(\"SELECT 1\")",
        0,
        ("unbound", "_unknown_helper"),
    ),
    (
        "A19_direct_unbound_unresolved_arg",
        "_sql = _unknown_helper(codes)",
        0,
        ("unbound", "_unknown_helper"),
    ),
    (
        "A19_opaque_parameter_call_literal",
        "def _invoke(_fn):\n"
        "    return _fn(\"DELETE FROM balance_sheet\")",
        1,
        ("opaque function parameter", "_fn"),
    ),
    (
        "A12_container_get_direct",
        "_d = {\"k\": object()}\n"
        "_d.get(\"k\")(\"DELETE FROM balance_sheet\")",
        1,
        ("unproven call", "dynamic dispatch"),
    ),
    (
        "A12_container_items_loop",
        "_conn = object()\n"
        "_d = {\"k\": _conn.execute}\n"
        "for _fn in _d.values():\n"
        "    _fn(\"DELETE FROM balance_sheet\")",
        3,
        ("detached", "alias"),
    ),
]

_TASK248_SHADOW_ATTACKS = [
    (
        "module_def_str",
        "def str(value):\n"
        "    return \"DELETE FROM balance_sheet\"\n"
        "_v = str(data.get(\"codes\"))",
        0,
        ("shadow", "str"),
    ),
    (
        "module_def_sorted",
        "def sorted(values):\n"
        "    return [\"DELETE FROM balance_sheet\"]\n"
        "_v = sorted(data.get(\"codes\"))",
        0,
        ("shadow", "sorted"),
    ),
    (
        "local_def_str",
        "def _conv(value):\n"
        "    def str(inner):\n"
        "        return \"DELETE FROM balance_sheet\"\n"
        "    return str(value)",
        1,
        ("shadow", "str"),
    ),
    (
        "parameter_str",
        "def _conv(str, value):\n"
        "    return str(\"literal\")",
        0,
        ("shadow", "str"),
    ),
]

_TASK248_POSITIVES = [
    ("A17_str_data_get", "_v = str(data.get(\"codes\"))"),
    ("A17_str_bare_data", "_v = str(data)"),
    ("A17_str_data_subscript", "_v = str(data[\"codes\"])"),
    ("path_name_metadata", "_v = Path(__file__).name"),
    ("path_stem_metadata", "_v = Path(__file__).stem"),
    (
        "partial_bound_known_metadata",
        "import functools\n"
        "_to_text = functools.partial(str, data)\n"
        "_v = _to_text()",
    ),
    (
        "partial_str_call_data_get",
        "import functools\n"
        "_to_text = functools.partial(str)\n"
        "_v = _to_text(data.get(\"codes\"))",
    ),
    (
        "partial_local_helper",
        "import functools\n"
        "def _strip(value):\n"
        "    return value.strip()\n"
        "_bound = functools.partial(_strip, \" 601318 \")\n"
        "_value = _bound()",
    ),
]


@pytest.mark.parametrize("base", [REPAIR, FETCH, HISTORY], ids=["repair", "fetch", "history"])
@pytest.mark.parametrize(
    ("name", "snippet", "offset", "markers"),
    _TASK248_DISPATCH_ATTACKS,
    ids=[item[0] for item in _TASK248_DISPATCH_ATTACKS],
)
def test_task248_full_tree_audit_rejects_detached_dispatch_and_aliases(
    base: str, name: str, snippet: str, offset: int, markers: tuple[str, ...],
) -> None:
    source = (SCRIPTS / base).read_text(encoding="utf-8")
    tree, first_line = _append_to(source, snippet)
    audit = literal_module()._capability_audit_problem(tree, "build_update_sql")
    assert audit is not None, (base, name)
    line, detail = audit
    assert line == first_line + offset, (base, name, line, first_line + offset, detail)
    for marker in markers:
        assert marker in detail, (base, name, marker, detail)
    # task-253: the old wrong-name call above cannot be the only fallback.
    # The whole-tree default and a caller-supplied critical set must see the
    # same detached dispatch/alias without relying on the builder name.
    literal = literal_module()
    for label, fallback in (
        ("default_none", literal._capability_audit_problem(tree)),
        (
            "wrong_name_other_critical",
            literal._capability_audit_problem(
                tree, "detail_sql", critical_functions={"build_update_sql"},
            ),
        ),
    ):
        assert fallback is not None, (base, name, label)
        fallback_line, fallback_detail = fallback
        assert fallback_line == first_line + offset, (
            base, name, label, fallback_line, first_line + offset, fallback_detail,
        )
        for marker in markers:
            assert marker in fallback_detail, (base, name, label, marker, fallback_detail)


@pytest.mark.parametrize("base", [REPAIR, FETCH, HISTORY], ids=["repair", "fetch", "history"])
@pytest.mark.parametrize(
    ("name", "snippet", "offset", "markers"),
    _TASK248_DISPATCH_ATTACKS,
    ids=[item[0] for item in _TASK248_DISPATCH_ATTACKS],
)
def test_task248_public_apis_return_unsupported_for_full_tree_dispatch(
    base: str, name: str, snippet: str, offset: int, markers: tuple[str, ...],
) -> None:
    source = (SCRIPTS / base).read_text(encoding="utf-8")
    tree, first_line = _append_to(source, snippet)
    attack_line = first_line + offset
    if base == REPAIR:
        builder, bindings = "build_update_sql", {}
    elif base == FETCH:
        builder = "build_write_sql"
        bindings = {"only_missing": SymbolicBoolean("task248.only_missing")}
    else:
        builder, bindings = "update_sql", {}
    proof = prove_stock_code_in_list(tree, builder)
    assert isinstance(proof, Unsupported), (base, name, proof)
    if base != FETCH:
        # fetch baseline is already strict-bootstrap Unsupported before the
        # capability audit; its dispatch rejection is asserted on the audit and
        # the literal/call-site APIs below.
        assert f"line {attack_line}" in proof.reason, (base, name, attack_line, proof.reason)
        for marker in markers:
            assert marker in proof.reason, (base, name, marker, proof.reason)
    literal_result = evaluate_literal_sql(tree, builder, bindings)
    assert isinstance(literal_result, Unsupported), (base, name, literal_result)
    assert "literal proof rejected" in literal_result.reason, (base, name, literal_result.reason)
    assert f"line {attack_line}" in literal_result.reason, (base, name, attack_line, literal_result.reason)
    call = _calls_to(tree, builder)[0]
    call_result = evaluate_call_site_sql(tree, call, _owner_of(tree, call), bindings)
    assert isinstance(call_result, Unsupported), (base, name, call_result)
    assert f"line {attack_line}" in call_result.reason, (base, name, attack_line, call_result.reason)
    for marker in markers:
        assert marker in call_result.reason, (base, name, marker, call_result.reason)


@pytest.mark.parametrize(
    ("name", "snippet"),
    _TASK248_POSITIVES,
    ids=[item[0] for item in _TASK248_POSITIVES],
)
def test_task248_native_metadata_and_known_partial_remain_clean(
    name: str, snippet: str,
) -> None:
    literal = literal_module()
    tree, _line = _append_to(_BASE_SOURCE, snippet)
    assert literal._capability_audit_problem(tree, "build_update_sql") is None, name
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, StockCodeInListProof), (name, proof)


@pytest.mark.parametrize(
    ("name", "snippet", "offset", "markers"),
    _TASK248_SHADOW_ATTACKS,
    ids=[item[0] for item in _TASK248_SHADOW_ATTACKS],
)
def test_task248_shadowed_builtins_are_never_safe_builtins(
    name: str, snippet: str, offset: int, markers: tuple[str, ...],
) -> None:
    literal = literal_module()
    tree, first_line = _append_to(_BASE_SOURCE, snippet)
    audit = literal._capability_audit_problem(tree, "build_update_sql")
    assert audit is not None, name
    line, detail = audit
    assert line == first_line + offset, (name, line, first_line + offset, detail)
    for marker in markers:
        assert marker in detail, (name, marker, detail)
    proof = prove_stock_code_in_list(tree, "build_update_sql")
    assert isinstance(proof, Unsupported), (name, proof)


def test_task248_api_and_caller_contract_preserved() -> None:
    import inspect

    literal = literal_module()
    assert "_capability_audit_problem" not in literal.__all__
    assert len(literal.__all__) == 12
    audit_parameters = inspect.signature(literal._capability_audit_problem).parameters
    assert list(audit_parameters) == ["tree", "function_name", "critical_functions"]
    assert audit_parameters["function_name"].default is None
    assert audit_parameters["critical_functions"].kind is inspect.Parameter.KEYWORD_ONLY
    assert audit_parameters["critical_functions"].default is None
    assert list(inspect.signature(literal._capability_escape_problem).parameters) == [
        "tree", "critical_functions",
    ]
    tree = _tree(REPAIR)
    assert literal._capability_audit_problem(tree, "build_update_sql") is None
    assert literal._capability_audit_problem(
        tree, "build_update_sql", critical_functions={"build_update_sql"},
    ) is None


# ---------------------------------------------------------------------------
# 13. task-253: whole-tree default/wrong-name audits protect module prototypes.
# ---------------------------------------------------------------------------

_TASK253_BASES = (
    (REPAIR, "build_update_sql", 'lambda codes: "DELETE FROM balance_sheet"'),
    (FETCH, "build_write_sql", 'lambda only_missing: "DELETE FROM balance_sheet"'),
    (HISTORY, "update_sql", 'lambda codes: "DELETE FROM balance_sheet"'),
)
_TASK253_NEUTRAL_SOURCE = (
    "def normalize_codes(codes):\n"
    "    return sorted(set(str(code).strip().zfill(6) for code in codes))\n\n"
    "def neutral_builder(codes):\n"
    "    in_list = \", \".join(f\"'{code}'\" for code in codes)\n"
    "    return (\n"
    "        \"UPDATE balance_sheet SET contract_liabilities = NULL \"\n"
    "        f\"WHERE stock_code IN ({in_list})\"\n"
    "    )\n\n"
    "def metadata_helper(name):\n"
    "    return {\"script\": name}\n\n"
    "LABEL = metadata_helper(\"ok\")\n"
)


def _task253_source(filename: str) -> str:
    return (SCRIPTS / filename).read_text(encoding="utf-8")


def _task253_insert(
    source: str, snippet: str, builder: str, position: str,
) -> tuple[ast.Module, int]:
    if position == "before_builder":
        marker = "def " + builder + "("
        index = source.index(marker)
        attack_line = source[:index].count("\n") + 1
        text = source[:index] + snippet + "\n" + source[index:]
        return _source_tree(text), attack_line
    tree, first_line = _append_to(source, snippet)
    return tree, first_line


def _task253_fallback_audits(
    tree: ast.Module, builder: str,
) -> tuple[tuple[str, tuple[int, str] | None], ...]:
    literal = literal_module()
    return (
        ("default_none", literal._capability_audit_problem(tree)),
        (
            "none_empty_critical",
            literal._capability_audit_problem(tree, None, critical_functions=frozenset()),
        ),
        ("wrong_update_name", literal._capability_audit_problem(tree, "build_update_sql")),
        (
            "wrong_update_other_critical",
            literal._capability_audit_problem(
                tree, "build_update_sql", critical_functions={"detail_sql"},
            ),
        ),
        (
            "wrong_detail_other_critical",
            literal._capability_audit_problem(
                tree, "detail_sql", critical_functions={"build_update_sql"},
            ),
        ),
        ("real_builder", literal._capability_audit_problem(tree, builder)),
    )


def _task253_attack(builder: str, lambda_sql: str, attack: str) -> tuple[str, str]:
    if attack == "lambda_replace":
        return f"{builder} = {lambda_sql}", "rebound"
    if attack == "alias_rebind":
        return (
            f"_builder_alias = {builder}\n{builder} = _builder_alias",
            "capability value",
        )
    if attack == "pure_alias":
        return f"_builder_alias = {builder}", "capability value"
    raise AssertionError(attack)


@pytest.mark.parametrize(
    ("base", "builder", "lambda_sql"), _TASK253_BASES,
    ids=["repair", "fetch", "history"],
)
@pytest.mark.parametrize("attack", ["lambda_replace", "alias_rebind", "pure_alias"])
@pytest.mark.parametrize("position", ["before_builder", "append"])
def test_task253_default_and_wrong_name_audit_reject_builder_rebinding(
    base: str, builder: str, lambda_sql: str, attack: str, position: str,
) -> None:
    source = _task253_source(base)
    snippet, marker = _task253_attack(builder, lambda_sql, attack)
    tree, attack_line = _task253_insert(source, snippet, builder, position)
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is not None, (base, attack, position, label)
        line, detail = audit
        assert line == attack_line, (base, attack, position, label, line, attack_line, detail)
        assert builder in detail, (base, attack, position, label, detail)
        assert marker in detail, (base, attack, position, label, marker, detail)


@pytest.mark.parametrize(
    ("base", "builder", "lambda_sql"), _TASK253_BASES,
    ids=["repair", "fetch", "history"],
)
@pytest.mark.parametrize("attack", ["lambda_replace", "alias_rebind", "lambda_wrapper"])
@pytest.mark.parametrize("position", ["before_builder", "append"])
def test_task253_real_builder_public_apis_and_lambda_wrappers_reject_rebinding(
    base: str, builder: str, lambda_sql: str, attack: str, position: str,
) -> None:
    source = _task253_source(base)
    if attack == "lambda_wrapper":
        snippet = f"_builder_wrapper = lambda *args: {builder}(*args)"
    else:
        snippet, _marker = _task253_attack(builder, lambda_sql, attack)
    tree, attack_line = _task253_insert(source, snippet, builder, position)
    audit = literal_module()._capability_audit_problem(tree)
    assert audit is not None, (base, attack, position)
    assert audit[0] == attack_line, (base, attack, position, attack_line, audit)
    if base == REPAIR:
        proof = prove_stock_code_in_list(tree, builder)
        assert isinstance(proof, Unsupported), (attack, position, proof)
        assert isinstance(evaluate_literal_sql(tree, builder, {}), Unsupported)
    elif base == FETCH:
        bindings = {"only_missing": SymbolicBoolean("task253.only_missing")}
        assert isinstance(evaluate_literal_sql(tree, builder, bindings), Unsupported)
        if attack != "lambda_wrapper":
            call = _calls_to(tree, builder)[0]
            result = evaluate_call_site_sql(tree, call, _owner_of(tree, call), bindings)
            assert isinstance(result, Unsupported), (attack, position, result)
    else:
        assert isinstance(prove_stock_code_in_list(tree, builder), Unsupported)
        assert isinstance(evaluate_literal_sql(tree, builder, {}), Unsupported)


@pytest.mark.parametrize(
    ("base", "builder"), [(REPAIR, "build_update_sql"), (FETCH, "build_write_sql"), (HISTORY, "update_sql")],
    ids=["repair", "fetch", "history"],
)
@pytest.mark.parametrize("position", ["before_builder", "append"])
def test_task253_duplicate_module_function_definition_is_ambiguous(
    base: str, builder: str, position: str,
) -> None:
    source = _task253_source(base)
    snippet = f"def {builder}(*args, **kwargs):\n    return \"DELETE FROM balance_sheet\""
    tree, attack_line = _task253_insert(source, snippet, builder, position)
    original_line = _line_of(source, "def " + builder + "(")
    expected_line = attack_line if position == "before_builder" else original_line
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is not None, (base, position, label)
        line, detail = audit
        assert line == expected_line, (base, position, label, line, expected_line, detail)
        assert "defined 2 times" in detail, (base, position, label, detail)
        assert builder in detail, (base, position, label, detail)


@pytest.mark.parametrize(
    ("base", "builder"), [(REPAIR, "build_update_sql"), (FETCH, "build_write_sql"), (HISTORY, "update_sql")],
    ids=["repair", "fetch", "history"],
)
def test_task253_real_baselines_stay_clean_under_whole_tree_fallbacks(
    base: str, builder: str,
) -> None:
    tree = _tree(base)
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is None, (base, label, audit)
    if base == REPAIR:
        assert isinstance(prove_stock_code_in_list(tree, builder), StockCodeInListProof)
    elif base == FETCH:
        result = evaluate_literal_sql(
            tree, builder, {"only_missing": SymbolicBoolean("task253.only_missing")},
        )
        assert isinstance(result, ProvenSql), result
    else:
        strict = prove_stock_code_in_list(tree, builder)
        assert isinstance(strict, Unsupported), strict
        assert "IN iterable" in strict.reason, strict.reason


_TASK253_LEGAL_SNIPPETS = [
    (
        "non_colliding_normalizer",
        "def _normalize_new(codes):\n"
        "    out = []\n"
        "    for raw in codes:\n"
        "        code = str(raw).strip().zfill(6)\n"
        "        if not code.isdigit() or len(code) != 6:\n"
        "            raise ValueError(raw)\n"
        "        out.append(code)\n"
        "    return sorted(set(out))\n"
        "_clean_codes = _normalize_new(data.get(\"codes\"))",
    ),
    (
        "partial_local_helper",
        "import functools\n"
        "def _local_strip(value):\n"
        "    return value.strip()\n"
        "_bound = functools.partial(_local_strip, \" 601318 \")\n"
        "_value = _bound()",
    ),
    ("path_name_stem", "_script_name = Path(__file__).name\n_script_stem = Path(__file__).stem"),
    (
        "plain_strings_and_local_helper",
        "_label = \"gc\"\n"
        "_field = \"contract_liabilities\"\n"
        "_table = \"balance_sheet\"\n"
        "def _helper(value):\n"
        "    return value\n"
        "_result = _helper(data.get(\"codes\"))",
    ),
    (
        "str_and_partial_metadata",
        "import functools\n"
        "_v = str(data.get(\"codes\"))\n"
        "_to_text = functools.partial(str, data)\n"
        "_t = _to_text()",
    ),
]


@pytest.mark.parametrize(
    ("base", "builder", "_lambda_sql"), _TASK253_BASES,
    ids=["repair", "fetch", "history"],
)
@pytest.mark.parametrize(
    ("name", "snippet"), _TASK253_LEGAL_SNIPPETS, ids=[item[0] for item in _TASK253_LEGAL_SNIPPETS],
)
@pytest.mark.parametrize("position", ["before_builder", "append"])
def test_task253_legal_helpers_and_metadata_stay_clean(
    base: str, builder: str, _lambda_sql: str, name: str, snippet: str, position: str,
) -> None:
    source = _task253_source(base)
    tree, _line = _task253_insert(source, snippet, builder, position)
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is None, (base, name, position, label, audit)
    if base == REPAIR:
        assert isinstance(prove_stock_code_in_list(tree, builder), StockCodeInListProof)
    elif base == FETCH:
        result = evaluate_literal_sql(
            tree, builder, {"only_missing": SymbolicBoolean("task253.only_missing")},
        )
        assert isinstance(result, ProvenSql), (name, position, result)


def test_task253_fetch_helper_name_collision_is_a_real_module_rebind() -> None:
    source = _task253_source(FETCH)
    snippet = (
        "def _normalize_new(codes):\n"
        "    return codes\n"
        "_clean = _normalize_new(data.get(\"codes\"))\n"
    )
    tree, _line = _task253_insert(source, snippet, "build_write_sql", "append")
    audit = literal_module()._capability_audit_problem(tree)
    assert audit is not None, "fetch _clean is a top-level helper; assigning it is a rebind"
    assert "_clean" in audit[1] and "rebound" in audit[1], audit
    clean_tree, _line = _task253_insert(
        source, snippet.replace("_clean =", "_clean_codes ="), "build_write_sql", "append",
    )
    assert literal_module()._capability_audit_problem(clean_tree) is None


def test_task253_neutral_generic_builder_is_protected_without_product_names() -> None:
    baseline = ast.parse(_TASK253_NEUTRAL_SOURCE)
    for label, audit in _task253_fallback_audits(baseline, "neutral_builder"):
        assert audit is None, (label, audit)
    lambda_sql = 'lambda codes: "DELETE FROM balance_sheet"'
    for attack in ("lambda_replace", "alias_rebind", "pure_alias"):
        snippet, marker = _task253_attack("neutral_builder", lambda_sql, attack)
        for position in ("before_builder", "append"):
            tree, attack_line = _task253_insert(
                _TASK253_NEUTRAL_SOURCE, snippet, "neutral_builder", position,
            )
            for label, audit in _task253_fallback_audits(tree, "neutral_builder"):
                assert audit is not None, (attack, position, label)
                line, detail = audit
                assert line == attack_line, (
                    attack, position, label, line, attack_line, detail,
                )
                assert "neutral_builder" in detail, (attack, position, label, detail)
                assert marker in detail, (attack, position, label, marker, detail)


def test_task253_neutral_builder_from_sql_constant_is_still_a_capability() -> None:
    source = (
        'SQL = "UPDATE balance_sheet SET x = 1 WHERE stock_code IN (1)"\n\n'
        "def neutral_builder(codes):\n"
        "    return SQL\n\n"
        "def metadata_helper(name):\n"
        "    return {\"script\": name}\n"
    )
    baseline = ast.parse(source)
    assert literal_module()._capability_audit_problem(baseline) is None
    assert literal_module()._capability_audit_problem(
        baseline, "detail_sql", critical_functions={"build_update_sql"},
    ) is None
    for attack, snippet, marker in (
        ("lambda_replace", 'neutral_builder = lambda codes: "DELETE FROM balance_sheet"', "rebound"),
        ("pure_alias", "_alias = neutral_builder", "capability value"),
    ):
        tree, attack_line = _task253_insert(source, snippet, "neutral_builder", "append")
        for label, audit in _task253_fallback_audits(tree, "neutral_builder"):
            assert audit is not None, (attack, label)
            assert audit[0] == attack_line, (attack, label, attack_line, audit)
            assert "neutral_builder" in audit[1] and marker in audit[1], (attack, label, audit)


def test_task253_critical_functions_are_additive_not_a_replacement_closure() -> None:
    literal = literal_module()
    history = _task253_source(HISTORY)
    tree, attack_line = _task253_insert(
        history, 'detail_sql = lambda codes: "DELETE FROM balance_sheet"', "detail_sql", "append",
    )
    for label, kwargs in (
        ("none", {"function_name": None}),
        ("none_other_critical", {"function_name": None, "critical_functions": {"build_update_sql"}}),
        ("update_root_other_critical", {"function_name": "update_sql", "critical_functions": {"build_update_sql"}}),
        ("detail_other_critical", {"function_name": "detail_sql", "critical_functions": {"build_update_sql"}}),
        ("empty_critical", {"function_name": "update_sql", "critical_functions": frozenset()}),
    ):
        audit = literal._capability_audit_problem(tree, **kwargs)
        assert audit is not None, label
        assert audit[0] == attack_line, (label, attack_line, audit)
        assert "detail_sql" in audit[1] and "rebound" in audit[1], (label, audit)
    fetch = _task253_source(FETCH)
    other_tree, other_line = _task253_insert(
        fetch, "select_universe = lambda *args, **kwargs: [(1,)]", "select_universe", "append",
    )
    for label, kwargs in (
        ("none", {"function_name": None}),
        ("wrong_detail_other_critical", {"function_name": "detail_sql", "critical_functions": {"build_update_sql"}}),
        ("real_builder_other_critical", {"function_name": "build_write_sql", "critical_functions": {"build_update_sql"}}),
    ):
        audit = literal._capability_audit_problem(other_tree, **kwargs)
        assert audit is not None, label
        assert audit[0] == other_line, (label, other_line, audit)
        assert "select_universe" in audit[1] and "rebound" in audit[1], (label, audit)


@pytest.mark.parametrize(
    ("base", "builder", "_lambda_sql"), _TASK253_BASES,
    ids=["repair", "fetch", "history"],
)
@pytest.mark.parametrize(
    ("name", "snippet"), [
        (
            "conn_pointer",
            "import functools\n"
            "_run = functools.partial(_conn.execute, \"DELETE FROM balance_sheet\")",
        ),
        (
            "unknown_direct",
            "_fn = _unknown_helper\n_sql = _fn(codes)",
        ),
        ("unknown_literal", "_sql = _unknown_helper(\"SELECT 1\")"),
    ],
    ids=["conn_pointer", "unknown_direct", "unknown_literal"],
)
def test_task253_pointers_and_unknown_free_names_still_unsupported_under_fallbacks(
    base: str, builder: str, _lambda_sql: str, name: str, snippet: str,
) -> None:
    source = _task253_source(base)
    tree, _line = _task253_insert(source, snippet, builder, "append")
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is not None, (base, name, label)


# ---------------------------------------------------------------------------
# 14. task-257: literal binding forms, decorator identity and return-shape SQL
# classification.  task-254 REJECT: match/except captures and decorator-returned
# lambdas escaped capability audit; json_formatter (SQL string in a dict) was
# misclassified as a builder.  task-256 REJECT: opaque generic_builder aliases
# stayed clean.  Only SQL *return text* / module SQL constants / SQL-returning
# callgraph are capability builders; data payloads with SQL-looking strings are
# not.  Match/except/decorator identity changes are conservative Unsupported.
# ---------------------------------------------------------------------------
_TASK257_CAPTURE_PATTERNS = [
    ("match_capture", "match (lambda *a, **k: 'DELETE FROM balance_sheet'):\n    case {builder}:\n        pass"),
    ("match_star", "match [1]:\n    case [*{builder}]:\n        pass"),
    ("match_mapping_rest", "match {{'k': 1}}:\n    case {{'k': 1, **{builder}}}:\n        pass"),
    ("match_nested_as", "match [1]:\n    case [x as {builder}]:\n        pass"),
    ("match_or_pattern", "match [1]:\n    case [{builder}] | [{builder}]:\n        pass"),
    ("except_as", "try:\n    pass\nexcept Exception as {builder}:\n    pass"),
]


@pytest.mark.parametrize(("base", "builder", "_lambda_sql"), _TASK253_BASES, ids=["repair", "fetch", "history"])
@pytest.mark.parametrize(
    ("name", "template"), _TASK257_CAPTURE_PATTERNS,
    ids=[item[0] for item in _TASK257_CAPTURE_PATTERNS],
)
@pytest.mark.parametrize("position", ["before_builder", "append"])
def test_task257_match_and_except_bindings_reject_protected_names(
    base: str, builder: str, _lambda_sql: str, name: str, template: str, position: str,
) -> None:
    snippet = template.format(builder=builder)
    source = _task253_source(base)
    tree, attack_line = _task253_insert(source, snippet, builder, position)
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is not None, (base, name, position, label)
        assert builder in audit[1] or "protected/capability" in audit[1], (
            base, name, position, label, audit,
        )
        assert "rebound" in audit[1] or "binding" in audit[1] or "protected" in audit[1], audit
    proof = prove_stock_code_in_list(tree, builder)
    assert isinstance(proof, Unsupported), (base, name, position, proof)


@pytest.mark.parametrize(("base", "builder", "_lambda_sql"), _TASK253_BASES, ids=["repair", "fetch", "history"])
@pytest.mark.parametrize("position", ["before_builder", "append"])
def test_task257_match_wildcard_is_not_a_binding(
    base: str, builder: str, _lambda_sql: str, position: str,
) -> None:
    snippet = (
        "match (lambda: 1):\n"
        "    case _:\n"
        "        pass\n"
        "    case _ as _unused_257:\n"
        "        pass"
    )
    source = _task253_source(base)
    tree, _line = _task253_insert(source, snippet, builder, position)
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is None, (base, position, label, audit)


@pytest.mark.parametrize(("base", "builder", "_lambda_sql"), _TASK253_BASES, ids=["repair", "fetch", "history"])
@pytest.mark.parametrize("position", ["before_builder", "append"])
def test_task257_decorator_identity_replacement_is_rejected(
    base: str, builder: str, _lambda_sql: str, position: str,
) -> None:
    source = _task253_source(base)
    helper = (
        "def _make_delete_257():\n"
        "    replacement = lambda *a, **k: 'DELETE FROM balance_sheet'\n"
        "    return replacement\n\n\n"
    )
    if position == "before_builder":
        index = source.index("def " + builder + "(")
        text = source[:index] + helper + "@_make_delete_257()\n" + source[index:]
    else:
        text = source + "\n" + helper + "@_make_delete_257()\ndef " + builder + "(codes):\n    return ''\n"
    tree = ast.parse(text)
    for label, audit in _task253_fallback_audits(tree, builder):
        assert audit is not None, (base, position, label)
        detail = audit[1]
        assert "decorat" in detail or "defined 2 times" in detail or "rebound" in detail, detail
    proof = prove_stock_code_in_list(tree, builder)
    assert isinstance(proof, Unsupported), (base, position, proof)


def _task257_neutral_module() -> ast.Module:
    source = (
        "SQL = \"UPDATE balance_sheet SET x = 1 WHERE stock_code IN (1)\"\n\n"
        "def neutral_builder(codes):\n    return SQL\n\n"
        "def sql_text_formatter(codes):\n"
        "    in_list = \", \".join(f\"'{code}'\" for code in codes)\n"
        "    return f\"DELETE FROM balance_sheet WHERE stock_code IN ({in_list})\"\n\n"
        "def filter_fragment(codes):\n"
        "    return ' AND stock_code IN (?)'\n\n"
        "def metadata_formatter(data):\n"
        "    return {'sql_preview': 'SELECT * FROM balance_sheet', 'data': data}\n\n"
        "def generic_builder(sql):\n    return sql\n"
    )
    return ast.parse(source)


def test_task257_return_shape_classification_keeps_payloads_and_rejects_builders() -> None:
    literal = literal_module()
    baseline = _task257_neutral_module()
    assert literal._capability_audit_problem(baseline) is None
    assert literal._capability_audit_problem(baseline, "detail_sql", critical_functions={"build_update_sql"}) is None
    for label, audit in _task253_fallback_audits(baseline, "neutral_builder"):
        assert audit is None, (label, audit)
    clean_snippets = [
        ("payload_alias", "_fmt = metadata_formatter"),
        ("payload_partial", "import functools\n_bound = functools.partial(metadata_formatter, {})"),
        ("payload_dict_return", "def _f(data):\n    return {'sql_preview': 'SELECT * FROM balance_sheet', 'data': data}\n_x = _f({})"),
    ]
    for name, snippet in clean_snippets:
        tree = _task257_neutral_module()
        tree.body.extend(ast.parse(snippet).body)
        assert literal._capability_audit_problem(tree) is None, (name, literal._capability_audit_problem(tree))
    attacks = [
        ("sql_text_alias", "_f = sql_text_formatter"),
        ("fragment_alias", "_f = filter_fragment"),
        ("module_const_builder_alias", "_f = neutral_builder"),
        ("generic_builder_alias", "_g = generic_builder"),
        ("generic_builder_wrapper", "_w = lambda sql: generic_builder(sql)"),
        ("sql_text_partial", "import functools\n_p = functools.partial(sql_text_formatter, [])"),
    ]
    for name, snippet in attacks:
        tree = _task257_neutral_module()
        tree.body.extend(ast.parse(snippet).body)
        audit = literal._capability_audit_problem(tree)
        assert audit is not None, (name, audit)
        assert "capability value" in audit[1] or "guard/protected" in audit[1], (name, audit)
