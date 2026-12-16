"""Bounded literal-SQL proof helpers for the maintenance SQL scanner.

Pure ``ast``; standard library only. This module is deliberately **not** a
Python interpreter: it enumerates the exact finite set of SQL strings a small
family of builder functions can return, or it reports ``Unsupported``. It never
truncates a combination set, never picks a "safe" branch, never coerces an
unknown value (no ``int``/``str`` wildguard), and never executes code.

Scanner integration points
==========================

``evaluate_literal_sql``
    Enumerate every SQL string a top-level builder function can return, given
    *call-site owned* argument bindings. Only literals, f-strings, additive
    concatenation, ``sep.join(...)`` over provably literal ordered collections,
    single-assignment locals, module constants, ``IfExp`` (all outcomes kept)
    and same-module helper calls are followed. Call arguments of a nested
    helper are evaluated in the **caller** scope (the call-site owner), then
    bound to the callee parameters; the callee body is never used to resolve a
    caller variable. Total combinations are capped at ``MAX_COMBINATIONS``; an
    over-budget expansion is ``Unsupported``, never a truncated "complete" set.

``parse_insert_target``
    Resolve the real ``INSERT`` target of a proven SQL string. ``INSERT ... ON
    CONFLICT ... DO UPDATE SET`` returns the ``INSERT INTO`` table and never a
    table seen after ``DO UPDATE SET``. Strings, comments and quoted
    identifiers are lexed out; unknown clauses, non-``main`` schemas, mixed
    column lists and multi-statement SQL are ``Unsupported``. The scanner must
    still prove authorization (yes/lock/dominating guards) separately: this
    module only names the write target.

``prove_stock_code_in_list``
    Structural proof that an ``AND ... IN (...)`` narrowing suffix is built
    from a validator body that guarantees 6-character digit strings, with the
    original caller parameter passed through unchanged. Only the clause
    *shape* is proven: no concrete stock code is invented or guaranteed, and a
    helper that merely *looks like* ``normalize``/``normalize_codes`` without a
    proven body is refused.

``Unsupported`` is a refusal to claim anything. It is never a verdict that the
SQL is safe, and it must not be converted into a permission.
"""

from __future__ import annotations

import ast
import builtins as _py_builtins
import contextlib
import re
from collections.abc import Mapping
from dataclasses import dataclass

from scripts._sql_ast_bindings import BindingEvent, BindingInventory

__all__ = [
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

#: Hard cap on any intermediate combination set. Over budget means Unsupported.
MAX_COMBINATIONS = 64
_MAX_DEPTH = 12


@dataclass(frozen=True)
class Unsupported:
    """The proof cannot be made; callers must stay conservative."""

    reason: str


@dataclass(frozen=True)
class ProvenSql:
    """Complete set of SQL strings the builder can return (no truncation)."""

    candidates: tuple[str, ...]
    conditions: tuple[str, ...]


@dataclass(frozen=True)
class LiteralText:
    """A proven literal string passed to a builder parameter."""

    text: str


@dataclass(frozen=True)
class SymbolicBoolean:
    """An unknown boolean whose truth is fixed per owner for one evaluation."""

    owner: str


@dataclass(frozen=True)
class UnknownArgument:
    """An unknown argument that may be branched on as a boolean test only."""

    owner: str


@dataclass(frozen=True)
class InsertTarget:
    """Proven INSERT write target (conflict action describes DO NOTHING/UPDATE)."""

    table: str
    schema: str | None
    conflict_action: str | None


@dataclass(frozen=True)
class StockCodeInListProof:
    """Shape proof for an AND-narrowed IN suffix; no concrete code is claimed."""

    function: str
    validator: str
    parameter: str
    column: str
    separator: str
    element_template: str
    clause_template: str
    base_constant: str | None
    narrowing: str
    target_table: str
    target_schema: str | None
    evidence: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "function": self.function,
            "validator": self.validator,
            "parameter": self.parameter,
            "target": {
                "schema": self.target_schema or "main",
                "table": self.target_table,
            },
            "column": self.column,
            "separator": self.separator,
            "element_template": self.element_template,
            "clause_template": self.clause_template,
            "base_constant": self.base_constant,
            "narrowing": self.narrowing,
            "evidence": list(self.evidence),
            "row_scope_proven": False,
            "concrete_in_values_proven": False,
            "authorization_proven": False,
        }


class _Refused(Exception):
    """Internal refusal marker converted to Unsupported at the public boundary."""


_Conds = tuple[tuple[str, bool], ...]


@dataclass(frozen=True)
class _Alt:
    value: object
    conds: _Conds


@dataclass(frozen=True)
class _Bound:
    alts: tuple[_Alt, ...] | None = None
    symbolic: str | None = None


@dataclass(frozen=True)
class _DictLiteral:
    pairs: tuple[tuple[object, object], ...]


@dataclass(frozen=True)
class _FuncScope:
    func: ast.FunctionDef
    params: Mapping[str, _Bound]
    locals: Mapping[str, _Bound]


def _refuse(reason: str) -> None:
    raise _Refused(reason)


def _merge(left: _Conds, right: _Conds) -> _Conds | None:
    merged = dict(left)
    for key, value in right:
        previous = merged.get(key)
        if previous is not None and previous != value:
            return None
        merged[key] = value
    return tuple(sorted(merged.items()))


def _cap(alts: list[_Alt]) -> tuple[_Alt, ...]:
    seen: set[tuple[object, _Conds]] = set()
    unique: list[_Alt] = []
    for alt in alts:
        key = (alt.value, alt.conds)
        if key in seen:
            continue
        seen.add(key)
        unique.append(alt)
    if len(unique) > MAX_COMBINATIONS:
        _refuse(
            f"combination budget exceeded ({len(unique)} > {MAX_COMBINATIONS}); "
            "refusing truncated expansion",
        )
    return tuple(unique)


def _single(value: object) -> tuple[_Alt, ...]:
    return (_Alt(value, ()),)


def _literal(value: str, conds: _Conds = ()) -> tuple[_Alt, ...]:
    return (_Alt(value, conds),)


def _python_truth(value: object) -> bool:
    """Python truthiness of a proven literal; never a wrapper dataclass."""
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, tuple):
        return bool(value)
    if isinstance(value, _DictLiteral):
        return bool(value.pairs)
    _refuse("literal value has no proven Python truthiness")


def _module_bound_names(node: ast.stmt) -> list[str]:
    """Every name a top-level statement binds (for import/alias conflicts)."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        names: list[str] = []
        for target in node.targets:
            names.extend(
                child.id for child in ast.walk(target) if isinstance(child, ast.Name)
            )
        return names
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    if isinstance(node, ast.Import):
        return [alias.asname or alias.name.split(".")[0] for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        return [alias.asname or alias.name for alias in node.names]
    return []


def _iterable_items(value: object, what: str) -> tuple[object, ...]:
    if isinstance(value, _DictLiteral):
        return tuple(key for key, _value in value.pairs)
    if isinstance(value, tuple):
        return value
    _refuse(f"{what} is not a provably literal ordered collection")


_GUARD_NAMES = frozenset({
    "str", "len", "re", "isdigit", "isdecimal", "isnumeric", "fullmatch",
    "zfill", "strip", "builtins", "set", "frozenset", "globals", "locals",
    "vars",
})
_HARD_UNPROVEN_REASONS = frozenset({
    "dynamic_execution", "dynamic_import", "fast_locals_not_rebinding",
    "unproven_object_namespace", "star_import", "monkey_patched_builtin",
    "unproven_type_parameter", "receiver_not_bound", "unproven_alias_expression",
    "dynamic_receiver",
})


def _event_matches(event: BindingEvent, node: ast.AST) -> bool:
    """Identity/position match between an inventory event and the AST node."""
    if event.node is node or event.site is node:
        return True
    return event.line == getattr(node, "lineno", -1) and event.column == getattr(
        node, "col_offset", -1,
    )


def _value_bindings(
    inventory: BindingInventory, name: str, owner: str | ast.AST | None,
) -> tuple[BindingEvent, ...]:
    return inventory.bindings(name, owner=owner, value_only=True)


def _single_event(
    inventory: BindingInventory, name: str, owner: str | ast.AST | None,
) -> BindingEvent | None:
    """The one state-changing binding event, or None when anything is ambiguous."""
    if inventory.ambiguity(name, owner=owner):
        return None
    history = _value_bindings(inventory, name, owner)
    if len(history) != 1:
        return None
    return history[0]


def _guard_namespace_unproven(
    inventory: BindingInventory,
    module_scope: str,
    owner_scope: str | None,
) -> str | None:
    """Refuse guard proofs when namespace provenance could patch guard names.

    ``native=True`` is not a permission and ``native=False`` is not safety:
    an unproven/dynamic receiver can still mutate a guard name (for example
    ``str.isdigit = ...`` with ``receiver_not_bound``). Only a single plain
    local literal collection is treated as an unrelated local mapping.
    """
    scopes = {module_scope}
    if owner_scope is not None:
        scopes.add(owner_scope)
    for name in ("str", "len"):
        if inventory.bindings(name, owner=module_scope) or (
            owner_scope is not None and inventory.bindings(name, owner=owner_scope)
        ):
            return f"guard builtin {name!r} is rebound/shadowed"
    for mutation in inventory.mutations():
        scope_relevant = (
            mutation.scope_id in scopes
            or mutation.affected_scope_id in scopes
            or mutation.native
        )
        if not scope_relevant:
            continue
        local_literal_mapping = (
            mutation.receiver_kind == "literal_collection"
            and mutation.source_kind == "literal"
        )
        if local_literal_mapping:
            continue
        provenance_unknown = (
            mutation.dynamic
            or mutation.unproven is not None
            or mutation.receiver_kind in {"unknown", "object"}
        )
        if mutation.name in _GUARD_NAMES:
            return (
                f"mutation of guard name {mutation.name!r} through "
                f"{mutation.receiver_kind}/{mutation.namespace}"
            )
        if mutation.name is None and provenance_unknown:
            return "dynamic namespace mutation may patch guard names"
    for unproven in inventory.unproven():
        if (
            unproven.scope_id in scopes
            and unproven.reason in _HARD_UNPROVEN_REASONS
        ):
            return f"unproven namespace fact: {unproven.reason}"
    return None


def _require_module_import(
    inventory: BindingInventory, module_scope: str, name: str, source: str,
) -> str | None:
    history = _value_bindings(inventory, name, module_scope)
    if inventory.ambiguity(name, owner=module_scope) or len(history) != 1:
        return f"module import {name!r} is rebound/ambiguous"
    event = history[0]
    if (
        event.kind != "import"
        or event.import_source != source
        or event.conditional
        or event.unproven
    ):
        return f"module import {name!r} is not a proven import of {source!r}"
    return None


def _as_dict_items(value: object, what: str) -> tuple[tuple[object, object], ...]:
    if isinstance(value, _DictLiteral):
        return value.pairs
    if isinstance(value, tuple) and all(
        isinstance(item, tuple) and len(item) == 2 for item in value
    ):
        return value
    _refuse(f"{what} is not a provably literal dictionary")


class _LiteralEvaluator:
    """Bounded literal evaluator; the only "interpreter" is straight-line code."""

    def __init__(self, module: ast.Module) -> None:
        self.module = module
        self.inventory = BindingInventory(module)
        self.functions: dict[str, ast.FunctionDef] = {}
        self.constants: dict[str, ast.Assign | ast.AnnAssign] = {}
        self.ambiguous: set[str] = set()
        self._constant_cache: dict[str, tuple[_Alt, ...]] = {}
        self._constant_busy: set[str] = set()
        module_bindings: dict[str, int] = {}
        for node in module.body:
            for name in _module_bound_names(node):
                module_bindings[name] = module_bindings.get(name, 0) + 1
            if isinstance(node, ast.FunctionDef):
                self._register(self.functions, node.name, node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                target = self._single_name_target(node)
                if target is not None:
                    self._register(self.constants, target, node)
        self.ambiguous |= {
            name for name, count in module_bindings.items() if count > 1
        }

    @staticmethod
    def _single_name_target(node: ast.Assign | ast.AnnAssign) -> str | None:
        if isinstance(node, ast.Assign):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                return node.targets[0].id
            return None
        if isinstance(node.target, ast.Name):
            return node.target.id
        return None

    def _register(self, table: dict, name: str, node: ast.AST) -> None:
        if name in table:
            self.ambiguous.add(name)
            return
        table[name] = node

    def unique_function(self, name: str) -> ast.FunctionDef:
        if name in self.ambiguous or name not in self.functions:
            _refuse(f"no unique top-level function definition for {name!r}")
        function = self.functions[name]
        event = _single_event(self.inventory, name, self.inventory.module_scope_id)
        if (
            event is None
            or event.kind != "def"
            or not _event_matches(event, function)
            or event.conditional
            or event.unproven
            or event.escape
        ):
            _refuse(f"function {name!r} is not the sole unconditional module binding")
        return function

    # -- module constants -------------------------------------------------

    def constant(self, name: str, depth: int) -> tuple[_Alt, ...]:
        if name in self._constant_cache:
            return self._constant_cache[name]
        if name in self._constant_busy:
            _refuse(f"circular module constant reference through {name!r}")
        statement = self.constants.get(name)
        if statement is None or statement.value is None:
            _refuse(f"global name {name!r} is not a provable literal constant")
        event = _single_event(self.inventory, name, self.inventory.module_scope_id)
        if (
            event is None
            or event.kind not in {"assign", "ann_assign"}
            or not _event_matches(event, statement)
            or event.conditional
            or event.unproven
            or event.escape
        ):
            _refuse(f"global name {name!r} has a non-literal/ambiguous module binding")
        native_namespaces = {
            "module_dict", "builtins", "builtins_dict", "sys.modules",
        }
        for mutation in self.inventory.mutations():
            if mutation.name is not None and mutation.name != name:
                continue
            if mutation.native or mutation.namespace in native_namespaces:
                _refuse(f"global name {name!r} is mutated through a native namespace")
        self._constant_busy.add(name)
        try:
            values = self.eval_expr(statement.value, None, depth + 1)
        finally:
            self._constant_busy.discard(name)
        self._constant_cache[name] = values
        return values

    # -- name lookup ------------------------------------------------------

    def lookup(self, name: str, scope: _FuncScope | None, depth: int) -> _Bound:
        if scope is not None:
            if name in scope.locals:
                return scope.locals[name]
            if name in scope.params:
                return scope.params[name]
        if name in self.ambiguous:
            _refuse(f"ambiguous module name {name!r}")
        if name in self.constants:
            return _Bound(alts=self.constant(name, depth))
        _refuse(f"name {name!r} is not a proven literal or call-site binding")

    # -- function evaluation ---------------------------------------------

    def eval_function(
        self,
        func: ast.FunctionDef,
        params: Mapping[str, _Bound],
        path: tuple[str, ...],
        depth: int,
    ) -> tuple[_Alt, ...]:
        if depth >= _MAX_DEPTH:
            _refuse("call/expression depth limit exceeded")
        if func.decorator_list:
            _refuse(f"builder {func.name!r} is decorated; its body is not the callable")
        if func.name in path:
            _refuse(f"recursive builder call through {func.name!r}")
        path = (*path, func.name)
        scope = _FuncScope(func=func, params=dict(params), locals={})
        scope_id = self.inventory.scope_id_of(func)
        if scope_id is None:
            _refuse(f"builder {func.name!r} has no inventory scope")
        for parameter in params:
            event = _single_event(self.inventory, parameter, scope_id)
            if (
                event is None
                or event.kind != "param"
                or event.conditional
                or event.unproven
                or event.escape
            ):
                _refuse(
                    f"builder parameter {parameter!r} has extra/conditional bindings"
                )
        returns, fell_through = self._exec_block(
            func.body, scope, scope_id, path, depth + 1
        )
        if fell_through:
            _refuse(f"builder {func.name!r} can fall through without returning SQL")
        if not returns:
            _refuse(f"builder {func.name!r} has no reachable return")
        return _cap(returns)

    def _exec_block(
        self,
        statements: list[ast.stmt],
        scope: _FuncScope,
        scope_id: str,
        path: tuple[str, ...],
        depth: int,
    ) -> tuple[list[_Alt], bool]:
        """Execute the straight-line/If subset; stop at the first return.

        Returns ``(return_alternatives, can_fall_through)``. Statements after a
        return are never evaluated, so unreachable returns are never offered as
        alternative SQL. A symbolic test keeps every possible branch.
        """
        for index, statement in enumerate(statements):
            if (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            ):
                continue
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                target = self._single_name_target(statement)
                if target is None or statement.value is None:
                    _refuse("builder function uses a non-simple assignment")
                event = _single_event(self.inventory, target, scope_id)
                if (
                    event is None
                    or event.kind not in {"assign", "ann_assign"}
                    or not _event_matches(event, statement)
                    or event.conditional
                    or event.unproven
                    or event.escape
                ):
                    _refuse(
                        f"builder local {target!r} has an ambiguous/conditional/import "
                        "binding"
                    )
                scope.locals[target] = _Bound(
                    alts=self.eval_expr(statement.value, scope, depth + 1),
                )
                continue
            if isinstance(statement, ast.Return):
                if statement.value is None:
                    _refuse("builder function returns without a value")
                return list(self.eval_expr(statement.value, scope, depth + 1)), False
            if isinstance(statement, ast.If):
                decisions = self._decide_test(statement.test, scope, depth + 1)
                returns: list[_Alt] = []
                fell_through = False
                for extra, truth in decisions:
                    branch = statement.body if truth else statement.orelse
                    branch_scope = _FuncScope(
                        func=scope.func,
                        params=scope.params,
                        locals=dict(scope.locals),
                    )
                    branch_returns, branch_fell = self._exec_block(
                        branch, branch_scope, scope_id, path, depth + 1
                    )
                    for alt in branch_returns:
                        conds = _merge(alt.conds, extra)
                        if conds is not None:
                            returns.append(_Alt(alt.value, conds))
                    if branch_fell:
                        rest_returns, rest_fell = self._exec_block(
                            statements[index + 1:],
                            branch_scope,
                            scope_id,
                            path,
                            depth + 1,
                        )
                        for alt in rest_returns:
                            conds = _merge(alt.conds, extra)
                            if conds is not None:
                                returns.append(_Alt(alt.value, conds))
                        fell_through = fell_through or rest_fell
                return list(_cap(returns)), fell_through
            _refuse(
                f"builder function {scope.func.name!r} uses unsupported statement "
                f"{type(statement).__name__}"
            )
        return [], True

    # -- expression evaluation -------------------------------------------

    def eval_expr(
        self,
        node: ast.expr,
        scope: _FuncScope | None,
        depth: int,
    ) -> tuple[_Alt, ...]:
        if depth >= _MAX_DEPTH:
            _refuse("expression depth limit exceeded")
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                return _single(node.value)
            if isinstance(node.value, bool):
                return _single(node.value)
            _refuse(f"constant {node.value!r} is not a proven string/bool")
        if isinstance(node, ast.JoinedStr):
            return self._joined_string(node, scope, depth)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._concat(
                self.eval_expr(node.left, scope, depth + 1),
                self.eval_expr(node.right, scope, depth + 1),
                "",
            )
        if isinstance(node, ast.IfExp):
            return self._if_exp(node, scope, depth)
        if isinstance(node, (ast.Tuple, ast.List)):
            return self._display(node, scope, depth)
        if isinstance(node, ast.Dict):
            return self._dict_display(node, scope, depth)
        if isinstance(node, ast.Name):
            bound = self.lookup(node.id, scope, depth + 1)
            if bound.alts is None:
                _refuse(
                    f"name {node.id!r} is a symbolic/unknown value and cannot be SQL text"
                )
            return bound.alts
        if isinstance(node, ast.Call):
            return self._call(node, scope, depth)
        _refuse(f"unsupported SQL fragment expression: {type(node).__name__}")

    def _concat(
        self,
        left: tuple[_Alt, ...],
        right: tuple[_Alt, ...],
        separator: str,
    ) -> tuple[_Alt, ...]:
        combined: list[_Alt] = []
        for left_alt in left:
            if not isinstance(left_alt.value, str):
                _refuse("SQL concatenation operand is not a string literal")
            for right_alt in right:
                if not isinstance(right_alt.value, str):
                    _refuse("SQL concatenation operand is not a string literal")
                conds = _merge(left_alt.conds, right_alt.conds)
                if conds is None:
                    continue
                combined.append(
                    _Alt(left_alt.value + separator + right_alt.value, conds)
                )
        return _cap(combined)

    def _joined_string(
        self, node: ast.JoinedStr, scope: _FuncScope | None, depth: int,
    ) -> tuple[_Alt, ...]:
        parts: list[tuple[_Alt, ...]] = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(_single(part.value))
                continue
            if not isinstance(part, ast.FormattedValue):
                _refuse("f-string contains a non-literal part")
            if part.conversion not in {-1, ord("s")}:
                _refuse("f-string conversion is not a plain string conversion")
            if part.format_spec is not None:
                _refuse("f-string format spec is not proven")
            converted = self.eval_expr(part.value, scope, depth + 1)
            for alt in converted:
                if not isinstance(alt.value, str):
                    _refuse("f-string value is not a proven string")
            parts.append(converted)
        result: tuple[_Alt, ...] = _literal("")
        for part in parts:
            result = self._concat(result, part, "")
        return result

    def _display(
        self, node: ast.Tuple | ast.List, scope: _FuncScope | None, depth: int,
    ) -> tuple[_Alt, ...]:
        items: list[object] = []
        conds: _Conds = ()
        for element in node.elts:
            if isinstance(element, ast.Starred):
                if isinstance(element.value, (ast.GeneratorExp, ast.ListComp)):
                    for position in self._sequence_positions(
                        element.value, scope, depth + 1
                    ):
                        if len(position) != 1:
                            _refuse("starred comprehension item has multiple alternatives")
                        merged = _merge(conds, position[0].conds)
                        if merged is None:
                            _refuse("starred comprehension contradicts earlier conditions")
                        conds = merged
                        items.append(position[0].value)
                    continue
                value = self.eval_expr(element.value, scope, depth + 1)
                if len(value) != 1:
                    _refuse("starred display item has multiple alternatives")
                if not isinstance(value[0].value, (tuple, _DictLiteral)):
                    _refuse("starred display item is not a literal collection")
                items.extend(_iterable_items(value[0].value, "starred item"))
                merged = _merge(conds, value[0].conds)
                if merged is None:
                    _refuse("starred display item condition contradicts earlier ones")
                conds = merged
                continue
            value = self.eval_expr(element, scope, depth + 1)
            if len(value) != 1:
                _refuse("display element has multiple alternatives")
            merged = _merge(conds, value[0].conds)
            if merged is None:
                _refuse("display element condition contradicts earlier ones")
            conds = merged
            items.append(value[0].value)
        return (_Alt(tuple(items), conds),)

    def _dict_display(
        self, node: ast.Dict, scope: _FuncScope | None, depth: int,
    ) -> tuple[_Alt, ...]:
        pairs: list[tuple[object, object]] = []
        conds: _Conds = ()
        for key_node, value_node in zip(node.keys, node.values, strict=True):
            if key_node is None:
                unpacked = self.eval_expr(value_node, scope, depth + 1)
                if len(unpacked) != 1 or not isinstance(unpacked[0].value, tuple):
                    _refuse("dict unpacking is not a literal dictionary")
                pairs.extend(_as_dict_items(unpacked[0].value, "dict unpacking"))
                merged = _merge(conds, unpacked[0].conds)
                if merged is None:
                    _refuse("dict unpacking contradicts earlier conditions")
                conds = merged
                continue
            keys = self.eval_expr(key_node, scope, depth + 1)
            values = self.eval_expr(value_node, scope, depth + 1)
            if len(keys) != 1 or len(values) != 1:
                _refuse("dict literal entry has multiple alternatives")
            if not isinstance(keys[0].value, str):
                _refuse("dict literal key is not a proven string")
            merged = _merge(conds, keys[0].conds)
            if merged is not None:
                merged = _merge(merged, values[0].conds)
            if merged is None:
                _refuse("dict literal entry contradicts earlier conditions")
            conds = merged
            pairs.append((keys[0].value, values[0].value))
        return (_Alt(_DictLiteral(tuple(pairs)), conds),)

    def _if_exp(
        self, node: ast.IfExp, scope: _FuncScope | None, depth: int,
    ) -> tuple[_Alt, ...]:
        decisions = self._decide_test(node.test, scope, depth + 1)
        results: list[_Alt] = []
        for extra, truth in decisions:
            branch = node.body if truth else node.orelse
            branch_values = self.eval_expr(branch, scope, depth + 1)
            for alt in branch_values:
                conds = _merge(alt.conds, extra)
                if conds is None:
                    continue
                results.append(_Alt(alt.value, conds))
        return _cap(results)

    def _decide_test(
        self, test: ast.expr, scope: _FuncScope | None, depth: int,
    ) -> list[tuple[_Conds, bool]]:
        if isinstance(test, ast.Constant) and isinstance(test.value, bool | str):
            return [((), _python_truth(test.value))]
        if isinstance(test, (ast.Tuple, ast.List)):
            return [((), bool(test.elts))]
        if isinstance(test, ast.Set):
            return [((), bool(test.elts))]
        if isinstance(test, ast.Dict):
            return [((), bool(test.keys))]
        if (
            isinstance(test, ast.Call)
            and isinstance(test.func, ast.Name)
            and test.func.id in {"set", "frozenset"}
            and not test.args
            and not test.keywords
            and test.func.id not in self.functions
            and test.func.id not in self.constants
            and test.func.id not in self.ambiguous
        ):
            return [((), False)]
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return [
                (conds, not truth)
                for conds, truth in self._decide_test(test.operand, scope, depth + 1)
            ]
        if isinstance(test, ast.Name):
            bound = self.lookup(test.id, scope, depth + 1)
            if bound.alts is not None:
                return [(alt.conds, _python_truth(alt.value)) for alt in bound.alts]
            key = bound.symbolic
            if key is None:
                _refuse("boolean test has no proven identity")
            return [(((key, True),), True), (((key, False),), False)]
        _refuse(f"boolean test is not a bounded condition: {type(test).__name__}")

    def _call(
        self, node: ast.Call, scope: _FuncScope | None, depth: int,
    ) -> tuple[_Alt, ...]:
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "join"
            and len(node.args) == 1
            and not node.keywords
        ):
            separator = self.eval_expr(node.func.value, scope, depth + 1)
            if len(separator) != 1 or not isinstance(separator[0].value, str):
                _refuse("join separator is not a proven string")
            positions = self._sequence_positions(node.args[0], scope, depth + 1)
            return self._join(separator[0].value, positions, separator[0].conds)
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in {"set", "frozenset"}
            and not node.args
            and not node.keywords
            and node.func.id not in self.functions
            and node.func.id not in self.constants
            and node.func.id not in self.ambiguous
        ):
            return _single(())
        if isinstance(node.func, ast.Name):
            callee = self.unique_function(node.func.id)
            params = self._bind_call(callee, node, scope, depth + 1)
            return self.eval_function(callee, params, (), depth + 1)
        _refuse("call is neither a literal join nor a unique local function")

    def _sequence_positions(
        self, node: ast.expr, scope: _FuncScope | None, depth: int,
    ) -> list[tuple[_Alt, ...]]:
        if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
            if len(node.generators) != 1 or node.generators[0].is_async:
                _refuse("join comprehension has unsupported generators")
            generator = node.generators[0]
            if generator.ifs:
                _refuse("join comprehension has filters; not proven")
            if not isinstance(generator.target, ast.Name):
                _refuse("join comprehension target is not a simple name")
            iterable = self.eval_expr(generator.iter, scope, depth + 1)
            positions: list[tuple[_Alt, ...]] = []
            for iter_alt in iterable:
                items = _iterable_items(iter_alt.value, "join iterable")
                for item in items:
                    if not isinstance(item, str):
                        _refuse("join iterable element is not a proven string")
                    loop_scope = _FuncScope(
                        func=scope.func if scope is not None else None,  # type: ignore[arg-type]
                        params=scope.params if scope is not None else {},
                        locals={
                            **(dict(scope.locals) if scope is not None else {}),
                            generator.target.id: _Bound(
                                alts=(_Alt(item, iter_alt.conds),),
                            ),
                        },
                    )
                    positions.append(self.eval_expr(node.elt, loop_scope, depth + 1))
            return positions
        value = self.eval_expr(node, scope, depth + 1)
        if len(value) != 1:
            _refuse("join argument has multiple alternatives")
        items = _iterable_items(value[0].value, "join argument")
        return [(_Alt(item, value[0].conds),) for item in items]

    def _join(
        self,
        separator: str,
        positions: list[tuple[_Alt, ...]],
        base_conds: _Conds,
    ) -> tuple[_Alt, ...]:
        result: tuple[_Alt, ...] = (_Alt("", base_conds),)
        for index, alternatives in enumerate(positions):
            combined: list[_Alt] = []
            for accumulated in result:
                if not isinstance(accumulated.value, str):
                    _refuse("join accumulator is not a string")
                for alt in alternatives:
                    if not isinstance(alt.value, str):
                        _refuse("join element is not a string")
                    conds = _merge(accumulated.conds, alt.conds)
                    if conds is None:
                        continue
                    prefix = accumulated.value + (separator if index else "")
                    combined.append(_Alt(prefix + alt.value, conds))
            result = _cap(combined)
        return result

    def _argument_bound(
        self, expression: ast.expr, caller_scope: _FuncScope | None, depth: int,
    ) -> _Bound:
        """Evaluate one argument in the caller scope; keep symbolic ownership."""
        if isinstance(expression, ast.Name):
            bound = self.lookup(expression.id, caller_scope, depth + 1)
            if bound.alts is None:
                return bound
            return _Bound(alts=bound.alts)
        return _Bound(alts=self.eval_expr(expression, caller_scope, depth + 1))

    def _bind_call(
        self,
        callee: ast.FunctionDef,
        call: ast.Call,
        caller_scope: _FuncScope | None,
        depth: int,
    ) -> dict[str, _Bound]:
        arguments = callee.args
        if arguments.vararg is not None or arguments.kwarg is not None:
            _refuse(f"callee {callee.name!r} uses varargs")
        if arguments.posonlyargs:
            _refuse(f"callee {callee.name!r} has positional-only parameters")
        names = [argument.arg for argument in arguments.args]
        defaults = arguments.defaults
        default_by_name = {
            name: default
            for name, default in zip(
                names[len(names) - len(defaults):], defaults, strict=True
            )
        }
        keyword_only = {
            argument.arg: default
            for argument, default in zip(
                arguments.kwonlyargs, arguments.kw_defaults, strict=True
            )
        }
        # Arguments are evaluated in the CALLER scope. This is the ownership
        # rule: never resolve a caller variable through the callee body.
        values: dict[str, _Bound] = {}
        if len(call.args) > len(names):
            _refuse(f"call to {callee.name!r} passes too many positional arguments")
        for index, argument in enumerate(call.args):
            if isinstance(argument, ast.Starred):
                _refuse("starred call argument is not proven")
            values[names[index]] = self._argument_bound(argument, caller_scope, depth)
        for keyword in call.keywords:
            if keyword.arg is None:
                _refuse("**kwargs call argument is not proven")
            if keyword.arg in values:
                _refuse(f"duplicate argument {keyword.arg!r}")
            values[keyword.arg] = self._argument_bound(
                keyword.value, caller_scope, depth
            )
        for name, default in default_by_name.items():
            if name not in values:
                values[name] = _Bound(alts=self.eval_expr(default, None, depth + 1))
        for name, default in keyword_only.items():
            if name in values:
                continue
            if default is None:
                _refuse(f"keyword-only parameter {name!r} is unbound")
            values[name] = _Bound(alts=self.eval_expr(default, None, depth + 1))
        missing = [name for name in (*names, *keyword_only) if name not in values]
        if missing:
            _refuse(f"call to {callee.name!r} leaves parameters unbound: {missing}")
        return values


def _public_bound(value: object, parameter: str) -> _Bound:
    if isinstance(value, LiteralText):
        return _Bound(alts=_literal(value.text))
    if isinstance(value, SymbolicBoolean):
        return _Bound(symbolic=f"boolean:{value.owner}")
    if isinstance(value, UnknownArgument):
        return _Bound(symbolic=f"unknown:{value.owner}")
    _refuse(
        f"binding for parameter {parameter!r} is not LiteralText/"
        "SymbolicBoolean/UnknownArgument"
    )


def _params_bound(
    evaluator: _LiteralEvaluator,
    func: ast.FunctionDef,
    bindings: Mapping[str, object] | None,
    depth: int,
) -> dict[str, _Bound]:
    supplied = dict(bindings or {})
    names = [argument.arg for argument in func.args.args]
    keyword_only = {argument.arg for argument in func.args.kwonlyargs}
    unknown_names = set(supplied) - set(names) - keyword_only
    if unknown_names:
        _refuse(f"bindings for unknown parameters: {sorted(unknown_names)}")
    bound: dict[str, _Bound] = {}
    if func.args.vararg is not None or func.args.kwarg is not None:
        _refuse(f"builder {func.name!r} uses varargs")
    if func.args.posonlyargs:
        _refuse(f"builder {func.name!r} has positional-only parameters")
    defaults = func.args.defaults
    default_by_name = {
        name: default
        for name, default in zip(names[len(names) - len(defaults):], defaults, strict=True)
    }
    keyword_defaults = {
        argument.arg: default
        for argument, default in zip(
            func.args.kwonlyargs, func.args.kw_defaults, strict=True
        )
    }
    for name in names:
        if name in supplied:
            bound[name] = _public_bound(supplied[name], name)
        elif name in default_by_name:
            bound[name] = _Bound(alts=evaluator.eval_expr(default_by_name[name], None, depth + 1))
        else:
            _refuse(f"builder parameter {name!r} is unbound")
    for name in keyword_only:
        if name in supplied:
            bound[name] = _public_bound(supplied[name], name)
        elif keyword_defaults[name] is not None:
            bound[name] = _Bound(
                alts=evaluator.eval_expr(keyword_defaults[name], None, depth + 1)
            )
        else:
            _refuse(f"builder keyword-only parameter {name!r} is unbound")
    return bound


def _proven(
    function: str, alternatives: tuple[_Alt, ...],
) -> ProvenSql | Unsupported:
    texts: list[str] = []
    conditions: set[str] = set()
    for alt in alternatives:
        if not isinstance(alt.value, str):
            _refuse(f"builder {function!r} did not return a proven SQL string")
        if alt.value not in texts:
            texts.append(alt.value)
        for key, _value in alt.conds:
            conditions.add(key)
    if not texts:
        _refuse(f"builder {function!r} produced no SQL candidate")
    return ProvenSql(tuple(sorted(texts)), tuple(sorted(conditions)))


def evaluate_literal_sql(
    module: ast.Module,
    function_name: str,
    bindings: Mapping[str, LiteralText | SymbolicBoolean | UnknownArgument] | None = None,
) -> ProvenSql | Unsupported:
    """Enumerate the complete finite SQL candidate set of one builder function.

    Binding values are *already proven at the call site*. ``SymbolicBoolean``
    keeps both outcomes of one boolean owner correlated; ``UnknownArgument``
    may only branch as a boolean test and can never become SQL text. Any
    unknown source, unknown call or rebinding refuses the whole proof.
    """
    static_problem = _static_proof_problem(module, function_name)
    if static_problem is not None:
        return Unsupported(_located_problem_reason(static_problem, bootstrap=False))
    evaluator = _LiteralEvaluator(module)
    try:
        func = evaluator.unique_function(function_name)
        params = _params_bound(evaluator, func, bindings, 0)
        alternatives = evaluator.eval_function(func, params, (), 0)
        return _proven(function_name, alternatives)
    except _Refused as error:
        return Unsupported(str(error))


def evaluate_call_site_sql(
    module: ast.Module,
    call: ast.Call,
    owner: ast.FunctionDef | None,
    bindings: Mapping[str, LiteralText | SymbolicBoolean | UnknownArgument] | None = None,
) -> ProvenSql | Unsupported:
    """Evaluate a local builder call using bindings of its *call-site owner*.

    ``owner`` must be the function whose body contains ``call``. Its parameter
    bindings are the only caller state consulted; the callee body is never
    searched for caller variables. This is the owner-loss guard required by
    the history repair script (`repair -> update_sql(wanted)`).
    """
    if isinstance(call.func, ast.Name):
        static_problem = _static_proof_problem(module, call.func.id)
        if static_problem is not None:
            return Unsupported(
                _located_problem_reason(static_problem, bootstrap=False)
            )
    evaluator = _LiteralEvaluator(module)
    try:
        if not isinstance(call.func, ast.Name):
            _refuse("call-site target is not a simple local function name")
        if owner is not None:
            if not any(node is call for node in ast.walk(owner)):
                _refuse("call node is not inside the supplied call-site owner")
            # Only the caller's own parameters may be bound here; unbound caller
            # parameters are unknown at the call site, never resolved in the callee.
            supplied = dict(bindings or {})
            owner_parameters = {argument.arg for argument in owner.args.args}
            owner_parameters |= {argument.arg for argument in owner.args.kwonlyargs}
            unknown_names = set(supplied) - owner_parameters
            if unknown_names:
                _refuse(f"call-site bindings for non-owner names: {sorted(unknown_names)}")
            owner_params = {
                name: _public_bound(value, name) for name, value in supplied.items()
            }
            owner_scope = _FuncScope(func=owner, params=owner_params, locals={})
        else:
            if bindings:
                _refuse("call-site bindings require an explicit owner")
            owner_scope = None
        if owner is not None and owner_scope is not None:
            inventory = evaluator.inventory
            owner_scope_id = inventory.scope_id_of(owner)
            if owner_scope_id is None:
                _refuse("call-site owner has no inventory scope")
            supplied_names = set(bindings or {})
            parameter_names = {argument.arg for argument in owner.args.args}
            parameter_names |= {argument.arg for argument in owner.args.kwonlyargs}
            argument_expressions = [*call.args, *(kw.value for kw in call.keywords)]
            for expression in argument_expressions:
                for node in ast.walk(expression):
                    if not isinstance(node, ast.Name):
                        continue
                    if node.id in parameter_names and node.id not in supplied_names:
                        _refuse(
                            f"call-site argument {node.id!r} is unbound at the owner"
                        )
                    event = _single_event(inventory, node.id, owner_scope_id)
                    if (
                        event is None
                        or event.kind != "param"
                        or event.conditional
                        or event.unproven
                        or event.escape
                    ):
                        _refuse(
                            f"call-site argument {node.id!r} is not the sole owner "
                            "parameter binding"
                        )
                    if inventory.mutations(name=node.id, owner=owner_scope_id):
                        _refuse(
                            f"call-site argument {node.id!r} has a namespace mutation"
                        )
        callee = evaluator.unique_function(call.func.id)
        params = evaluator._bind_call(callee, call, owner_scope, 0)
        alternatives = evaluator.eval_function(callee, params, (), 0)
        return _proven(callee.name, alternatives)
    except _Refused as error:
        return Unsupported(str(error))


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str


_PUNCTUATION = frozenset("(),.;*=<>!|+-/%{}[]:?$@&^~")
_RESERVED_TARGET_WORDS = frozenset({"select", "values", "into", "from", "where", "set"})


def _lex_sql(sql: str) -> list[_Token]:
    tokens: list[_Token] = []
    index = 0
    length = len(sql)
    while index < length:
        character = sql[index]
        if character.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index)
            if newline < 0:
                break
            index = newline + 1
            continue
        if sql.startswith("/*", index):
            depth = 1
            index += 2
            while index < length and depth:
                if sql.startswith("/*", index):
                    depth += 1
                    index += 2
                elif sql.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            if depth:
                _refuse("unterminated block comment")
            continue
        if character == "'":
            index += 1
            buffer: list[str] = []
            while index < length:
                if sql[index] == "'":
                    if index + 1 < length and sql[index + 1] == "'":
                        buffer.append("'")
                        index += 2
                        continue
                    index += 1
                    break
                buffer.append(sql[index])
                index += 1
            else:
                _refuse("unterminated string literal")
            tokens.append(_Token("string", "".join(buffer)))
            continue
        if character in {"\"", "`"}:
            quote = character
            index += 1
            buffer = []
            while index < length:
                if sql[index] == quote:
                    if index + 1 < length and sql[index + 1] == quote:
                        buffer.append(quote)
                        index += 2
                        continue
                    index += 1
                    break
                buffer.append(sql[index])
                index += 1
            else:
                _refuse("unterminated quoted identifier")
            tokens.append(_Token("ident", "".join(buffer)))
            continue
        if character == "[":
            end = sql.find("]", index + 1)
            if end < 0:
                _refuse("unterminated bracket identifier")
            tokens.append(_Token("ident", sql[index + 1:end]))
            index = end + 1
            continue
        if character.isalpha() or character == "_":
            end = index + 1
            while end < length and (sql[end].isalnum() or sql[end] in "_$"):
                end += 1
            tokens.append(_Token("word", sql[index:end]))
            index = end
            continue
        if character.isdigit():
            end = index + 1
            while end < length and (sql[end].isdigit() or sql[end] == "."):
                end += 1
            tokens.append(_Token("number", sql[index:end]))
            index = end
            continue
        if character in _PUNCTUATION:
            tokens.append(_Token("punct", character))
            index += 1
            continue
        _refuse(f"unexpected SQL character {character!r}")
    return tokens


def _fold(token: _Token) -> str:
    return token.text.casefold()


def _expect_word(tokens: list[_Token], index: int, word: str) -> int:
    if index >= len(tokens) or tokens[index].kind != "word" or _fold(tokens[index]) != word:
        _refuse(f"expected SQL keyword {word!r}")
    return index + 1


def _skip_balanced(tokens: list[_Token], index: int) -> int:
    if index >= len(tokens) or tokens[index].kind != "punct" or tokens[index].text != "(":
        _refuse("expected an opening parenthesis")
    depth = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == "punct" and token.text == "(":
            depth += 1
        elif token.kind == "punct" and token.text == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    _refuse("unbalanced parentheses")


def _parse_identifier(tokens: list[_Token], index: int, what: str) -> tuple[str, int]:
    if index >= len(tokens) or tokens[index].kind not in {"word", "ident"}:
        _refuse(f"expected {what} identifier")
    name = tokens[index].text
    if tokens[index].kind == "word" and _fold(tokens[index]) in _RESERVED_TARGET_WORDS:
        _refuse(f"{what} identifier is a reserved word {name!r}")
    return name, index + 1


_TOP_LEVEL_KEYWORDS = frozenset({
    "all", "and", "as", "asc", "between", "by", "case", "conflict",
    "cross", "current", "default", "desc", "distinct", "do", "else",
    "end", "except", "exclude", "exists", "filter", "first", "from",
    "full", "group", "having", "ilike", "in", "inner", "insert", "intersect",
    "into", "is", "join", "last", "left", "like", "limit", "natural",
    "not", "nothing", "null", "nulls", "offset", "on", "or", "order",
    "outer", "over", "partition", "range", "replace", "returning", "right",
    "row", "rows", "select", "set", "then", "union", "update", "using",
    "values", "when", "where", "window", "with",
})
_ALIAS_KEYWORDS = frozenset({"from", "join", "as"})


def _check_top_level_adjacency(tokens: list[_Token]) -> None:
    """Reject a bare clause word after an already complete top-level value.

    This is what refuses ``VALUES (1) GARBAGE`` and ``SET a = 1 GARBAGE``;
    it only inspects depth-0 tokens, so balanced expressions stay opaque.
    """
    depth = 0
    previous_value = False
    alias_budget = 0
    for token in tokens:
        if token.kind == "punct":
            if token.text == "(":
                depth += 1
                continue
            if token.text == ")":
                depth -= 1
                if depth < 0:
                    _refuse("unbalanced parentheses in INSERT statement")
                previous_value = depth == 0
                alias_budget = 0
                continue
            if depth == 0:
                previous_value = False
                alias_budget = 0
            continue
        if depth > 0:
            continue
        if token.kind == "word" and _fold(token) in _TOP_LEVEL_KEYWORDS:
            previous_value = False
            fold = _fold(token)
            alias_budget = 2 if fold in {"from", "join"} else (1 if fold == "as" else 0)
            continue
        if previous_value:
            if alias_budget > 0:
                alias_budget -= 1
            else:
                _refuse(f"unexpected token {token.text!r} after a complete clause")
        previous_value = True


_TAIL_FORBIDDEN = frozenset({
    "select", "insert", "union", "intersect", "except", "values", "from",
    "join", "into", "update", "delete", "drop", "alter", "create", "set",
    "do", "conflict", "on", "where", "returning", "default", "with",
})


def _validate_conflict_tail(
    tokens: list[_Token], index: int, *, allow_where: bool,
) -> int:
    """Consume the whole post-conflict tail; unknown clauses are never ignored."""
    cursor = index
    stage = "before"
    need_operand = False
    while cursor < len(tokens):
        token = tokens[cursor]
        if token.kind == "word":
            fold = _fold(token)
            if fold == "where":
                if stage != "before" or not allow_where:
                    _refuse("WHERE is not allowed at this UPSERT tail position")
                stage = "where"
                need_operand = True
                cursor += 1
                continue
            if fold == "returning":
                if stage == "returning":
                    _refuse("multiple RETURNING clauses are not proven")
                stage = "returning"
                need_operand = True
                cursor += 1
                continue
            if fold in _TAIL_FORBIDDEN:
                _refuse(f"unexpected UPSERT tail clause {token.text!r}")
        need_operand = False
        cursor += 1
    if need_operand:
        _refuse("UPSERT tail clause has no expression")
    return cursor


def _validate_set_clause(tokens: list[_Token], index: int) -> int:
    """Split DO UPDATE SET assignments and return the first trailing clause word."""
    depth = 0
    segments: list[list[_Token]] = [[]]
    cursor = index
    while cursor < len(tokens):
        token = tokens[cursor]
        if depth == 0 and token.kind == "word":
            fold = _fold(token)
            starts_another_conflict = (
                fold == "on"
                and cursor + 1 < len(tokens)
                and tokens[cursor + 1].kind == "word"
                and _fold(tokens[cursor + 1]) == "conflict"
            )
            if fold in {"where", "returning"} or starts_another_conflict:
                break
        if token.kind == "punct":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
                if depth < 0:
                    _refuse("unbalanced parentheses in DO UPDATE SET")
            elif token.text == "," and depth == 0:
                segments.append([])
                cursor += 1
                continue
        segments[-1].append(token)
        cursor += 1
    if depth != 0:
        _refuse("unbalanced parentheses in DO UPDATE SET")
    if not segments or not any(segments):
        _refuse("DO UPDATE SET has no assignment")
    for segment in segments:
        if not segment:
            _refuse("DO UPDATE SET has an empty/trailing assignment")
        inner_depth = 0
        equals = -1
        for position, token in enumerate(segment):
            if token.kind == "word" and _fold(token) in _TAIL_FORBIDDEN - {
                "where", "returning",
            }:
                _refuse(f"unexpected clause {token.text!r} in DO UPDATE SET")
            if token.kind == "punct":
                if token.text == "(":
                    inner_depth += 1
                elif token.text == ")":
                    inner_depth -= 1
                elif token.text == "=" and inner_depth == 0:
                    if equals >= 0:
                        _refuse("DO UPDATE SET assignment has duplicate equals")
                    equals = position
        if equals <= 0 or equals == len(segment) - 1:
            _refuse("DO UPDATE SET assignment is empty or incomplete")
        if segment[0].kind not in {"word", "ident"}:
            _refuse("DO UPDATE SET assignment does not start with a column")
    return cursor


def parse_insert_target(sql: str) -> InsertTarget | Unsupported:
    """Resolve the real INSERT target of a single proven SQL statement.

    Handles ``INSERT [OR REPLACE|IGNORE] INTO [main.]table ...`` with strings,
    comments and quoted identifiers masked by the lexer. ``ON CONFLICT ... DO
    UPDATE SET`` never contributes a table: only the token after ``INTO`` is
    returned. Unknown clauses, non-main schemas, an unbalanced statement and
    multi-statement SQL refuse the proof.
    """
    try:
        tokens = _lex_sql(sql)
        semicolons = [
            index
            for index, token in enumerate(tokens)
            if token.kind == "punct" and token.text == ";"
        ]
        if semicolons:
            if len(semicolons) != 1 or semicolons[0] != len(tokens) - 1:
                _refuse("multi-statement SQL is not a single INSERT proof")
            tokens = tokens[:-1]
        if not tokens:
            _refuse("empty SQL")
        if tokens[0].kind != "word" or _fold(tokens[0]) != "insert":
            _refuse("statement does not start with INSERT")
        index = 1
        if index < len(tokens) and tokens[index].kind == "word" and _fold(tokens[index]) == "or":
            index += 1
            if index >= len(tokens) or _fold(tokens[index]) not in {"replace", "ignore"}:
                _refuse("unknown INSERT OR variant")
            index += 1
        index = _expect_word(tokens, index, "into")
        schema: str | None = None
        table, index = _parse_identifier(tokens, index, "INSERT target table")
        if index < len(tokens) and tokens[index].kind == "punct" and tokens[index].text == ".":
            index += 1
            schema = table
            table, index = _parse_identifier(tokens, index, "INSERT target table")
            if index < len(tokens) and tokens[index].kind == "punct" and tokens[index].text == ".":
                _refuse("three-part INSERT target name is not proven")
            if schema.casefold() != "main":
                _refuse(f"INSERT target schema {schema!r} is not the covered main schema")
        if index < len(tokens) and tokens[index].kind == "punct" and tokens[index].text == "(":
            index = _skip_balanced(tokens, index)
        if index >= len(tokens):
            _refuse("INSERT statement has no source clause")
        source = tokens[index]
        source_ok = (
            source.kind == "word"
            and _fold(source) in {"values", "select", "with", "default", "from"}
        ) or (source.kind == "punct" and source.text == "(")
        if not source_ok:
            _refuse(f"unknown INSERT source clause {source.text!r}")
        if source.kind == "word" and _fold(source) == "default":
            index = _expect_word(tokens, index + 1, "values")
            if index < len(tokens) and not (
                tokens[index].kind == "word"
                and _fold(tokens[index]) in {"on", "returning"}
            ):
                _refuse(f"unknown tail after DEFAULT VALUES: {tokens[index].text!r}")

        elif source.kind == "word" and _fold(source) == "values":
            cursor = index + 1
            while True:
                cursor = _skip_balanced(tokens, cursor)
                if (
                    cursor < len(tokens)
                    and tokens[cursor].kind == "punct"
                    and tokens[cursor].text == ","
                ):
                    cursor += 1
                    if (
                        cursor >= len(tokens)
                        or tokens[cursor].kind != "punct"
                        or tokens[cursor].text != "("
                    ):
                        _refuse("malformed VALUES row list")
                    continue
                break
            if cursor < len(tokens):
                following = tokens[cursor]
                if not (
                    following.kind == "word"
                    and _fold(following) in {"on", "returning"}
                ):
                    _refuse(f"unknown tail after VALUES list: {following.text!r}")
            index = cursor
        _check_top_level_adjacency(tokens)
        conflict_action: str | None = None
        depth = 0
        cursor = index
        while cursor < len(tokens):
            token = tokens[cursor]
            if token.kind == "punct" and token.text == "(":
                depth += 1
            elif token.kind == "punct" and token.text == ")":
                depth -= 1
                if depth < 0:
                    _refuse("unbalanced parentheses in INSERT statement")
            elif (
                depth == 0
                and token.kind == "word"
                and _fold(token) == "on"
                and cursor + 1 < len(tokens)
                and tokens[cursor + 1].kind == "word"
                and _fold(tokens[cursor + 1]) == "conflict"
            ):
                if conflict_action is not None:
                    _refuse("multiple ON CONFLICT clauses are not proven")
                cursor += 2
                if (
                    cursor < len(tokens)
                    and tokens[cursor].kind == "punct"
                    and tokens[cursor].text == "("
                ):
                    cursor = _skip_balanced(tokens, cursor)
                cursor = _expect_word(tokens, cursor, "do")
                if cursor >= len(tokens) or tokens[cursor].kind != "word":
                    _refuse("ON CONFLICT without DO action")
                action = _fold(tokens[cursor])
                cursor += 1
                if action == "nothing":
                    conflict_action = "do_nothing"
                    if cursor < len(tokens) and not (
                        tokens[cursor].kind == "word"
                        and _fold(tokens[cursor]) == "returning"
                    ):
                        _refuse(
                            f"unknown tail after DO NOTHING: {tokens[cursor].text!r}"
                        )
                    cursor = _validate_conflict_tail(
                        tokens, cursor, allow_where=False
                    )
                elif action == "update":
                    cursor = _expect_word(tokens, cursor, "set")
                    cursor = _validate_set_clause(tokens, cursor)
                    cursor = _validate_conflict_tail(
                        tokens, cursor, allow_where=True
                    )
                    conflict_action = "do_update"
                else:
                    _refuse(f"unknown ON CONFLICT action {action!r}")
                continue
            cursor += 1
        if depth != 0:
            _refuse("unbalanced parentheses in INSERT statement")
        return InsertTarget(table=table, schema=schema, conflict_action=conflict_action)
    except _Refused as error:
        return Unsupported(str(error))


_IN_PREFIX = re.compile(
    r"^\s*and\s+(?P<column>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s+in\s*\(\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SIX_DIGITS = re.compile(r"^[0-9]{6}$")


def _six_digit_constants(expression: ast.expr) -> list[str] | None:
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return [expression.value] if _SIX_DIGITS.match(expression.value) else None
    if isinstance(expression, (ast.Tuple, ast.List, ast.Set)):
        constants: list[str] = []
        for element in expression.elts:
            values = _six_digit_constants(element)
            if values is None:
                return None
            constants.extend(values)
        return constants
    return None


_DIGIT_METHODS = frozenset({"isdigit", "isdecimal", "isnumeric"})


def _six_digit_regex_argument(node: ast.expr) -> bool:
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return False
    return bool(
        re.fullmatch(r"\^?\[0-9\]\{6\}\$?", node.value)
        or re.fullmatch(r"\^?\\d\{6\}\$?", node.value)
    )


def _valid_atoms(test: ast.expr, name: str) -> set[str] | None:
    """Predicates TRUE exactly when the value is valid (never bare truthiness)."""
    if isinstance(test, ast.Call) and isinstance(test.func, ast.Attribute):
        if (
            isinstance(test.func.value, ast.Name)
            and test.func.value.id == name
            and test.func.attr in _DIGIT_METHODS
            and not test.args
            and not test.keywords
        ):
            return {f"{name}.{test.func.attr}()"}
        if (
            test.func.attr == "fullmatch"
            and len(test.args) == 2
            and isinstance(test.func.value, ast.Name)
            and test.func.value.id == "re"
            and _six_digit_regex_argument(test.args[0])
            and isinstance(test.args[1], ast.Name)
            and test.args[1].id == name
            and not test.keywords
        ):
            return {"re.fullmatch(six-digit)"}
        return None
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, op, right = test.left, test.ops[0], test.comparators[0]
        if (
            isinstance(op, ast.Eq)
            and isinstance(left, ast.Call)
            and isinstance(left.func, ast.Name)
            and left.func.id == "len"
            and len(left.args) == 1
            and isinstance(left.args[0], ast.Name)
            and left.args[0].id == name
            and isinstance(right, ast.Constant)
            and right.value == 6
        ):
            return {f"len({name}) == 6"}
        if (
            isinstance(op, (ast.IsNot, ast.NotEq))
            and isinstance(left, ast.Call)
            and isinstance(left.func, ast.Attribute)
            and left.func.attr == "fullmatch"
            and isinstance(left.func.value, ast.Name)
            and left.func.value.id == "re"
            and len(left.args) == 2
            and _six_digit_regex_argument(left.args[0])
            and isinstance(left.args[1], ast.Name)
            and left.args[1].id == name
            and isinstance(right, ast.Constant)
            and right.value is None
        ):
            return {"re.fullmatch(six-digit) is not None"}
        if (
            isinstance(op, (ast.Is, ast.Eq))
            and isinstance(left, ast.Call)
            and isinstance(left.func, ast.Attribute)
            and left.func.attr in _DIGIT_METHODS
            and isinstance(left.func.value, ast.Name)
            and left.func.value.id == name
            and not left.args
            and isinstance(right, ast.Constant)
            and right.value is True
        ):
            return {f"{name}.{left.func.attr}() is True"}
    return None


def _invalid_atoms(test: ast.expr, name: str) -> set[str] | None:
    """Predicates TRUE exactly when the value must be rejected (raise side)."""
    if isinstance(test, ast.BoolOp):
        if not isinstance(test.op, ast.Or):
            return None
        found: set[str] = set()
        for part in test.values:
            atoms = _invalid_atoms(part, name)
            if atoms is None:
                return None
            found.update(atoms)
        return found or None
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        if isinstance(test.operand, (ast.UnaryOp, ast.BoolOp)):
            return None
        valid = _valid_atoms(test.operand, name)
        if valid is None:
            return None
        return {"not " + atom for atom in valid}
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, op, right = test.left, test.ops[0], test.comparators[0]
        if (
            isinstance(op, ast.NotEq)
            and isinstance(left, ast.Call)
            and isinstance(left.func, ast.Name)
            and left.func.id == "len"
            and len(left.args) == 1
            and isinstance(left.args[0], ast.Name)
            and left.args[0].id == name
            and isinstance(right, ast.Constant)
            and right.value == 6
        ):
            return {f"len({name}) != 6"}
        if (
            isinstance(op, (ast.Is, ast.Eq))
            and isinstance(left, ast.Call)
            and isinstance(left.func, ast.Attribute)
            and left.func.attr == "fullmatch"
            and isinstance(left.func.value, ast.Name)
            and left.func.value.id == "re"
            and len(left.args) == 2
            and _six_digit_regex_argument(left.args[0])
            and isinstance(left.args[1], ast.Name)
            and left.args[1].id == name
            and isinstance(right, ast.Constant)
            and right.value is None
        ):
            return {"not re.fullmatch(six-digit)"}
        if (
            isinstance(op, (ast.Is, ast.Eq))
            and isinstance(left, ast.Call)
            and isinstance(left.func, ast.Attribute)
            and left.func.attr in _DIGIT_METHODS
            and isinstance(left.func.value, ast.Name)
            and left.func.value.id == name
            and not left.args
            and isinstance(right, ast.Constant)
            and right.value is False
        ):
            return {f"not {name}.{left.func.attr}()"}
    return None


def _guard_checks(test: ast.expr, name: str) -> set[str] | None:
    """Require raise-on-invalid direction for both digit and 6-length checks."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return None
    checks = _invalid_atoms(test, name)
    if not checks:
        return None
    digit = any(
        marker.startswith(f"not {name}.is") or "fullmatch" in marker
        for marker in checks
    )
    length = any(
        marker.startswith("len(")
        or marker.startswith("not len(")
        or "fullmatch" in marker
        for marker in checks
    )
    if not digit or not length:
        return None
    return checks


def _uses_re_fullmatch(func: ast.FunctionDef) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "fullmatch"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        for node in ast.walk(func)
    )


def _prove_six_digit_validator(
    module: ast.Module, func: ast.FunctionDef,
) -> list[str]:
    """Prove a validator body returns only 6-character digit strings."""
    inventory = BindingInventory(module)
    if func.decorator_list:
        _refuse(f"validator {func.name!r} is decorated; its body is not the callable")
    if func.args.vararg is not None or func.args.kwarg is not None:
        _refuse(f"validator {func.name!r} uses varargs")
    if func.args.posonlyargs or func.args.kwonlyargs:
        _refuse(f"validator {func.name!r} has an unsupported parameter shape")
    if len(func.args.args) != 1:
        _refuse(f"validator {func.name!r} does not take exactly one codes argument")
    validator_scope = inventory.scope_id_of(func)
    if validator_scope is None:
        _refuse(f"validator {func.name!r} has no inventory scope")
    guard_unproven = _guard_namespace_unproven(
        inventory, inventory.module_scope_id, validator_scope
    )
    if guard_unproven is not None:
        _refuse(f"validator {func.name!r}: {guard_unproven}")
    if _uses_re_fullmatch(func):
        import_problem = _require_module_import(
            inventory, inventory.module_scope_id, "re", "re"
        )
        if import_problem is not None:
            _refuse(f"validator {func.name!r}: {import_problem}")
    if any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))
        and node is not func
        for node in ast.walk(func)
    ):
        _refuse(f"validator {func.name!r} contains a nested callable/class")
    if sum(isinstance(node, ast.For) for node in ast.walk(func)) != 1:
        _refuse(f"validator {func.name!r} must have exactly one normalization loop")
    input_name = func.args.args[0].arg
    input_event = _single_event(inventory, input_name, validator_scope)
    if (
        input_event is None
        or input_event.kind != "param"
        or input_event.conditional
        or input_event.unproven
        or input_event.escape
    ):
        _refuse(f"validator {func.name!r} rebinds its input argument")
    evidence: list[str] = []
    body = [
        statement
        for statement in func.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    loop_index = next(
        (index for index, statement in enumerate(body) if isinstance(statement, ast.For)),
        None,
    )
    if loop_index is None:
        _refuse(f"validator {func.name!r} has no normalization loop")
    loop = body[loop_index]
    if not isinstance(loop, ast.For) or not isinstance(loop.target, ast.Name):
        _refuse(f"validator {func.name!r} loop target is not a simple name")
    if not (isinstance(loop.iter, ast.Name) and loop.iter.id == input_name):
        _refuse(f"validator {func.name!r} does not iterate its own argument")
    raw_name = loop.target.id
    accumulator: str | None = None
    code_name: str | None = None
    guard_evidence: set[str] | None = None
    loop_body = [statement for statement in loop.body]
    if len(loop_body) != 3:
        _refuse(f"validator {func.name!r} loop body is not the proven 3-statement shape")
    assignment = loop_body[0]
    if not isinstance(assignment, ast.Assign) or len(assignment.targets) != 1:
        _refuse(f"validator {func.name!r} missing the normalized-code assignment")
    if not isinstance(assignment.targets[0], ast.Name):
        _refuse(f"validator {func.name!r} normalized-code target is not a name")
    code_name = assignment.targets[0].id
    zfill_call = assignment.value
    strip_call = (
        zfill_call.func.value if isinstance(zfill_call, ast.Call) else None
    )
    str_call = strip_call.func.value if isinstance(strip_call, ast.Call) else None
    if not (
        isinstance(zfill_call, ast.Call)
        and isinstance(zfill_call.func, ast.Attribute)
        and zfill_call.func.attr == "zfill"
        and len(zfill_call.args) == 1
        and isinstance(zfill_call.args[0], ast.Constant)
        and zfill_call.args[0].value == 6
        and not zfill_call.keywords
        and isinstance(strip_call, ast.Call)
        and isinstance(strip_call.func, ast.Attribute)
        and strip_call.func.attr == "strip"
        and not strip_call.args
        and not strip_call.keywords
        and isinstance(str_call, ast.Call)
        and isinstance(str_call.func, ast.Name)
        and str_call.func.id == "str"
        and len(str_call.args) == 1
        and not str_call.keywords
        and isinstance(str_call.args[0], ast.Name)
        and str_call.args[0].id == raw_name
    ):
        _refuse(
            f"validator {func.name!r} does not normalize via str(raw).strip().zfill(6)"
        )
    evidence.append(f"{code_name} = str({raw_name}).strip().zfill(6)")
    guard = loop_body[1]
    if not isinstance(guard, ast.If):
        _refuse(f"validator {func.name!r} missing the digit/length guard")
    if guard.orelse:
        _refuse(
            f"validator {func.name!r} guard has an else branch that can pollute values"
        )
    if len(guard.body) != 1 or not isinstance(guard.body[0], ast.Raise):
        _refuse(f"validator {func.name!r} guard does not reject with raise")
    guard_evidence = _guard_checks(guard.test, code_name)
    if guard_evidence is None:
        _refuse(
            f"validator {func.name!r} guard does not prove both digit and 6-char checks"
        )
    if isinstance(guard.test, ast.BoolOp) and isinstance(guard.test.op, ast.And):
        _refuse(f"validator {func.name!r} guard rejects with AND instead of OR")
    evidence.append("guard: " + " or ".join(sorted(guard_evidence)) + " -> raise")
    append_statement = loop_body[2]
    if not (
        isinstance(append_statement, ast.Expr)
        and isinstance(append_statement.value, ast.Call)
        and isinstance(append_statement.value.func, ast.Attribute)
        and append_statement.value.func.attr == "append"
        and isinstance(append_statement.value.func.value, ast.Name)
        and len(append_statement.value.args) == 1
        and isinstance(append_statement.value.args[0], ast.Name)
        and append_statement.value.args[0].id == code_name
    ):
        _refuse(f"validator {func.name!r} does not append the guarded value")
    accumulator = append_statement.value.func.value.id
    evidence.append(f"{accumulator}.append({code_name})")
    append_sites = [
        node
        for node in ast.walk(func)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "append"
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.value.id == accumulator
    ]
    if len(append_sites) != 1:
        _refuse(f"validator {func.name!r} appends outside the guarded loop")
    returns = [node for node in ast.walk(func) if isinstance(node, ast.Return)]
    if len(returns) > 2:
        _refuse(f"validator {func.name!r} has more than one guarded/default return")
    if len(body[:loop_index]) > 2:
        _refuse(f"validator {func.name!r} has too many pre-loop statements")
    # Statements before the loop: empty accumulator and (optionally) a default.
    for statement in body[:loop_index]:
        if isinstance(statement, ast.Assign):
            initializes_accumulator = (
                isinstance(statement.value, ast.List)
                and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name)
                and statement.targets[0].id == accumulator
                and not statement.value.elts
            )
            if initializes_accumulator:
                continue
            _refuse(f"validator {func.name!r} has an unproven pre-loop assignment")
        if (
            isinstance(statement, ast.AnnAssign)
            and isinstance(statement.target, ast.Name)
            and isinstance(statement.value, ast.List)
            and not statement.value.elts
            and statement.target.id == accumulator
        ):
            continue
        if isinstance(statement, ast.If):
            if statement.orelse:
                _refuse(f"validator {func.name!r} pre-loop default has an else branch")
            if not (
                isinstance(statement.test, ast.UnaryOp)
                and isinstance(statement.test.op, ast.Not)
                and isinstance(statement.test.operand, ast.Name)
                and statement.test.operand.id == input_name
            ):
                _refuse(f"validator {func.name!r} pre-loop guard is not (not input)")
            if len(statement.body) != 1 or not isinstance(statement.body[0], ast.Return):
                _refuse(f"validator {func.name!r} pre-loop default is not a simple return")
            returned = statement.body[0].value
            if isinstance(returned, ast.List) and not returned.elts:
                evidence.append("empty input defaults to an empty list")
                continue
            constants = _six_digit_constants(returned) if returned is not None else None
            if constants is None:
                _refuse(
                    f"validator {func.name!r} default return is not a constant 6-digit list"
                )
            evidence.append(f"empty input defaults to {constants!r}")
            continue
        _refuse(f"validator {func.name!r} has an unproven pre-loop statement")
    if len(body) != loop_index + 2:
        _refuse(f"validator {func.name!r} has statements outside loop+return")
    returned = body[-1]
    if not isinstance(returned, ast.Return) or returned.value is None:
        _refuse(f"validator {func.name!r} does not end with a return")
    expression = returned.value
    wrappers: list[str] = []
    while isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name):
        wrapper = expression.func.id
        if wrapper not in {"sorted", "set", "list"} or len(expression.args) != 1:
            _refuse(f"validator {func.name!r} return wrapper {wrapper!r} is not proven")
        wrappers.append(wrapper)
        expression = expression.args[0]
    if not (isinstance(expression, ast.Name) and expression.id == accumulator):
        _refuse(f"validator {func.name!r} does not return the validated list")
    return evidence


@dataclass(frozen=True)
class _ParsedUpdateTarget:
    """Structured UPDATE target fact; never an authorization claim."""

    table: str
    schema: str | None
    evidence: tuple[str, ...]


_UPDATE_RESERVED = frozenset({
    "set", "where", "from", "select", "values", "into", "update", "delete",
    "returning", "as", "on", "join", "union", "insert", "using",
})
_UPDATE_FORBIDDEN_CLAUSES = frozenset({
    "select", "insert", "update", "delete", "union", "intersect", "except",
    "values", "into", "returning", "on", "conflict", "do", "set",
    "group", "order", "limit", "offset", "having", "window", "qualify",
    "join", "where", "from",
})
_STATEMENT_TAIL_CLAUSES = frozenset({
    "select", "insert", "update", "delete", "union", "intersect", "except",
    "values", "into", "returning", "on", "conflict", "do", "set",
    "group", "order", "limit", "offset", "having", "window", "qualify",
    "join",
})


def _safe_module_constant_statement(
    evaluator: _LiteralEvaluator, name: str,
) -> ast.Assign | ast.AnnAssign | None:
    """The sole gated module-literal binding for a symbol, or None."""
    inventory = evaluator.inventory
    statement = evaluator.constants.get(name)
    if statement is None or statement.value is None:
        return None
    event = _single_event(inventory, name, inventory.module_scope_id)
    if (
        event is None
        or event.kind not in {"assign", "ann_assign"}
        or not _event_matches(event, statement)
        or event.conditional
        or event.unproven
        or event.escape
    ):
        return None
    native_namespaces = {"module_dict", "builtins", "builtins_dict", "sys.modules"}
    for mutation in inventory.mutations():
        if mutation.name is not None and mutation.name != name:
            continue
        if mutation.native or mutation.namespace in native_namespaces:
            return None
    return statement


def _render_symbolic_sql(
    evaluator: _LiteralEvaluator, expression: ast.expr, seen: frozenset[str], depth: int = 0,
) -> str | None:
    """Render literal chunks with an opaque ``?`` for every unresolved value.

    The placeholder keeps the syntactic slot (so a table name or SET value is
    still a single opaque token) while module literal constants are expanded.
    """
    if depth > 10:
        return None
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return expression.value
    if isinstance(expression, ast.JoinedStr):
        parts: list[str] = []
        for part in expression.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(part.value)
                continue
            if isinstance(part, ast.FormattedValue):
                rendered = _render_symbolic_sql(
                    evaluator, part.value, seen, depth + 1
                )
                parts.append(rendered if rendered is not None else "?")
                continue
            return None
        return "".join(parts)
    if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
        left = _render_symbolic_sql(evaluator, expression.left, seen, depth + 1)
        right = _render_symbolic_sql(evaluator, expression.right, seen, depth + 1)
        if left is None or right is None:
            return None
        return left + right
    if (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Attribute)
        and expression.func.attr in {"strip", "lstrip", "rstrip"}
        and not expression.args
        and not expression.keywords
    ):
        return _render_symbolic_sql(evaluator, expression.func.value, seen, depth + 1)
    if isinstance(expression, ast.Name):
        if expression.id in seen:
            return None
        statement = _safe_module_constant_statement(evaluator, expression.id)
        if statement is None:
            return "?"
        return _render_symbolic_sql(
            evaluator, statement.value, seen | {expression.id}, depth + 1
        )
    return None


def _validate_set_assignments(
    tokens: list[_Token], start: int, boundary: int,
) -> int:
    """Prove comma-separated SET assignments: column(s) = non-empty expression."""
    if start >= boundary:
        return 0
    depth = 0
    segment: list[_Token] = []
    segments: list[list[_Token]] = []
    index = start
    while index < boundary:
        token = tokens[index]
        if token.kind == "punct":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
                if depth < 0:
                    return 0
            elif token.text == "," and depth == 0:
                segments.append(segment)
                segment = []
                index += 1
                continue
        segment.append(token)
        index += 1
    if depth != 0:
        return 0
    segments.append(segment)
    if not segments or not any(segments):
        return 0
    for assignment in segments:
        if not assignment:
            return 0
        first = assignment[0]
        if first.kind not in {"word", "ident"}:
            return 0
        if first.kind == "word" and _fold(first) in _UPDATE_RESERVED:
            return 0
        position = 1
        while (
            position + 1 < len(assignment)
            and assignment[position].kind == "punct"
            and assignment[position].text == "."
        ):
            if assignment[position + 1].kind not in {"word", "ident"}:
                return 0
            position += 2
        if (
            position >= len(assignment)
            or assignment[position].kind != "punct"
            or assignment[position].text != "="
        ):
            return 0
        rhs = assignment[position + 1:]
        if not rhs:
            return 0
        inner = 0
        for token in rhs:
            if token.kind == "punct":
                if token.text == "(":
                    inner += 1
                elif token.text == ")":
                    inner -= 1
                    if inner < 0:
                        return 0
                elif token.text == "=" and inner == 0:
                    return 0
            elif token.kind == "word" and _fold(token) in _UPDATE_FORBIDDEN_CLAUSES:
                return 0
        if inner != 0:
            return 0
        last = rhs[-1]
        if last.kind == "punct" and last.text in {
            "=", "<", ">", "!", "+", "-", "/", "*", "%", "|", "&", ",", ".",
        }:
            return 0
    return len(segments)


def _validate_where_predicate(tokens: list[_Token], where_index: int) -> bool:
    """Require a real bounded filter: column relation with non-empty operands."""
    body = tokens[where_index + 1:]
    if not body:
        return False
    conjuncts: list[list[_Token]] = []
    current: list[_Token] = []
    depth = 0
    between_pending = 0
    for token in body:
        if token.kind == "punct":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
                if depth < 0:
                    return False
            current.append(token)
            continue
        if depth == 0 and token.kind == "word":
            fold = _fold(token)
            if fold in {"and", "or"}:
                if fold == "and" and between_pending > 0:
                    between_pending -= 1
                    current.append(token)
                    continue
                if not current:
                    return False
                conjuncts.append(current)
                current = []
                continue
            if fold == "between":
                between_pending += 1
        current.append(token)
    if depth != 0 or not current:
        return False
    conjuncts.append(current)
    trailing_punct = {"=", "<", ">", "!", "+", "-", "*", "/", "%", "|", "&", ".", ","}
    trailing_words = {"and", "or", "between", "in", "is", "like", "ilike", "not"}
    for conjunct in conjuncts:
        inner = 0
        has_relation = False
        has_column = False
        seen_relation = False
        operand_before = False
        operand_after = False
        previous_operand = False
        for token in conjunct:
            if token.kind == "punct":
                if token.text == "," and inner == 0:
                    return False
                if token.text == "(":
                    inner += 1
                    previous_operand = False
                    if seen_relation:
                        operand_after = True
                    else:
                        operand_before = True
                elif token.text == ")":
                    inner -= 1
                    if inner < 0:
                        return False
                    previous_operand = True
                    if seen_relation:
                        operand_after = True
                    else:
                        operand_before = True
                elif inner == 0 and token.text in {"=", "<", ">", "!"}:
                    if not operand_before:
                        return False
                    has_relation = True
                    seen_relation = True
                    operand_after = False
                    previous_operand = False
                elif inner == 0 and token.text == "?":
                    if previous_operand:
                        return False
                    previous_operand = True
                    if seen_relation:
                        operand_after = True
                    else:
                        operand_before = True
                elif inner == 0 and seen_relation:
                    operand_after = True
                    previous_operand = False
                elif inner == 0:
                    operand_before = True
                    previous_operand = False
                continue
            if token.kind in {"string", "number"}:
                if inner == 0 and previous_operand:
                    return False
                if inner == 0:
                    previous_operand = True
                if seen_relation:
                    operand_after = True
                else:
                    operand_before = True
                continue
            if token.kind != "word":
                continue
            fold = _fold(token)
            if inner == 0 and fold in _UPDATE_FORBIDDEN_CLAUSES:
                return False
            if inner == 0 and fold in {"and", "or"}:
                previous_operand = False
                continue
            if inner == 0 and fold in _UPDATE_RELATION_WORDS:
                if not operand_before:
                    return False
                has_relation = True
                seen_relation = True
                operand_after = False
                previous_operand = False
                continue
            if fold in {"not", "date", "timestamp", "interval"}:
                previous_operand = False
                continue
            if inner == 0 and previous_operand:
                return False
            if inner == 0:
                previous_operand = True
            if fold in _PREDICATE_VALUE_WORDS or fold in _TOP_LEVEL_KEYWORDS:
                if seen_relation:
                    operand_after = True
                else:
                    operand_before = True
                continue
            has_column = True
            if seen_relation:
                operand_after = True
            else:
                operand_before = True
        if not has_relation or not has_column or not operand_after:
            return False
        last = conjunct[-1]
        if last.kind == "punct" and last.text in trailing_punct:
            return False
        if last.kind == "word" and _fold(last) in trailing_words:
            return False
    return True


_UPDATE_RELATION_WORDS = frozenset({"is", "in", "like", "ilike", "between"})
_PREDICATE_VALUE_WORDS = frozenset({
    "null", "true", "false", "date", "timestamp", "interval", "current_date",
    "current_timestamp", "case", "when", "then", "else", "end", "asc", "desc",
})


def _parse_update_base_sql(
    sql: str, *, allow_terminal_semicolon: bool = False,
) -> _ParsedUpdateTarget | None:
    """Parse one true UPDATE statement, its real target and top-level WHERE."""
    try:
        tokens = _lex_sql(sql)
    except _Refused:
        return None
    semicolons = [
        index
        for index, token in enumerate(tokens)
        if token.kind == "punct" and token.text == ";"
    ]
    if semicolons:
        if (
            not allow_terminal_semicolon
            or len(semicolons) != 1
            or semicolons[0] != len(tokens) - 1
        ):
            return None
        tokens = tokens[:-1]
    if not tokens or tokens[0].kind != "word" or _fold(tokens[0]) != "update":
        return None

    def identifier(index: int) -> int | None:
        if index >= len(tokens) or tokens[index].kind not in {"word", "ident"}:
            return None
        if tokens[index].kind == "word" and _fold(tokens[index]) in _UPDATE_RESERVED:
            return None
        return index + 1

    cursor = identifier(1)
    if cursor is None:
        return None
    schema = "main"
    explicit_schema = False
    table = tokens[1].text
    if (
        cursor < len(tokens)
        and tokens[cursor].kind == "punct"
        and tokens[cursor].text == "."
    ):
        explicit_schema = True
        if table.casefold() != "main":
            return None
        cursor = identifier(cursor + 1)
        if cursor is None:
            return None
        table = tokens[cursor - 1].text
        if (
            cursor < len(tokens)
            and tokens[cursor].kind == "punct"
            and tokens[cursor].text == "."
        ):
            return None
    if cursor < len(tokens) and tokens[cursor].kind == "word" and _fold(tokens[cursor]) == "as":
        cursor = identifier(cursor + 1)
        if cursor is None:
            return None
    elif cursor < len(tokens) and tokens[cursor].kind in {"word", "ident"} and not (
        tokens[cursor].kind == "word" and _fold(tokens[cursor]) in _UPDATE_RESERVED
    ):
        cursor += 1
    if (
        cursor >= len(tokens)
        or tokens[cursor].kind != "word"
        or _fold(tokens[cursor]) != "set"
    ):
        return None
    cursor += 1
    depth = 0
    from_index: int | None = None
    where_index: int | None = None
    for index in range(cursor, len(tokens)):
        token = tokens[index]
        if token.kind == "punct":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
                if depth < 0:
                    return None
            continue
        if depth != 0 or token.kind != "word":
            continue
        fold = _fold(token)
        if fold in _STATEMENT_TAIL_CLAUSES:
            return None
        if fold == "from" and from_index is None and where_index is None:
            from_index = index
        elif fold == "where" and where_index is None:
            where_index = index
    if depth != 0 or where_index is None or where_index == len(tokens) - 1:
        return None
    if from_index is not None and from_index > where_index:
        return None
    boundary = from_index if from_index is not None else where_index
    assignment_count = _validate_set_assignments(tokens, cursor, boundary)
    if assignment_count <= 0:
        return None
    if from_index is not None:
        saw_source = False
        index = from_index + 1
        while index < where_index:
            token = tokens[index]
            if token.kind == "punct" and token.text in {".", ","}:
                index += 1
                continue
            if token.kind == "word" and _fold(token) == "as":
                index += 1
                continue
            if token.kind in {"word", "ident"} and not (
                token.kind == "word" and _fold(token) in _UPDATE_RESERVED
            ):
                saw_source = True
                index += 1
                continue
            return None
        if not saw_source:
            return None
    predicate_forbidden = _UPDATE_FORBIDDEN_CLAUSES | {"from", "where", "join"}
    for token in tokens[where_index + 1:]:
        if token.kind == "word" and _fold(token) in predicate_forbidden:
            return None
    if not _validate_where_predicate(tokens, where_index):
        return None
    qualified = f"main.{table}" if explicit_schema else table
    return _ParsedUpdateTarget(
        table=table,
        schema=schema,
        evidence=(
            f"single UPDATE target {qualified}",
            f"SET assignments: {assignment_count}",
            "top-level WHERE predicate with column relation",
        ),
    )


def native_sql_syntax_ok(sql: str) -> bool | Unsupported:
    """Parse-only syntax oracle on a private lazy ``:memory:`` DuckDB connection.

    Only ``extract_statements`` is used; the connection is closed immediately and
    no SQL is ever executed.  A syntax error yields ``False``; an unavailable
    duckdb/connection/probe failure yields ``Unsupported``.  This oracle proves
    syntax only: it never authorizes tables, rows, filters or writes.
    """
    try:
        import duckdb
    except Exception as error:  # pragma: no cover - dependency availability
        return Unsupported(f"native parser unavailable: {error!r}")
    connection = None
    try:
        try:
            connection = duckdb.connect(":memory:")
        except Exception as error:
            return Unsupported(f"native :memory: connection failed: {error!r}")
        try:
            statements = connection.extract_statements(sql)
        except duckdb.Error:
            return False
        except Exception as error:
            return Unsupported(f"native parser probe failed: {error!r}")
        return len(statements) == 1
    finally:
        if connection is not None:
            with contextlib.suppress(Exception):
                connection.close()


def _simulate_base_sql(
    evaluator: _LiteralEvaluator,
    expression: ast.expr,
    seen: frozenset[str] = frozenset(),
) -> tuple[str, str] | None:
    """Simulate the real literal/base call chain on the rendered base string."""
    if isinstance(expression, ast.Name):
        if expression.id in seen:
            return None
        statement = _safe_module_constant_statement(evaluator, expression.id)
        if statement is None or statement.value is None:
            return None
        rendered = _render_symbolic_sql(
            evaluator, statement.value, seen | {expression.id}
        )
        if rendered is None:
            return None
        return expression.id, rendered
    if (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Attribute)
        and expression.func.attr in {"rstrip", "strip", "lstrip"}
        and not expression.keywords
        and len(expression.args) <= 1
    ):
        argument: str | None = None
        if expression.args:
            node = expression.args[0]
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                return None
            argument = node.value
        inner = _simulate_base_sql(evaluator, expression.func.value, seen)
        if inner is None:
            return None
        root, text = inner
        try:
            method = getattr(text, expression.func.attr)
            simulated = method() if argument is None else method(argument)
        except Exception:
            return None
        return root, simulated
    return None


def _validator_binding(
    func: ast.FunctionDef,
    candidate_name: str,
) -> tuple[str, list[str]] | None:
    """Find `name = validator(<own parameter>)` and prove the validator body."""
    parameters = {argument.arg for argument in func.args.args}
    for statement in func.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        if not isinstance(statement.targets[0], ast.Name):
            continue
        if statement.targets[0].id != candidate_name:
            continue
        value = statement.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and len(value.args) == 1
            and not value.keywords
            and isinstance(value.args[0], ast.Name)
            and value.args[0].id in parameters
        ):
            return None
        return value.func.id, [value.args[0].id]
    return None


def _find_in_join(
    func: ast.FunctionDef, join_target: str,
) -> tuple[str, str, str] | None:
    """Find `join_target = <separator>.join(f"'{code}'" for code in <iterable>)`."""
    for statement in func.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        if not isinstance(statement.targets[0], ast.Name):
            continue
        if statement.targets[0].id != join_target:
            continue
        value = statement.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "join"
            and isinstance(value.func.value, ast.Constant)
            and isinstance(value.func.value.value, str)
            and len(value.args) == 1
            and not value.keywords
        ):
            return None
        generator = value.args[0]
        if not isinstance(generator, ast.GeneratorExp) or len(generator.generators) != 1:
            return None
        if generator.generators[0].ifs or not isinstance(generator.generators[0].target, ast.Name):
            return None
        iterable = generator.generators[0].iter
        if not isinstance(iterable, ast.Name):
            return None
        element = generator.elt
        if not isinstance(element, ast.JoinedStr) or len(element.values) != 3:
            return None
        first, middle, last = element.values
        if not (
            isinstance(first, ast.Constant)
            and first.value == "'"
            and isinstance(middle, ast.FormattedValue)
            and middle.conversion in {-1, ord("s")}
            and isinstance(middle.value, ast.Name)
            and middle.value.id == generator.generators[0].target.id
            and isinstance(last, ast.Constant)
            and last.value == "'"
        ):
            return None
        return value.func.value.value, iterable.id, generator.generators[0].target.id
    return None


def _open_comment_at_end(sql: str) -> str | None:
    """Return 'line'/'block' when the string ends inside a comment."""
    index = 0
    length = len(sql)
    while index < length:
        character = sql[index]
        if character == "'":
            index += 1
            while index < length:
                if sql[index] == "'":
                    if index + 1 < length and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if character == '"':
            index += 1
            while index < length:
                if sql[index] == '"':
                    if index + 1 < length and sql[index + 1] == '"':
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index)
            if newline < 0:
                return "line"
            index = newline + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            if end < 0:
                return "block"
            index = end + 2
            continue
        index += 1
    return None


def _formed_suffix_is_live_predicate(sql: str, column: str) -> bool:
    """The actual formed SQL ends with exactly AND <column> IN (two codes)."""
    try:
        tokens = _lex_sql(sql)
    except _Refused:
        return False
    depth = 0
    last_and: int | None = None
    for index, token in enumerate(tokens):
        if token.kind == "punct":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
                if depth < 0:
                    return False
            elif depth == 0 and token.text == ";":
                return False
        elif depth == 0 and token.kind == "word" and _fold(token) == "and":
            last_and = index
    if depth != 0 or last_and is None:
        return False
    tail = tokens[last_and:]
    position = 1
    column_chunks: list[str] = []
    while position < len(tail):
        token = tail[position]
        if token.kind == "word" and _fold(token) == "in":
            break
        column_chunks.append(token.text)
        position += 1
    if position >= len(tail) or "".join(column_chunks).casefold() != column.casefold():
        return False
    position += 1
    if (
        position >= len(tail)
        or tail[position].kind != "punct"
        or tail[position].text != "("
    ):
        return False
    position += 1
    codes: list[str] = []
    closed = False
    while position < len(tail):
        token = tail[position]
        if token.kind == "string":
            codes.append(token.text)
            position += 1
            continue
        if token.kind == "punct" and token.text == ",":
            position += 1
            continue
        if token.kind == "punct" and token.text == ")":
            closed = True
            position += 1
            break
        return False
    return closed and position == len(tail) and codes == ["601318", "601628"]


def _find_and_suffix(
    func: ast.FunctionDef,
    join_target: str,
    evaluator: _LiteralEvaluator,
    separator: str,
) -> tuple[str, str, str, _ParsedUpdateTarget] | None:
    """Find `base + f"... AND <column> IN ({join_target})"` as the final return."""
    for statement in func.body[-1:]:
        if not isinstance(statement, ast.Return) or statement.value is None:
            continue
        value = statement.value
        if not (isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add)):
            continue
        base, suffix = value.left, value.right
        suffix_parts = suffix.values if isinstance(suffix, ast.JoinedStr) else None
        if suffix_parts is None:
            continue
        literal_chunks: list[str] = []
        references: list[str] = []
        for part in suffix_parts:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                literal_chunks.append(part.value)
                continue
            if isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name):
                references.append(part.value.id)
                continue
            return None
        if references != [join_target] or len(literal_chunks) != 2:
            return None
        prefix, closing = literal_chunks
        if closing.strip() != ")":
            return None
        matched = _IN_PREFIX.match(prefix)
        if matched is None:
            return None
        column = matched.group("column")
        if column.casefold() != "stock_code" and not column.casefold().endswith(".stock_code"):
            return None
        simulated = _simulate_base_sql(evaluator, base)
        if simulated is None:
            return None
        base_constant, base_sql = simulated
        target = _parse_update_base_sql(base_sql)
        if target is None:
            return None
        if native_sql_syntax_ok(base_sql) is not True:
            return None
        open_comment = _open_comment_at_end(base_sql)
        if open_comment == "block":
            return None
        if open_comment == "line" and not prefix.startswith(("\n", "\r")):
            return None
        inner_codes = separator.join(f"'{code}'" for code in ("601318", "601628"))
        formed_sql = base_sql + prefix + inner_codes + closing
        if not _formed_suffix_is_live_predicate(formed_sql, column):
            return None
        formed_target = _parse_update_base_sql(formed_sql)
        if formed_target is None or (
            formed_target.table,
            formed_target.schema,
        ) != (target.table, target.schema):
            return None
        if native_sql_syntax_ok(formed_sql) is not True:
            return None
        return base_constant, column, f"{prefix}{{{join_target}}}{closing}", target
    return None


def _statement_always_returns(statement: ast.stmt) -> bool:
    if isinstance(statement, ast.Return):
        return True
    if isinstance(statement, ast.If):
        return (
            any(_statement_always_returns(item) for item in statement.body)
            and any(_statement_always_returns(item) for item in statement.orelse)
        )
    return False


def _safe_early_return(
    expression: ast.expr, evaluator: _LiteralEvaluator, base_constant: str,
) -> bool:
    """A reachable early return must emit the same base SQL constant."""
    return (
        isinstance(expression, ast.Name)
        and expression.id == base_constant
        and expression.id in evaluator.constants
    )


_BOOTSTRAP_REGISTRY_ATTRS = frozenset({
    "path", "meta_path", "path_hooks", "path_importer_cache", "modules",
    "__dict__", "addaudithook", "settrace", "setprofile", "_getframe", "audit",
})
_BOOTSTRAP_REFLECT_CALLS = frozenset({
    "eval", "exec", "compile", "__import__", "getattr", "setattr", "delattr",
    "globals", "locals", "vars", "breakpoint", "import_module",
})
_BOOTSTRAP_REFLECT_ATTRS = frozenset({
    "__import__", "import_module", "find_spec", "reload", "module_from_spec",
    "spec_from_file_location", "spec_from_loader", "settrace", "setprofile",
    "_getframe", "addaudithook",
})
_BOOTSTRAP_FORBIDDEN_IMPORT_ROOTS = frozenset({
    "sys", "pathlib", "builtins", "inspect", "ctypes", "import" + "lib",
})
_BOOTSTRAP_ALLOWED_UNPROVEN = frozenset({
    "conditional_binding_unresolved", "dynamic_namespace_key",
})


@dataclass(frozen=True)
class _BootstrapFacts:
    """Structural result of one module canonical sys.path bootstrap check.

    present is True for any bootstrap-looking context, problem carries the
    refusal reason with the original node line, guard_if is the exact verified
    bootstrap statement and node_ids are the original AST node ids inside it
    (for consumers that need the same benign-node identity).
    """

    present: bool
    problem: str | None
    guard_if: ast.If | None
    node_ids: frozenset[int]


def _bootstrap_guard_if_ok(node: ast.If) -> bool:
    if node.orelse:
        return False
    test = node.test
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.NotIn)
        and len(test.comparators) == 1
    ):
        return False
    left = test.left
    if not (
        isinstance(left, ast.Call)
        and isinstance(left.func, ast.Name)
        and left.func.id == "str"
        and len(left.args) == 1
        and not left.keywords
        and isinstance(left.args[0], ast.Name)
        and left.args[0].id == "PROJECT_ROOT"
    ):
        return False
    right = test.comparators[0]
    if not (
        isinstance(right, ast.Attribute)
        and right.attr == "path"
        and isinstance(right.value, ast.Name)
        and right.value.id == "sys"
    ):
        return False
    if len(node.body) != 1 or not isinstance(node.body[0], ast.Expr):
        return False
    call = node.body[0].value
    if not (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "insert"
        and isinstance(call.func.value, ast.Attribute)
        and call.func.value.attr == "path"
        and isinstance(call.func.value.value, ast.Name)
        and call.func.value.value.id == "sys"
        and len(call.args) == 2
        and not call.keywords
    ):
        return False
    if not (
        isinstance(call.args[0], ast.Constant)
        and type(call.args[0].value) is int
        and call.args[0].value == 0
    ):
        return False
    second = call.args[1]
    return (
        isinstance(second, ast.Call)
        and isinstance(second.func, ast.Name)
        and second.func.id == "str"
        and len(second.args) == 1
        and not second.keywords
        and isinstance(second.args[0], ast.Name)
        and second.args[0].id == "PROJECT_ROOT"
    )


def _file_root_path_expr_ok(expr: ast.expr | None) -> bool:
    """Exactly Path(__file__).resolve().parents[1] with literal parent 1."""
    if not isinstance(expr, ast.Subscript):
        return False
    if not isinstance(expr.slice, ast.Constant):
        return False
    if type(expr.slice.value) is not int or expr.slice.value != 1:
        return False
    parent = expr.value
    if not (isinstance(parent, ast.Attribute) and parent.attr == "parents"):
        return False
    resolved = parent.value
    if not isinstance(resolved, ast.Call) or resolved.args or resolved.keywords:
        return False
    if not (
        isinstance(resolved.func, ast.Attribute)
        and resolved.func.attr == "resolve"
    ):
        return False
    path_call = resolved.func.value
    return (
        isinstance(path_call, ast.Call)
        and len(path_call.args) == 1
        and not path_call.keywords
        and isinstance(path_call.func, ast.Name)
        and path_call.func.id == "Path"
        and isinstance(path_call.args[0], ast.Name)
        and path_call.args[0].id == "__file__"
    )


def _bootstrap_like(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "PROJECT_ROOT":
            return True
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "sys"
            and node.attr in _BOOTSTRAP_REGISTRY_ATTRS
        ):
            return True
    return False


def _import_local_names(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.asname or alias.name.split(".")[0] for alias in node.names]
    return [alias.asname or alias.name for alias in node.names]


def _bare_alias_names(expr: ast.expr | None, names: frozenset[str]) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in names
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return any(_bare_alias_names(item, names) for item in expr.elts)
    if isinstance(expr, ast.IfExp):
        return _bare_alias_names(expr.body, names) or _bare_alias_names(
            expr.orelse, names
        )
    if isinstance(expr, ast.BoolOp):
        return any(_bare_alias_names(item, names) for item in expr.values)
    return False


def _bootstrap_parents(tree: ast.Module) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


def _bootstrap_reject(line: int | None, detail: str) -> str:
    where = f" at line {line}" if line is not None else ""
    return f"canonical bootstrap rejected{where}: {detail}"


_CRITICAL_BOOTSTRAP_NAMES = frozenset({
    "normalize_codes", "build_update_sql", "sys", "Path", "PROJECT_ROOT",
    "__file__",
})
_BENIGN_META_ATTRS = frozenset({
    "__name__", "__doc__", "__qualname__", "__module__",
})
_HARD_REFLECT_ATTRS = frozenset({
    "__setattr__", "__delattr__", "__getattribute__", "__setitem__",
    "__delitem__", "__globals__", "__code__", "__defaults__", "__kwdefaults__",
    "__closure__", "__builtins__",
})
_CONDITIONAL_REFLECT_ATTRS = frozenset({
    "__dict__", "__class__", "__mro__", "__bases__", "__subclasses__",
    "__call__", "__reduce__", "__reduce_ex__", "__init__", "__new__",
    "__getstate__", "__setstate__",
})
_REFLECT_CALL_NAMES = frozenset({
    "eval", "exec", "compile", "__import__", "getattr", "setattr", "delattr",
    "globals", "locals", "vars", "breakpoint",
})
_REFLECTION_MUTATION_ATTRS = frozenset({
    "__setattr__", "__delattr__", "__getattribute__", "__setitem__",
    "__delitem__",
})
_REFLECTION_CALL_ATTRS = _REFLECTION_MUTATION_ATTRS | frozenset({
    "__import__", "import_module", "find_spec", "reload", "module_from_spec",
    "spec_from_file_location", "spec_from_loader", "exec_module", "load_module",
    "create_module", "addaudithook", "settrace", "setprofile", "_getframe",
})
_REFLECTION_IMPORT_ROOTS = frozenset({
    "builtins", "inspect", "ctypes", "import" + "lib",
})


def _plain_chain_root(expr: ast.expr) -> str | None:
    """Root Name of an attribute chain, stopping at calls/subscripts."""
    while isinstance(expr, ast.Attribute):
        expr = expr.value
    return expr.id if isinstance(expr, ast.Name) else None


def _critical_carrier(expr: ast.expr, carriers: frozenset[str] | set[str]) -> str | None:
    """Describe how an expression carries a protected name/object, if at all."""
    if isinstance(expr, ast.Name):
        return expr.id if expr.id in carriers else None
    if isinstance(expr, ast.Attribute):
        root = _plain_chain_root(expr)
        if root in carriers:
            if expr.attr in _BENIGN_META_ATTRS:
                return None
            return f"{root}.{expr.attr}"
        return None
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        for item in expr.elts:
            found = _critical_carrier(item, carriers)
            if found is not None:
                return found
        return None
    if isinstance(expr, ast.Dict):
        for item in expr.values:
            found = _critical_carrier(item, carriers)
            if found is not None:
                return found
        return None
    if isinstance(expr, ast.IfExp):
        return _critical_carrier(expr.body, carriers) or _critical_carrier(
            expr.orelse, carriers
        )
    if isinstance(expr, ast.BoolOp):
        for item in expr.values:
            found = _critical_carrier(item, carriers)
            if found is not None:
                return found
        return None
    if isinstance(expr, ast.Subscript):
        return _critical_carrier(expr.value, carriers)
    if isinstance(expr, (ast.Starred, ast.Await)):
        return _critical_carrier(expr.value, carriers)
    if isinstance(expr, ast.Lambda):
        return _critical_carrier(expr.body, carriers)
    return None


def _reflection_callable_kind(expr: ast.expr) -> str | None:
    """Classify an expression bound to a reflection callable, if any."""
    if isinstance(expr, ast.Name):
        return expr.id if expr.id in _REFLECT_CALL_NAMES else None
    if isinstance(expr, ast.Attribute):
        if expr.attr in _REFLECTION_CALL_ATTRS:
            return expr.attr
        if (
            expr.attr in _REFLECT_CALL_NAMES
            and isinstance(expr.value, ast.Name)
            and expr.value.id == "builtins"
        ):
            return expr.attr
    return None


def _is_canonical_import_node(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return (
            len(node.names) == 1
            and node.names[0].name == "sys"
            and node.names[0].asname is None
        )
    if isinstance(node, ast.ImportFrom):
        return (
            node.level == 0
            and node.module == "pathlib"
            and len(node.names) == 1
            and node.names[0].name == "Path"
            and node.names[0].asname is None
        )
    return False


def _proof_function_names(
    tree: ast.Module, function_name: str,
) -> tuple[set[str], dict[str, ast.FunctionDef], set[str]]:
    """Protected function names for one proof: target, fixes and called helpers."""
    top_defs = {
        node.name: node for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }
    names: set[str] = {function_name, "normalize_codes", "build_update_sql"}
    callees: set[str] = set()
    pending = [top_defs[name] for name in sorted(names) if name in top_defs]
    walked: set[str] = set()
    while pending:
        func = pending.pop()
        if func.name in walked:
            continue
        walked.add(func.name)
        for child in ast.walk(func):
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id in top_defs
            ):
                callee = child.func.id
                if callee not in names:
                    names.add(callee)
                    callees.add(callee)
                if callee not in walked:
                    pending.append(top_defs[callee])
    return names, top_defs, callees


def _proof_base_constants(tree: ast.Module, function_name: str) -> set[str]:
    """Module literal constants the target builder's base SQL text depends on."""
    module_assigns: dict[str, ast.Assign | ast.AnnAssign] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            module_assigns.setdefault(node.targets[0].id, node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            module_assigns.setdefault(node.target.id, node)
    roots: set[str] = set()
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name == function_name):
            continue
        for child in ast.walk(node):
            if not (isinstance(child, ast.Return) and child.value is not None):
                continue
            candidate = child.value
            if isinstance(candidate, ast.BinOp) and isinstance(candidate.op, ast.Add):
                candidate = candidate.left
            while (
                isinstance(candidate, ast.Call)
                and isinstance(candidate.func, ast.Attribute)
                and candidate.func.attr in {"rstrip", "strip", "lstrip"}
            ):
                candidate = candidate.func.value
            if isinstance(candidate, ast.Name) and candidate.id in module_assigns:
                roots.add(candidate.id)
    expanded: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in expanded:
            continue
        expanded.add(name)
        statement = module_assigns.get(name)
        if statement is None or statement.value is None:
            continue
        for child in ast.walk(statement.value):
            if (
                isinstance(child, ast.Name)
                and child.id in module_assigns
                and child.id not in expanded
            ):
                pending.append(child.id)
    return expanded


def _critical_rebind_problem(
    tree: ast.Module, function_name: str,
) -> tuple[int, str] | None:
    """Locate the real source node when a proof function or SQL constant rebinds."""
    inventory = BindingInventory(tree)
    module_scope = inventory.module_scope_id
    function_names, top_defs, callees = _proof_function_names(tree, function_name)
    constants = _proof_base_constants(tree, function_name)
    top_assigns: dict[str, ast.Assign | ast.AnnAssign] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            top_assigns.setdefault(node.targets[0].id, node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            top_assigns.setdefault(node.target.id, node)
    problems: list[tuple[int, int, str]] = []
    for name in sorted(function_names):
        expected = top_defs.get(name)
        events = [
            event
            for event in inventory.bindings(name, owner=module_scope)
            if event.value_binding or event.kind == "delete"
        ]
        offending = [
            event
            for event in events
            if not (
                expected is not None
                and event.kind == "def"
                and _event_matches(event, expected)
            )
        ]
        if not offending:
            continue
        if name == function_name:
            role = "builder"
        elif name == "normalize_codes" or name in callees:
            role = "validator"
        else:
            role = "proof function"
        for event in offending:
            escape = f" via {event.escape}" if event.escape else ""
            problems.append((
                event.line,
                event.column,
                f"{role} name {name!r} is rebound at line {event.line} by "
                f"{event.kind}{escape}; the proof requires one canonical "
                "top-level binding",
            ))
    for name in sorted(constants):
        expected = top_assigns.get(name)
        events = [
            event
            for event in inventory.bindings(name, owner=module_scope)
            if event.value_binding or event.kind == "delete"
        ]
        offending = [
            event
            for event in events
            if not (
                expected is not None
                and event.kind in {"assign", "ann_assign"}
                and _event_matches(event, expected)
            )
        ]
        for event in offending:
            escape = f" via {event.escape}" if event.escape else ""
            problems.append((
                event.line,
                event.column,
                f"SQL constant {name!r} is overwritten at line {event.line} "
                f"by {event.kind}{escape}; the base SQL requires one immutable "
                "module literal",
            ))
    if not problems:
        return None
    problems.sort(key=lambda item: (item[0], item[1]))
    line, _column, detail = problems[0]
    return line, detail


def _getattr_reflection_problem(
    call: ast.Call, carriers: frozenset[str] | set[str],
) -> str | None:
    if len(call.args) < 2:
        return "getattr with a missing attribute argument may read a dangerous member"
    target, attribute = call.args[0], call.args[1]
    carrier = _critical_carrier(target, carriers)
    attr_name = (
        attribute.value
        if isinstance(attribute, ast.Constant) and isinstance(attribute.value, str)
        else None
    )
    if attr_name is not None:
        if attr_name in _HARD_REFLECT_ATTRS or attr_name in _CONDITIONAL_REFLECT_ATTRS:
            return f"getattr(...) reads reflection attribute {attr_name!r}"
        if carrier is not None and attr_name not in _BENIGN_META_ATTRS:
            return f"getattr({carrier}, {attr_name!r}) escapes a critical carrier"
        return None
    if carrier is not None:
        return f"getattr({carrier}, <dynamic>) may read a dangerous attribute"
    return None


def _reflection_alias_problem(
    tree: ast.Module, critical_functions: set[str] | frozenset[str],
) -> tuple[int, str] | None:
    """Reject reflection calls and critical carrier aliases with real source lines."""
    carriers: set[str] = set(_CRITICAL_BOOTSTRAP_NAMES) | set(critical_functions)
    violations: list[tuple[int, int, int, str]] = []
    reflection_aliases: dict[str, str] = {}
    skip_attr_ids: set[int] = set()
    nodes = sorted(
        (node for node in ast.walk(tree) if hasattr(node, "lineno")),
        key=lambda node: (getattr(node, "lineno", 0), getattr(node, "col_offset", 0)),
    )
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if value is None:
                continue
            bound = [
                child.id
                for target in targets
                for child in ast.walk(target)
                if isinstance(child, ast.Name)
            ]
            if not bound:
                continue
            kind = _reflection_callable_kind(value)
            if kind is not None:
                skip_attr_ids.add(id(value))
                for name in bound:
                    reflection_aliases[name] = kind
                violations.append((
                    1, node.lineno, node.col_offset,
                    f"reflection callable alias {bound!r} = {kind!r} may patch "
                    "functions, globals or guard names",
                ))
                continue
            if isinstance(value, ast.Name) and value.id in reflection_aliases:
                for name in bound:
                    reflection_aliases[name] = reflection_aliases[value.id]
                violations.append((
                    1, node.lineno, node.col_offset,
                    f"reflection callable alias {bound!r} from "
                    f"{value.id!r} may patch functions, globals or guard names",
                ))
                continue
            carrier = _critical_carrier(value, carriers)
            if carrier is not None:
                for name in bound:
                    carriers.add(name)
                violations.append((
                    1, node.lineno, node.col_offset,
                    f"critical carrier alias {bound!r} from {carrier!r} escapes "
                    "the proof bootstrap/guard binding",
                ))
                continue
        elif isinstance(node, ast.For):
            carrier = _critical_carrier(node.iter, carriers)
            if carrier is not None:
                bound = [
                    child.id
                    for child in ast.walk(node.target)
                    if isinstance(child, ast.Name)
                ]
                for name in bound:
                    carriers.add(name)
                violations.append((
                    1, node.lineno, node.col_offset,
                    f"critical carrier alias {bound!r} from {carrier!r} escapes "
                    "the proof bootstrap/guard binding",
                ))
        elif isinstance(node, ast.Call):
            func = node.func
            kind: str | None = None
            call_target = (
                _critical_carrier(node.args[0], carriers)
                if node.args else None
            )
            if isinstance(func, ast.Attribute):
                if func.attr in _REFLECTION_CALL_ATTRS:
                    violations.append((
                        0, node.lineno, node.col_offset,
                        f"reflection call .{func.attr}()"
                        + (f" on {call_target}" if call_target else "")
                        + " may rewrite function code/globals or guard names",
                    ))
                elif (
                    func.attr in _REFLECT_CALL_NAMES
                    and _plain_chain_root(func) == "builtins"
                ):
                    violations.append((
                        0, node.lineno, node.col_offset,
                        f"reflection call builtins.{func.attr}() may patch "
                        "functions, globals or guard names",
                    ))
                continue
            if isinstance(func, ast.Name):
                kind = reflection_aliases.get(func.id)
                if kind is None and func.id in _REFLECT_CALL_NAMES:
                    kind = func.id
                if kind is None:
                    continue
                if kind == "getattr":
                    problem = _getattr_reflection_problem(node, carriers)
                    if problem is not None:
                        violations.append((0, node.lineno, node.col_offset, problem))
                else:
                    violations.append((
                        0, node.lineno, node.col_offset,
                        f"reflection/dynamic call {kind!r}"
                        + (f" on {call_target}" if call_target else "")
                        + " may patch functions, globals or guard names",
                    ))
        elif isinstance(node, ast.Attribute):
            if id(node) in skip_attr_ids:
                continue
            if node.attr in _HARD_REFLECT_ATTRS:
                violations.append((
                    0, node.lineno, node.col_offset,
                    f"reflection attribute {node.attr!r} may rewrite function "
                    "code, globals or guard names",
                ))
            elif node.attr in _CONDITIONAL_REFLECT_ATTRS:
                root = _plain_chain_root(node.value)
                if root in carriers or isinstance(node.ctx, (ast.Store, ast.Del)):
                    violations.append((
                        0, node.lineno, node.col_offset,
                        f"reflection attribute {node.attr!r} on "
                        f"{root or 'object'} may mutate namespaces",
                    ))
        elif isinstance(node, ast.Name) and node.id == "__builtins__":
            violations.append((
                0, node.lineno, node.col_offset,
                "reflection through __builtins__ may patch guard names",
            ))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            roots: list[str] = []
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif node.level == 0:
                roots = [(node.module or "").split(".")[0]]
            if any(root in _REFLECTION_IMPORT_ROOTS for root in roots):
                violations.append((
                    0, node.lineno, node.col_offset,
                    f"reflection-capable import {roots!r} may patch functions, "
                    "globals or guard names",
                ))
            elif any(root in {"sys", "pathlib"} for root in roots) and not _is_canonical_import_node(node):
                violations.append((
                    0, node.lineno, node.col_offset,
                    f"non-canonical {roots!r} import in a literal proof",
                ))
    if not violations:
        return None
    violations.sort(key=lambda item: (item[0], item[1], item[2]))
    _priority, line, _column, detail = violations[0]
    return line, detail


_CAPABILITY_SAFE_META_ATTRS = _BENIGN_META_ATTRS
_CAPABILITY_UNSAFE_PLAIN_ATTRS = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await",
    "ag_frame", "ag_code", "f_globals", "f_locals", "f_builtins", "f_back",
    "f_code", "tb_frame", "tb_next", "func_globals", "func_code",
})
_CAPABILITY_CLASS_DUNDERS = frozenset({
    "__get__", "__set__", "__delete__", "__getattr__", "__getattribute__",
    "__setattr__", "__delattr__", "__dict__", "__mro__", "__bases__",
    "__base__", "__subclasses__", "__class__", "__code__", "__globals__",
    "__closure__", "__defaults__", "__kwdefaults__", "__builtins__",
    "__init_subclass__", "__class_getitem__", "__prepare__", "__wrapped__",
    "__func__", "__self__",
})
_CAPABILITY_IMPORTLIB = "import" + "lib"
_CAPABILITY_OBJECT_ENUM_ATTRS = frozenset({"get_objects", "get_referents", "get_referrers"})
_CAPABILITY_OPAQUE_MODULES = frozenset({
    "gc", "types", "weakref", "pickle", "marshal", "traceback", "threading",
})
_CAPABILITY_OPAQUE_TAINT_PREFIX = "opaque runtime object"
_CAPABILITY_ANALYSIS_BUDGET = 200_000
_CAPABILITY_SELECTOR_BUDGET = 100_000
_CAPABILITY_STATIC_SEQUENCE_LIMIT = 64
_CAPABILITY_STATIC_DEPTH_LIMIT = 16
_CAPABILITY_OPERATOR_FACTORIES = frozenset({
    "attrgetter", "methodcaller", "itemgetter",
})
_CAPABILITY_FUNCTOOLS_FACTORIES = frozenset({"partial", "partialmethod"})
_CAPABILITY_TAINT_TOLERANT_BUILTINS = frozenset({
    "str", "repr", "id", "hash", "bool", "callable", "isinstance", "issubclass",
})
_CAPABILITY_SAFE_BUILTINS = frozenset({
    "str", "len", "int", "float", "bool", "list", "tuple", "dict", "set",
    "frozenset", "sorted", "sum", "min", "max", "any", "all", "enumerate",
    "zip", "range", "reversed", "abs", "round", "repr", "id", "hash",
    "callable", "isinstance", "issubclass", "print", "open", "iter", "next",
    "map", "filter", "ord", "chr", "hex", "oct", "bin", "format",
})
_CAPABILITY_CRITICAL_NAMES = _CRITICAL_BOOTSTRAP_NAMES | frozenset({"sys", "Path"})
_CAPABILITY_MODULES = frozenset({
    "operator", "functools", "builtins", "inspect", "ctypes",
    _CAPABILITY_IMPORTLIB, "sys", "__main__",
}) | _CAPABILITY_OPAQUE_MODULES
_CAPABILITY_PROTECTED_MODULE_ATTRS = _BOOTSTRAP_REGISTRY_ATTRS | frozenset({
    "modules", "_getframe", "settrace", "setprofile", "addaudithook",
})
_CAPABILITY_UNRESOLVED_TAINT_PREFIX = "unresolved free name"
_CAPABILITY_SHADOW_TAINT_PREFIX = "shadowed builtin"
_CAPABILITY_DATA_ACCESSORS = frozenset({
    "get", "items", "keys", "values", "strip", "lstrip", "rstrip", "split",
    "rsplit", "partition", "rpartition", "startswith", "endswith", "lower",
    "upper", "casefold", "replace", "join", "format", "isdigit", "isdecimal",
    "isnumeric", "isalpha", "isalnum", "zfill", "encode", "decode", "count",
    "find", "rfind", "index", "rindex", "removeprefix", "removesuffix",
})
_CAPABILITY_SHADOWABLE_BUILTINS = _CAPABILITY_SAFE_BUILTINS | _REFLECT_CALL_NAMES | frozenset({
    "object", "type", "super", "dir", "compile", "open", "hasattr", "setattr",
    "delattr", "getattr", "eval", "exec", "__import__", "globals", "locals",
    "vars", "breakpoint", "staticmethod", "classmethod", "property", "iter",
    "next",
})
_CAPABILITY_BUILTIN_NAMES = frozenset(dir(_py_builtins))
_CAPABILITY_SENTINEL_NAMES = frozenset({
    "__file__", "__builtins__", "__annotations__", "__qualname__", "__module__",
    "__path__", "__all__", "__cached__", "__loader__", "__spec__",
    "__package__", "__class__", "__name__", "__doc__",
})


def _is_unresolved_taint(taint: str | None) -> bool:
    """True when the value is an unresolved free name (ordinary unproven data)."""
    return taint is not None and taint.startswith(_CAPABILITY_UNRESOLVED_TAINT_PREFIX)


def _is_shadow_taint(taint: str | None) -> bool:
    return taint is not None and taint.startswith(_CAPABILITY_SHADOW_TAINT_PREFIX)


def _capability_constant_string(expr: ast.expr | None) -> str | None:
    """Fold constant string concatenation only; anything dynamic stays None."""
    if expr is None:
        return None
    if isinstance(expr, ast.Constant):
        return expr.value if type(expr.value) is str else None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left = _capability_constant_string(expr.left)
        right = _capability_constant_string(expr.right)
        return left + right if left is not None and right is not None else None
    if isinstance(expr, ast.JoinedStr):
        parts: list[str] = []
        for value in expr.values:
            if not (isinstance(value, ast.Constant) and type(value.value) is str):
                return None
            parts.append(value.value)
        return "".join(parts)
    return None


def _capability_unsafe_attr(attr: str) -> bool:
    if attr in _CAPABILITY_SAFE_META_ATTRS:
        return False
    if attr in _CAPABILITY_UNSAFE_PLAIN_ATTRS:
        return True
    return attr.startswith("__") and attr.endswith("__")


def _capability_unsafe_name(name: str) -> bool:
    if name in _CAPABILITY_SAFE_META_ATTRS:
        return False
    if name in _CAPABILITY_UNSAFE_PLAIN_ATTRS:
        return True
    return name.startswith("__") and name.endswith("__")


class _CapabilityEnv:
    """Per-scope import/accessor/taint/static-value state for the scan."""

    __slots__ = (
        "modules", "bindings", "accessors", "taints", "constants",
        "known", "shadowed", "known_callables", "callable_aliases",
        "opaque_params",
    )

    def __init__(
        self, modules: dict[str, str] | None = None,
        bindings: dict[str, str] | None = None,
        accessors: dict[str, tuple] | None = None,
        taints: dict[str, str] | None = None,
        constants: dict[str, object] | None = None,
        known: set[str] | None = None,
        shadowed: dict[str, tuple[ast.AST, str]] | None = None,
        known_callables: set[str] | None = None,
        callable_aliases: dict[str, str] | None = None,
        opaque_params: set[str] | None = None,
    ) -> None:
        self.modules = dict(modules or {})
        self.bindings = dict(bindings or {})
        self.accessors = dict(accessors or {})
        self.taints = dict(taints or {})
        self.constants = dict(constants or {})
        self.known = set(known or ())
        self.shadowed = dict(shadowed or {})
        self.known_callables = set(known_callables or ())
        self.callable_aliases = dict(callable_aliases or {})
        self.opaque_params = set(opaque_params or ())


_STATIC_MISSING = object()


def _opaque_taint(source: str) -> str:
    """Taint for a runtime Python object obtained from an opaque source."""
    return f"{_CAPABILITY_OPAQUE_TAINT_PREFIX} from {source}"


def _is_opaque_taint(taint: str | None) -> bool:
    return taint is not None and taint.startswith(_CAPABILITY_OPAQUE_TAINT_PREFIX)


def _copy_env(env: _CapabilityEnv) -> _CapabilityEnv:
    return _CapabilityEnv(
        env.modules, env.bindings, env.accessors, env.taints, env.constants,
        env.known, env.shadowed, env.known_callables, env.callable_aliases,
        env.opaque_params,
    )


_SQL_CAPABILITY_STATEMENT_RE = re.compile(
    r"\b(?:SELECT\s|INSERT\s+INTO\s|UPDATE\s+[A-Za-z_\"`\[]|DELETE\s+FROM\s"
    r"|WITH\s+[A-Za-z_]\w*\s+AS\s|CREATE\s+(?:TABLE|VIEW|INDEX|OR\s+REPLACE)\s"
    r"|DROP\s+(?:TABLE|VIEW|INDEX)\s|ALTER\s+TABLE\s|TRUNCATE\s+TABLE\s"
    r"|ON\s+CONFLICT\s|GROUP\s+BY\s|ORDER\s+BY\s|UNION\s+(?:ALL\s+)?SELECT\s)",
    re.IGNORECASE,
)
_SQL_CAPABILITY_FRAGMENT_RE = re.compile(
    r"(?:\bIN\s*\(|\bIS\s+NOT\s+NULL\b|\bIS\s+NULL\b|\bGROUP\s+BY\b"
    r"|\bORDER\s+BY\b|\bON\s+CONFLICT\b)"
)


def _top_level_function_defs(
    tree: ast.Module,
) -> dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]:
    """All module-level function definitions, grouped by name."""
    defs: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.setdefault(node.name, []).append(node)
    return defs


def _sql_capability_text(text: str) -> bool:
    """True for text shaped like a SQL statement or narrowing fragment."""
    return bool(
        _SQL_CAPABILITY_STATEMENT_RE.search(text)
        or _SQL_CAPABILITY_FRAGMENT_RE.search(text)
    )


def _module_sql_constant_names(tree: ast.Module) -> set[str]:
    """Module assignments whose literal text is SQL-shaped."""
    names: set[str] = set()
    for node in tree.body:
        targets: list[str] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets = [
                target.id for target in node.targets if isinstance(target, ast.Name)
            ]
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                targets = [node.target.id]
                value = node.value
        if not targets or value is None:
            continue
        if any(
            _sql_capability_text(sub.value)
            for sub in ast.walk(value)
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
        ):
            names.update(targets)
    return names


_SQL_TEXT_RETURN_METHODS = frozenset({
    "join", "format", "strip", "rstrip", "lstrip", "replace", "zfill",
    "upper", "lower", "removeprefix", "removesuffix",
})


def _own_scope_nodes(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.AST]:
    """Nodes evaluated by this function, excluding nested def/class/lambda bodies."""
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(function.body)
    while stack:
        node = stack.pop()
        nodes.append(node)
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
        ):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return nodes


def _expr_is_sql_text(
    expr: ast.expr | None, module_sql_names: set[str], sql_locals: set[str],
    sensitive: set[str] | frozenset[str] = frozenset(), depth: int = 0,
) -> bool:
    """True only when the expression itself produces SQL text (not data payload)."""
    if expr is None or depth > 10:
        return False
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, str) and _sql_capability_text(expr.value)
    if isinstance(expr, ast.JoinedStr):
        for value in expr.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                if _sql_capability_text(value.value):
                    return True
            elif isinstance(value, ast.FormattedValue) and _expr_is_sql_text(
                value.value, module_sql_names, sql_locals, sensitive, depth + 1,
            ):
                return True
        return False
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _expr_is_sql_text(
            expr.left, module_sql_names, sql_locals, sensitive, depth + 1,
        ) or _expr_is_sql_text(
            expr.right, module_sql_names, sql_locals, sensitive, depth + 1,
        )
    if isinstance(expr, ast.IfExp):
        return _expr_is_sql_text(
            expr.body, module_sql_names, sql_locals, sensitive, depth + 1,
        ) or _expr_is_sql_text(
            expr.orelse, module_sql_names, sql_locals, sensitive, depth + 1,
        )
    if isinstance(expr, ast.Name):
        return expr.id in module_sql_names or expr.id in sql_locals
    if isinstance(expr, ast.BoolOp):
        return any(
            _expr_is_sql_text(item, module_sql_names, sql_locals, sensitive, depth + 1)
            for item in expr.values
        )
    if isinstance(expr, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        return _expr_is_sql_text(
            expr.elt, module_sql_names, sql_locals, sensitive, depth + 1,
        )
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name) and func.id in sensitive:
            return True
        if isinstance(func, ast.Attribute) and func.attr in _SQL_TEXT_RETURN_METHODS:
            if _expr_is_sql_text(
                func.value, module_sql_names, sql_locals, sensitive, depth + 1,
            ):
                return True
            return any(
                _expr_is_sql_text(item, module_sql_names, sql_locals, sensitive, depth + 1)
                for item in [*expr.args, *(kw.value for kw in expr.keywords)]
            )
        return False
    return False


def _function_sql_capable(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    module_sql_names: set[str],
    sensitive: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Direct-return SQL text, module SQL constants, or SQL-returning callgraph.

    A function that merely *contains* SQL-looking strings in a data payload (for
    example a JSON formatter returning a dict with ``sql_preview``) is not a SQL
    builder.  Detection is based on what the function actually returns or on a
    SQL-returning callee, never on a substring anywhere in the body.
    """
    nodes = _own_scope_nodes(function)
    sql_locals: set[str] = set()
    for _ in range(4):
        changed = False
        for node in nodes:
            value: ast.expr | None = None
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                value, targets = node.value, list(node.targets)
            elif (
                isinstance(node, ast.AnnAssign) and node.value is not None
            ) or isinstance(node, ast.NamedExpr):
                value, targets = node.value, [node.target]
            if value is None or not _expr_is_sql_text(
                value, module_sql_names, sql_locals, sensitive,
            ):
                continue
            for target in targets:
                for item in ast.walk(target):
                    if isinstance(item, ast.Name) and item.id not in sql_locals:
                        sql_locals.add(item.id)
                        changed = True
        if not changed:
            break
    for node in nodes:
        if isinstance(node, ast.Return) and _expr_is_sql_text(
            node.value, module_sql_names, sql_locals, sensitive,
        ):
            return True
    return False


def _function_returns_opaque_parameter(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """``def f(x): return x`` — an opaque value the bounded audit cannot classify.

    Aliasing or wrapping such a callable is Unsupported: it could be a SQL
    builder, and the audit has no metadata proving otherwise.  Calling it once
    and using a scalar result is not itself a capability escape.
    """
    parameters = {
        item.arg for item in [
            *function.args.posonlyargs, *function.args.args,
            *function.args.kwonlyargs,
        ]
    }
    for extra in (function.args.vararg, function.args.kwarg):
        if extra is not None:
            parameters.add(extra.arg)
    for node in _own_scope_nodes(function):
        if (
            isinstance(node, ast.Return)
            and isinstance(node.value, ast.Name)
            and node.value.id in parameters
        ):
            return True
    return False


def _tree_capability_functions(
    tree: ast.Module,
    top_functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> frozenset[str]:
    """Top-level functions that statically emit SQL or return another one.

    Rebinding protection covers every top-level function (the module prototype).
    Treating a function as a capability *value* is reserved for SQL-bearing
    builders and thin wrappers around them, so ordinary metadata helpers do not
    become capability carriers merely because they live at module level.
    """
    module_sql_names = _module_sql_constant_names(tree)
    sensitive = {
        name
        for name, definitions in top_functions.items()
        if any(_function_sql_capable(fn, module_sql_names) for fn in definitions)
    }
    sensitive |= {
        name
        for name, definitions in top_functions.items()
        if name not in sensitive
        and any(_function_returns_opaque_parameter(fn) for fn in definitions)
    }
    changed = True
    while changed:
        changed = False
        for name, definitions in top_functions.items():
            if name in sensitive:
                continue
            for function in definitions:
                if any(
                    isinstance(node, ast.Return)
                    and node.value is not None
                    and any(
                        isinstance(sub, ast.Name) and sub.id in sensitive
                        for sub in ast.walk(node.value)
                    )
                    for node in ast.walk(function)
                ):
                    sensitive.add(name)
                    changed = True
                    break
    return frozenset(sensitive)


class _CapabilityScanner:
    """Fail-closed bounded capability tracking for literal proofs.

    Tracks reflection-sensitive attributes, high-order accessors, import
    aliases and container/partial/alias values.  A capability is never allowed
    to vanish into an unknown call argument, binding, return, container or
    condition: any delivery is Unsupported at the real source node.
    """

    def __init__(
        self, tree: ast.Module, critical_functions: set[str] | frozenset[str],
    ) -> None:
        self.tree = tree
        self.top_functions = _top_level_function_defs(tree)
        self.protected_functions = frozenset(self.top_functions)
        self.capability_functions = _tree_capability_functions(
            tree, self.top_functions,
        )
        self.critical = set(critical_functions) | set(_CRITICAL_BOOTSTRAP_NAMES)
        self.parents: dict[int, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[id(child)] = parent
        self.violations: list[tuple[int, int, int, str]] = []
        self.benign: set[int] = self._benign_containers(tree)
        self._budget = _CAPABILITY_ANALYSIS_BUDGET
        self._selector_budget = _CAPABILITY_SELECTOR_BUDGET
        self._star_imports: set[int] = set()
        self._budget_exhausted = False

    def _benign_containers(self, tree: ast.Module) -> set[int]:
        benign: set[int] = set()
        for node in tree.body:
            if isinstance(node, ast.Import) and _is_canonical_import_node(node):
                benign.add(id(node))
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                module = (node.module or "").split(".")[0]
                if module == "__future__" or _is_canonical_import_node(node):
                    benign.add(id(node))
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "PROJECT_ROOT"
                and _file_root_path_expr_ok(node.value)
            ) or isinstance(node, ast.If) and _bootstrap_guard_if_ok(node):
                benign.add(id(node))
        return benign

    # -- scope precollection ---------------------------------------------
    def _binding_targets(
        self, target: ast.expr, out: list[tuple[str, ast.AST]],
    ) -> None:
        if isinstance(target, ast.Name):
            out.append((target.id, target))
        elif isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self._binding_targets(item, out)
        elif isinstance(target, ast.Starred):
            self._binding_targets(target.value, out)

    def _binding_label(self, node: ast.AST, name: str) -> str:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return f"function definition {name!r}"
        if isinstance(node, ast.ClassDef):
            return f"class definition {name!r}"
        if isinstance(node, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            return f"match capture {name!r}"
        if isinstance(node, ast.arg):
            return f"parameter {name!r}"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return f"import binding {name!r}"
        if isinstance(node, ast.ExceptHandler):
            return f"exception binding {name!r}"
        return f"binding {name!r}"

    def _pattern_bindings(
        self, pattern: ast.pattern, out: list[tuple[str, ast.AST]],
    ) -> None:
        """Collect every name bound by a match pattern (``_`` is a wildcard)."""
        if isinstance(pattern, ast.MatchAs):
            if pattern.name and pattern.name != "_":
                out.append((pattern.name, pattern))
            if pattern.pattern is not None:
                self._pattern_bindings(pattern.pattern, out)
        elif isinstance(pattern, ast.MatchStar):
            if pattern.name and pattern.name != "_":
                out.append((pattern.name, pattern))
        elif isinstance(pattern, ast.MatchMapping):
            if pattern.rest and pattern.rest != "_":
                out.append((pattern.rest, pattern))
            for item in pattern.patterns:
                self._pattern_bindings(item, out)
        elif isinstance(pattern, ast.MatchSequence):
            for item in pattern.patterns:
                self._pattern_bindings(item, out)
        elif isinstance(pattern, ast.MatchClass):
            for item in [*pattern.patterns, *pattern.kwd_patterns]:
                self._pattern_bindings(item, out)
        elif isinstance(pattern, ast.MatchOr):
            for item in pattern.patterns:
                self._pattern_bindings(item, out)

    @staticmethod
    def _pattern_ast_name(name: str) -> ast.Name:
        # Match pattern names are plain strings in the AST; binding them uses the
        # same rebind checks / env clearing as any other assignment target.
        return ast.Name(id=name, ctx=ast.Store())

    def _record_known(
        self, name: str, node: ast.AST, env: _CapabilityEnv,
        *, callable_def: bool = False, shadowable: bool = True,
    ) -> None:
        env.known.add(name)
        if callable_def:
            env.known_callables.add(name)
        if (
            shadowable
            and name in _CAPABILITY_SHADOWABLE_BUILTINS
            and name not in env.shadowed
        ):
            env.shadowed[name] = (node, self._binding_label(node, name))

    def _precollect_scope(
        self, statements: list[ast.stmt], env: _CapabilityEnv,
    ) -> None:
        for statement in statements:
            self._precollect_statement(statement, env)

    def _precollect_statement(
        self, statement: ast.stmt, env: _CapabilityEnv,
    ) -> None:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._record_known(statement.name, statement, env, callable_def=True)
            return
        if isinstance(statement, ast.ClassDef):
            self._record_known(statement.name, statement, env)
            return
        if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets: list[tuple[str, ast.AST]] = []
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    self._binding_targets(target, targets)
            else:
                self._binding_targets(statement.target, targets)
            for name, _node in targets:
                self._record_known(name, statement, env)
            value = statement.value
            if (
                isinstance(value, ast.Lambda)
                or (
                    isinstance(value, ast.Name)
                    and value.id in env.known_callables
                    and value.id not in env.shadowed
                )
            ):
                for name, _node in targets:
                    env.known_callables.add(name)
            return
        if isinstance(statement, (ast.For, ast.AsyncFor)):
            targets = []
            self._binding_targets(statement.target, targets)
            for name, _node in targets:
                self._record_known(name, statement, env)
            self._precollect_scope(statement.body, env)
            self._precollect_scope(statement.orelse, env)
            return
        if isinstance(statement, (ast.If, ast.While)):
            self._precollect_scope(statement.body, env)
            self._precollect_scope(statement.orelse, env)
            return
        if isinstance(statement, (ast.With, ast.AsyncWith)):
            for item in statement.items:
                if item.optional_vars is not None:
                    targets = []
                    self._binding_targets(item.optional_vars, targets)
                    for name, _node in targets:
                        self._record_known(name, statement, env)
            self._precollect_scope(statement.body, env)
            return
        if isinstance(statement, ast.Try):
            self._precollect_scope(statement.body, env)
            for handler in statement.handlers:
                if handler.name is not None:
                    self._record_known(handler.name, handler, env)
                self._precollect_scope(handler.body, env)
            self._precollect_scope(statement.orelse, env)
            self._precollect_scope(statement.finalbody, env)
            return
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            pairs: list[tuple[str, str]] = []
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    root_name = alias.name.split(".")[0]
                    pairs.append((alias.asname or root_name, root_name))
            elif statement.level == 0 and statement.module:
                root_name = statement.module.split(".")[0]
                for alias in statement.names:
                    if alias.name != "*":
                        pairs.append((alias.asname or alias.name, root_name))
            for local, root_name in pairs:
                self._record_known(local, statement, env, shadowable=False)
                if (
                    local in _CAPABILITY_SHADOWABLE_BUILTINS
                    and root_name != "builtins"
                ):
                    env.shadowed.setdefault(
                        local, (statement, f"import binding {local!r}"),
                    )
            return
        if isinstance(statement, ast.Match):
            for case in statement.cases:
                for node in ast.walk(case.pattern):
                    name = getattr(node, "name", None)
                    if isinstance(name, str):
                        self._record_known(name, case.pattern, env)
                    rest = getattr(node, "rest", None)
                    if isinstance(rest, str):
                        self._record_known(rest, case.pattern, env)
                self._precollect_scope(case.body, env)
            return

    def _alias_provenance(
        self, value: ast.expr | None, env: _CapabilityEnv,
    ) -> str | None:
        if value is None:
            return None
        if isinstance(value, ast.Attribute):
            return f"attribute member {self._snippet(value)!r}"
        if isinstance(value, ast.Subscript):
            return f"container element {self._snippet(value)!r}"
        if isinstance(value, ast.Call):
            if (
                isinstance(value.func, ast.Name)
                and value.func.id in env.known_callables
                and value.func.id not in env.shadowed
            ):
                return None
            kind, _name = self._resolve_call(value.func, env)
            if kind == "unknown":
                return f"unproven call result {self._snippet(value)!r}"
            return None
        if isinstance(value, ast.Name):
            name = value.id
            if name in env.callable_aliases:
                return env.callable_aliases[name]
            if name in env.opaque_params:
                return f"function parameter alias {name!r}"
            if name in env.bindings and name not in env.shadowed:
                return f"import binding alias {name!r}"
            if name in env.shadowed:
                return f"shadowed builtin {name!r}"
            return None
        if isinstance(value, ast.IfExp):
            left = self._alias_provenance(value.body, env)
            right = self._alias_provenance(value.orelse, env)
            if left is not None or right is not None:
                return left or right
            return None
        return None

    def _iter_alias_provenance(
        self, expr: ast.expr, env: _CapabilityEnv,
    ) -> str | None:
        """Provenance for values pulled out of a container by iteration."""
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Attribute) and func.attr in {
                "items", "values", "keys", "get", "pop", "popitem", "setdefault",
            }:
                return f"container extraction {self._snippet(expr)!r}"
            if (
                isinstance(func, ast.Name)
                and func.id in {
                    "list", "tuple", "set", "frozenset", "iter", "reversed", "sorted",
                }
                and expr.args
            ):
                return self._iter_alias_provenance(expr.args[0], env)
            return None
        if isinstance(expr, ast.Subscript):
            return f"container element {self._snippet(expr)!r}"
        if isinstance(expr, ast.Name):
            if expr.id in env.callable_aliases:
                return env.callable_aliases[expr.id]
            if expr.id in env.opaque_params:
                return f"function parameter alias {expr.id!r}"
            return None
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            for item in expr.elts:
                alias = self._iter_alias_provenance(item, env)
                if alias is not None:
                    return alias
            return None
        return None

    # -- diagnostics -----------------------------------------------------
    def _line(self, node: ast.AST) -> int:
        current: ast.AST | None = node
        while current is not None:
            line = getattr(current, "lineno", None)
            if isinstance(line, int):
                return line
            current = self.parents.get(id(current))
        return 0

    def _snippet(self, node: ast.AST) -> str:
        current: ast.AST = node
        while not isinstance(current, ast.stmt):
            parent = self.parents.get(id(current))
            if parent is None:
                break
            current = parent
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            target: ast.AST = node
        else:
            target = current
        try:
            text = " ".join(ast.unparse(target).split())
        except Exception:  # pragma: no cover - defensive on exotic ASTs
            text = ""
        return text[:240]

    # -- bounded static constants and selector detection ------------------
    def _static_value(
        self, expr: ast.expr | None, env: _CapabilityEnv, depth: int = 0,
    ) -> object:
        """Fold a small closed set of static constants without executing code.

        Only typed Constants, additive string concatenation, constant
        f-strings, bounded literal containers, static subscripts and
        ``sep.join(static sequence)`` are folded.  Anything dynamic, too
        large or too deep returns the missing sentinel so callers stay
        conservative.  This is data folding, never an interpreter."""
        if expr is None or depth > _CAPABILITY_STATIC_DEPTH_LIMIT:
            return _STATIC_MISSING
        if isinstance(expr, ast.Constant):
            if type(expr.value) in {str, int}:
                return expr.value
            return _STATIC_MISSING
        if isinstance(expr, ast.Name):
            return env.constants.get(expr.id, _STATIC_MISSING)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = self._static_value(expr.left, env, depth + 1)
            right = self._static_value(expr.right, env, depth + 1)
            if isinstance(left, str) and isinstance(right, str):
                return left + right
            return _STATIC_MISSING
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for value in expr.values:
                if isinstance(value, ast.Constant) and type(value.value) is str:
                    parts.append(value.value)
                elif (
                    isinstance(value, ast.FormattedValue)
                    and value.conversion == -1
                    and value.format_spec is None
                ):
                    inner = self._static_value(value.value, env, depth + 1)
                    if isinstance(inner, str):
                        parts.append(inner)
                    else:
                        return _STATIC_MISSING
                else:
                    return _STATIC_MISSING
            return "".join(parts)
        if isinstance(expr, (ast.List, ast.Tuple)):
            if len(expr.elts) > _CAPABILITY_STATIC_SEQUENCE_LIMIT:
                return _STATIC_MISSING
            parts = []
            for item in expr.elts:
                value = self._static_value(item, env, depth + 1)
                if value is _STATIC_MISSING:
                    return _STATIC_MISSING
                parts.append(value)
            return tuple(parts)
        if isinstance(expr, ast.Dict):
            if len(expr.keys) > _CAPABILITY_STATIC_SEQUENCE_LIMIT:
                return _STATIC_MISSING
            mapping: dict[object, object] = {}
            for key, value in zip(expr.keys, expr.values, strict=True):
                if key is None:
                    return _STATIC_MISSING
                folded_key = self._static_value(key, env, depth + 1)
                if not isinstance(folded_key, (str, int)):
                    return _STATIC_MISSING
                folded_value = self._static_value(value, env, depth + 1)
                if folded_value is _STATIC_MISSING:
                    return _STATIC_MISSING
                mapping[folded_key] = folded_value
            return mapping
        if isinstance(expr, ast.Subscript):
            container = self._static_value(expr.value, env, depth + 1)
            index = self._static_value(expr.slice, env, depth + 1)
            if (
                isinstance(container, dict)
                and isinstance(index, (str, int))
                and index in container
            ):
                return container[index]
            if (
                isinstance(container, tuple)
                and type(index) is int
                and -len(container) <= index < len(container)
            ):
                return container[index]
            return _STATIC_MISSING
        if (
            isinstance(expr, ast.Call)
            and not expr.keywords
            and len(expr.args) == 1
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "join"
        ):
            separator = self._static_value(expr.func.value, env, depth + 1)
            sequence = self._static_value(expr.args[0], env, depth + 1)
            if (
                isinstance(separator, str)
                and isinstance(sequence, tuple)
                and all(isinstance(item, str) for item in sequence)
            ):
                return separator.join(sequence)
            return _STATIC_MISSING
        return _STATIC_MISSING

    def _static_string(
        self, expr: ast.expr | None, env: _CapabilityEnv,
    ) -> str | None:
        value = self._static_value(expr, env)
        return value if isinstance(value, str) else None

    def _selector_name(self, name: str) -> bool:
        """True for exact capability/reflection selector names (not substrings)."""
        if _capability_unsafe_name(name):
            return True
        if name in _CAPABILITY_OPERATOR_FACTORIES or name in _CAPABILITY_FUNCTOOLS_FACTORIES:
            return True
        if name in _REFLECT_CALL_NAMES:
            return True
        if name in self.critical or name in _CAPABILITY_CRITICAL_NAMES:
            return True
        return name in _CAPABILITY_MODULES or name in _CAPABILITY_OPAQUE_MODULES

    def _selector_in_value(self, value: object, depth: int = 0) -> str | None:
        if depth > _CAPABILITY_STATIC_DEPTH_LIMIT:
            return None
        if isinstance(value, str):
            return value if self._selector_name(value) else None
        if isinstance(value, tuple):
            for item in value:
                found = self._selector_in_value(item, depth + 1)
                if found is not None:
                    return found
            return None
        if isinstance(value, dict):
            for key, item in value.items():
                for candidate in (key, item):
                    found = self._selector_in_value(candidate, depth + 1)
                    if found is not None:
                        return found
            return None
        return None

    def _selector_in_expr(
        self, expr: ast.expr | None, env: _CapabilityEnv, depth: int = 0,
    ) -> str | None:
        if expr is None or depth > _CAPABILITY_STATIC_DEPTH_LIMIT:
            return None
        self._selector_budget -= 1
        if self._selector_budget <= 0:
            self._selector_budget = 0
            return "<capability selector analysis budget exhausted>"
        value = self._static_value(expr, env, 0)
        if value is not _STATIC_MISSING:
            found = self._selector_in_value(value)
            if found is not None:
                return found
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            for item in expr.elts:
                found = self._selector_in_expr(item, env, depth + 1)
                if found is not None:
                    return found
        elif isinstance(expr, ast.Dict):
            for key, item in zip(expr.keys, expr.values, strict=True):
                if key is not None:
                    found = self._selector_in_expr(key, env, depth + 1)
                    if found is not None:
                        return found
                found = self._selector_in_expr(item, env, depth + 1)
                if found is not None:
                    return found
        elif isinstance(expr, ast.Starred):
            return self._selector_in_expr(expr.value, env, depth + 1)
        elif isinstance(expr, ast.IfExp):
            found = self._selector_in_expr(expr.body, env, depth + 1)
            if found is not None:
                return found
            return self._selector_in_expr(expr.orelse, env, depth + 1)
        elif isinstance(expr, ast.BoolOp):
            for item in expr.values:
                found = self._selector_in_expr(item, env, depth + 1)
                if found is not None:
                    return found
        elif isinstance(expr, ast.Lambda):
            local = self._child_env(env, expr.args)
            return self._selector_in_expr(expr.body, local, depth + 1)
        elif isinstance(expr, ast.Call):
            for item in [*expr.args, *(keyword.value for keyword in expr.keywords)]:
                found = self._selector_in_expr(item, env, depth + 1)
                if found is not None:
                    return found
        elif isinstance(expr, ast.Subscript):
            found = self._selector_in_expr(expr.value, env, depth + 1)
            if found is not None:
                return found
            return self._selector_in_expr(expr.slice, env, depth + 1)
        elif isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            local = _copy_env(env)
            for generator in expr.generators:
                found = self._selector_in_expr(generator.iter, local, depth + 1)
                if found is not None:
                    return found
                for condition in generator.ifs:
                    found = self._selector_in_expr(condition, local, depth + 1)
                    if found is not None:
                        return found
            for attribute in ("elt", "key", "value"):
                item = getattr(expr, attribute, None)
                if item is None:
                    continue
                found = self._selector_in_expr(item, local, depth + 1)
                if found is not None:
                    return found
        return None

    def _selector_argument(
        self, call: ast.Call, env: _CapabilityEnv,
    ) -> str | None:
        for argument in call.args:
            found = self._selector_in_expr(argument, env)
            if found is not None:
                return found
        for keyword in call.keywords:
            found = self._selector_in_expr(keyword.value, env)
            if found is not None:
                return found
        return None

    def _violation(self, node: ast.AST, priority: int, detail: str) -> None:
        line = self._line(node)
        column = getattr(node, "col_offset", 0)
        snippet = self._snippet(node)
        full = f"{detail} in {snippet!r}" if snippet else detail
        self.violations.append((line, priority, column, full))

    def _problem(self) -> tuple[int, str] | None:
        if not self.violations:
            return None
        self.violations.sort(key=lambda item: (item[0], item[1], item[2]))
        line, _priority, _column, detail = self.violations[0]
        return line, detail

    # -- import / callable resolution -----------------------------------
    def _star_import_violation(self, node: ast.ImportFrom) -> None:
        if id(node) in self._star_imports:
            return
        self._star_imports.add(id(node))
        module = node.module or "."
        self._violation(
            node, 0,
            f"wildcard/star import from {module!r} hides capability names; "
            "bounded proof rejects ImportFrom(name='*')",
        )

    def _apply_import(self, node: ast.Import | ast.ImportFrom, env: _CapabilityEnv) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                local = alias.asname or root
                if local in self.protected_functions:
                    self._violation(
                        node, 0,
                        f"protected/capability name {local!r} is rebound by import "
                        "binding; the proof requires one canonical binding",
                    )
                env.modules[local] = root
                env.bindings.pop(local, None)
                env.accessors.pop(local, None)
                env.taints.pop(local, None)
                env.constants.pop(local, None)
                env.callable_aliases.pop(local, None)
                env.known_callables.discard(local)
                env.opaque_params.discard(local)
                env.known.add(local)
                if local in _CAPABILITY_SHADOWABLE_BUILTINS and root != "builtins":
                    env.shadowed.setdefault(
                        local, (node, f"import binding {local!r}"),
                    )
            return
        if node.level != 0 or not node.module:
            for alias in node.names:
                if alias.name == "*":
                    self._star_import_violation(node)
            return
        root = node.module.split(".")[0]
        for alias in node.names:
            if alias.name == "*":
                self._star_import_violation(node)
                continue
            local = alias.asname or alias.name
            if local in self.protected_functions:
                self._violation(
                    node, 0,
                    f"protected/capability name {local!r} is rebound by import "
                    "binding; the proof requires one canonical binding",
                )
            env.bindings[local] = f"{root}.{alias.name}"
            env.modules.pop(local, None)
            env.accessors.pop(local, None)
            env.taints.pop(local, None)
            env.constants.pop(local, None)
            env.callable_aliases.pop(local, None)
            env.known_callables.discard(local)
            env.opaque_params.discard(local)
            env.known.add(local)
            if local in _CAPABILITY_SHADOWABLE_BUILTINS and root != "builtins":
                env.shadowed.setdefault(
                    local, (node, f"import binding {local!r}"),
                )

    def _precollect_imports(self, statements: list[ast.stmt], env: _CapabilityEnv) -> None:
        for statement in statements:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                self._apply_import(statement, env)
            elif isinstance(statement, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                self._precollect_imports(statement.body, env)
                self._precollect_imports(statement.orelse, env)
            elif isinstance(statement, ast.Try):
                self._precollect_imports(statement.body, env)
                self._precollect_imports(statement.orelse, env)
                self._precollect_imports(statement.finalbody, env)
                for handler in statement.handlers:
                    self._precollect_imports(handler.body, env)

    def _binding_taint(self, target: str) -> str | None:
        root, _dot, attr = target.partition(".")
        if attr in self.critical or target in self.critical:
            return f"guard/protected name {attr or target!r}"
        if root in _CAPABILITY_OPAQUE_MODULES:
            if root == "gc" and attr in _CAPABILITY_OBJECT_ENUM_ATTRS:
                return _opaque_taint(target)
            return f"runtime/reflection module callable '{target}'"
        if root == "builtins":
            if attr in _REFLECT_CALL_NAMES:
                return f"reflection callable 'builtins.{attr}'"
            return None
        if root == "operator" and attr in _CAPABILITY_OPERATOR_FACTORIES:
            return f"high-order accessor factory 'operator.{attr}'"
        if root == "functools" and attr in _CAPABILITY_FUNCTOOLS_FACTORIES:
            return f"high-order callable factory 'functools.{attr}'"
        if root in {"inspect", "ctypes", _CAPABILITY_IMPORTLIB}:
            return f"reflection module callable '{target}'"
        if root == "sys" and attr in _CAPABILITY_PROTECTED_MODULE_ATTRS:
            return f"module registry capability 'sys.{attr}'"
        if root == "__main__":
            return f"main module capability '{target}'"
        return None

    def _module_of(self, expr: ast.expr, env: _CapabilityEnv) -> str | None:
        if isinstance(expr, ast.Name):
            return env.modules.get(expr.id)
        return None

    def _module_attr_taint(self, module: str, attr: str) -> str | None:
        if attr in self.critical or attr in _CAPABILITY_CRITICAL_NAMES:
            return f"protected/capability name {attr!r}"
        if module == "gc":
            if attr in _CAPABILITY_OBJECT_ENUM_ATTRS:
                return None
            return f"runtime object introspection 'gc.{attr}'"
        if module in _CAPABILITY_OPAQUE_MODULES:
            return f"runtime/reflection module member '{module}.{attr}'"
        if module == "operator":
            if attr in _CAPABILITY_OPERATOR_FACTORIES:
                return f"high-order accessor factory 'operator.{attr}'"
            return None
        if module == "functools":
            if attr in _CAPABILITY_FUNCTOOLS_FACTORIES:
                return f"high-order callable factory 'functools.{attr}'"
            return None
        if module == "builtins":
            if attr in _REFLECT_CALL_NAMES:
                return f"reflection callable 'builtins.{attr}'"
            return None
        if module in {"inspect", "ctypes", _CAPABILITY_IMPORTLIB}:
            return f"reflection module member '{module}.{attr}'"
        if module == "sys":
            return f"module 'sys' member '{attr}'"
        if module == "__main__":
            return f"main module member '{attr}'"
        return None

    def _resolve_binding_target(self, binding: str) -> tuple[str, str]:
        root, _dot, attr = binding.partition(".")
        if root == "builtins":
            if attr in _REFLECT_CALL_NAMES:
                return "reflect", attr
            if attr == "type":
                return "type", "type"
            if attr in _CAPABILITY_SAFE_BUILTINS:
                return "safe_builtin", attr
        if root == "operator" and attr in _CAPABILITY_OPERATOR_FACTORIES:
            return "factory", f"operator.{attr}"
        if root == "functools" and attr in _CAPABILITY_FUNCTOOLS_FACTORIES:
            return "factory", f"functools.{attr}"
        if root == "pathlib" and attr == "Path":
            return "path", "Path"
        if root in _CAPABILITY_OPAQUE_MODULES:
            if root == "gc" and attr in _CAPABILITY_OBJECT_ENUM_ATTRS:
                return "opaque_call", binding
            return "capability_value", binding
        if root == "__main__" or attr in self.critical or attr in _CAPABILITY_CRITICAL_NAMES:
            return "capability_value", binding
        if attr in _REFLECT_CALL_NAMES:
            return "reflect", attr
        return "unknown", binding

    def _resolve_call(self, func: ast.expr, env: _CapabilityEnv) -> tuple[str, str]:
        if isinstance(func, ast.Name):
            name = func.id
            if name == "Path":
                return "path", "Path"
            if name in env.shadowed:
                return "shadowed_builtin", name
            if name in self.critical or name in self.capability_functions:
                return "guard", name
            if name == "type":
                return "type", "type"
            if name == "super":
                return "super", "super"
            if name in env.taints:
                return "capability_value", name
            if name in env.accessors:
                return "safe_accessor", name
            binding = env.bindings.get(name)
            if binding is not None:
                return self._resolve_binding_target(binding)
            if name in env.modules:
                return "unknown", name
            if name in _REFLECT_CALL_NAMES:
                return "reflect", name
            if name in _CAPABILITY_SAFE_BUILTINS:
                return "safe_builtin", name
            return "unknown", name
        if isinstance(func, ast.Attribute):
            module = self._module_of(func.value, env)
            attr = func.attr
            if module == "builtins":
                if attr in _REFLECT_CALL_NAMES:
                    return "reflect", attr
                if attr == "type":
                    return "type", "type"
                if attr in _CAPABILITY_SAFE_BUILTINS:
                    return "safe_builtin", attr
                return "unknown", f"builtins.{attr}"
            if module == "operator":
                if attr in _CAPABILITY_OPERATOR_FACTORIES:
                    return "factory", f"operator.{attr}"
                return "unknown", f"operator.{attr}"
            if module == "functools":
                if attr in _CAPABILITY_FUNCTOOLS_FACTORIES:
                    return "factory", f"functools.{attr}"
                return "unknown", f"functools.{attr}"
            if module in {"inspect", "ctypes", _CAPABILITY_IMPORTLIB}:
                return "reflect", f"{module}.{attr}"
            if module in _CAPABILITY_OPAQUE_MODULES:
                if module == "gc" and attr in _CAPABILITY_OBJECT_ENUM_ATTRS:
                    return "opaque_call", f"gc.{attr}"
                return "reflect", f"{module}.{attr}"
            if module == "sys" and attr in _CAPABILITY_PROTECTED_MODULE_ATTRS:
                return "reflect", f"sys.{attr}"
            if attr in self.critical or attr in _CAPABILITY_CRITICAL_NAMES:
                return "capability_value", f"{attr}"
            return "unknown", self._snippet(func)
        return "unknown", self._snippet(func)

    # -- expressions -----------------------------------------------------
    def _taint(self, expr: ast.expr, env: _CapabilityEnv) -> tuple[str | None, tuple | None]:
        self._budget -= 1
        if self._budget <= 0:
            self._budget = 0
            if not self._budget_exhausted:
                self._budget_exhausted = True
                self._violation(
                    expr, 0,
                    "capability analysis budget exhausted; the bounded scan "
                    "fails closed instead of truncating",
                )
            return "capability analysis budget exhausted", None
        if isinstance(expr, ast.Constant):
            return None, None
        if isinstance(expr, ast.Name):
            name = expr.id
            if name == "__builtins__":
                return "reflection name '__builtins__'", None
            if name in env.shadowed:
                return f"{_CAPABILITY_SHADOW_TAINT_PREFIX} {name!r}", None
            if name in self.critical or name in self.capability_functions:
                return f"guard/protected name {name!r}", None
            if name == "Path":
                return "module path constructor 'Path'", None
            if name == "sys":
                return "module 'sys'", None
            if name == "PROJECT_ROOT":
                return "project root path", None
            if name == "__file__":
                return "module anchor '__file__'", None
            if name in env.taints:
                return env.taints[name], None
            if name in env.accessors:
                return None, env.accessors[name]
            if name in env.modules:
                module = env.modules[name]
                if module in _CAPABILITY_MODULES:
                    return f"capability module {name!r}", None
                return None, None
            binding = env.bindings.get(name)
            if binding is not None:
                return self._binding_taint(binding), None
            if name in _REFLECT_CALL_NAMES:
                return f"reflection callable {name!r}", None
            if name in env.known:
                return None, None
            if name in _CAPABILITY_BUILTIN_NAMES or name in _CAPABILITY_SENTINEL_NAMES:
                return None, None
            return f"{_CAPABILITY_UNRESOLVED_TAINT_PREFIX} {name!r}", None
        if isinstance(expr, ast.Attribute):
            return self._eval_attribute(expr, env)
        if isinstance(expr, ast.Subscript):
            return self._eval_subscript(expr, env)
        if isinstance(expr, ast.Call):
            return self._eval_call(expr, env)
        if isinstance(expr, ast.BinOp):
            left_taint, _ = self._taint(expr.left, env)
            right_taint, _ = self._taint(expr.right, env)
            if isinstance(expr.op, ast.Div) and left_taint == "project root path":
                if right_taint is None:
                    return None, None
                return right_taint, None
            return left_taint or right_taint, None
        if isinstance(expr, ast.UnaryOp):
            taint, _ = self._taint(expr.operand, env)
            return taint, None
        if isinstance(expr, ast.BoolOp):
            for value in expr.values:
                taint, _ = self._taint(value, env)
                if taint is not None:
                    return taint, None
            return None, None
        if isinstance(expr, ast.Compare):
            taint, _ = self._taint(expr.left, env)
            if taint is not None:
                return taint, None
            for comparator in expr.comparators:
                taint, _ = self._taint(comparator, env)
                if taint is not None:
                    return taint, None
            return None, None
        if isinstance(expr, ast.IfExp):
            test_taint, _ = self._taint(expr.test, env)
            body_taint, _ = self._taint(expr.body, env)
            else_taint, _ = self._taint(expr.orelse, env)
            return test_taint or body_taint or else_taint, None
        if isinstance(expr, ast.Lambda):
            local = self._child_env(env, expr.args)
            for default in [*expr.args.defaults, *expr.args.kw_defaults]:
                if default is None:
                    continue
                taint, _ = self._taint(default, local)
                if taint is not None:
                    self._violation(default, 0, f"lambda default binds {taint}")
            body_taint, accessor = self._taint(expr.body, local)
            if body_taint is None:
                wrapper = self._capability_call_name(expr.body)
                if wrapper is not None:
                    body_taint = f"guard/protected lambda wrapper around {wrapper!r}"
            return body_taint, accessor
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            for item in expr.elts:
                taint, _ = self._taint(item, env)
                if taint is not None:
                    return taint, None
            return None, None
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values, strict=True):
                if key is not None:
                    folded = self._static_string(key, env)
                    if folded is not None and self._selector_name(folded):
                        self._violation(key, 0, f"reflection capability metadata key {folded!r}")
                    key_taint, _ = self._taint(key, env)
                    if key_taint is not None:
                        return key_taint, None
                value_taint, _ = self._taint(value, env)
                if value_taint is not None:
                    return value_taint, None
            return None, None
        if isinstance(expr, ast.Starred):
            taint, _ = self._taint(expr.value, env)
            return taint, None
        if isinstance(expr, ast.JoinedStr):
            for value in expr.values:
                taint, _ = self._taint(value, env)
                if taint is not None:
                    return taint, None
            return None, None
        if isinstance(expr, ast.FormattedValue):
            taint, _ = self._taint(expr.value, env)
            if taint is not None:
                return taint, None
            if expr.format_spec is not None:
                return self._taint(expr.format_spec, env)
            return None, None
        if isinstance(expr, ast.NamedExpr):
            taint, accessor = self._taint(expr.value, env)
            self._bind_target(
                expr.target, env, expr, value_taint=taint,
                value_accessor=accessor,
                value_constant=self._static_value(expr.value, env),
            )
            if taint is not None:
                self._violation(expr, 1, f"capability value {taint} bound by assignment expression")
            return taint, accessor
        if isinstance(expr, ast.Await):
            return self._taint(expr.value, env)
        if isinstance(expr, (ast.Yield, ast.YieldFrom)):
            taint, _ = self._taint(expr.value, env) if expr.value is not None else (None, None)
            return taint, None
        if isinstance(expr, ast.Slice):
            for part in (expr.lower, expr.upper, expr.step):
                if part is not None:
                    taint, _ = self._taint(part, env)
                    if taint is not None:
                        return taint, None
            return None, None
        if isinstance(
            expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp),
        ):
            return self._eval_comprehension(expr, env)
        return None, None

    def _child_env(self, env: _CapabilityEnv, arguments: ast.arguments) -> _CapabilityEnv:
        local = _copy_env(env)
        arg_nodes = [
            *arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs,
        ]
        arg_nodes.extend(
            arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None
        )
        for arg in arg_nodes:
            name = arg.arg
            local.modules.pop(name, None)
            local.bindings.pop(name, None)
            local.accessors.pop(name, None)
            local.taints.pop(name, None)
            local.constants.pop(name, None)
            local.callable_aliases.pop(name, None)
            local.known_callables.discard(name)
            local.opaque_params.add(name)
            local.known.add(name)
            if (
                name in _CAPABILITY_SHADOWABLE_BUILTINS
                and name not in local.shadowed
            ):
                local.shadowed[name] = (arg, f"parameter {name!r}")
        return local

    def _eval_attribute(
        self, expr: ast.Attribute, env: _CapabilityEnv,
    ) -> tuple[str | None, tuple | None]:
        attr = expr.attr
        if (
            attr == "__init__"
            and isinstance(expr.value, ast.Call)
            and isinstance(expr.value.func, ast.Name)
            and expr.value.func.id == "super"
        ):
            return None, None
        if attr in _CAPABILITY_SAFE_META_ATTRS:
            base_taint, _ = self._taint(expr.value, env)
            if _is_opaque_taint(base_taint):
                return base_taint, None
            return None, None
        if attr in {"name", "stem"}:
            base_taint, base_accessor = self._taint(expr.value, env)
            if base_taint == "module anchor path":
                return None, None
            if base_accessor is not None:
                return None, base_accessor
            if _is_opaque_taint(base_taint):
                return base_taint, None
            if base_taint is not None:
                self._violation(
                    expr, 0,
                    f"attribute {attr!r} escapes capability value {base_taint}",
                )
                return f"capability attribute {attr!r} on {base_taint}", None
            return None, None
        if _capability_unsafe_attr(attr):
            self._violation(
                expr, 0,
                f"reflection capability attribute {attr!r} may rewrite function "
                "code, globals or guard names",
            )
            return f"reflection attribute {attr!r}", None
        if attr in self.critical or attr in _CAPABILITY_CRITICAL_NAMES:
            self._violation(
                expr, 0,
                f"attribute {attr!r} exposes a protected/capability name",
            )
            return f"protected/capability attribute {attr!r}", None
        module = self._module_of(expr.value, env)
        if module is not None:
            if module == "gc" and attr in _CAPABILITY_OBJECT_ENUM_ATTRS:
                return _opaque_taint(f"gc.{attr}"), None
            taint = self._module_attr_taint(module, attr)
            if taint is not None:
                self._violation(expr, 0, f"reflection/capability attribute {attr!r} ({taint})")
                return taint, None
            return None, None
        base_taint, base_accessor = self._taint(expr.value, env)
        if base_accessor is not None:
            return None, base_accessor
        if _is_unresolved_taint(base_taint):
            parent = self.parents.get(id(expr))
            if (
                attr in _CAPABILITY_DATA_ACCESSORS
                and isinstance(parent, ast.Call)
                and parent.func is expr
            ):
                return None, None
            self._violation(
                expr, 0,
                f"attribute {attr!r} on {base_taint} may deliver an unproven "
                "callable/member; detached attribute pull on a free name is refused",
            )
            return f"unproven member {attr!r} on {base_taint}", None
        if base_taint is not None:
            self._violation(
                expr, 0,
                f"attribute {attr!r} escapes capability value {base_taint}",
            )
            return f"capability attribute {attr!r} on {base_taint}", None
        return None, None

    def _eval_subscript(
        self, expr: ast.Subscript, env: _CapabilityEnv,
    ) -> tuple[str | None, tuple | None]:
        value_taint, _ = self._taint(expr.value, env)
        folded = self._static_string(expr.slice, env)
        if folded is not None and self._selector_name(folded):
            self._violation(
                expr, 0,
                f"reflection capability subscript key {folded!r}",
            )
        slice_taint, _ = self._taint(expr.slice, env)
        return value_taint or slice_taint, None

    def _eval_comprehension(
        self, expr: ast.AST, env: _CapabilityEnv,
    ) -> tuple[str | None, tuple | None]:
        local = _copy_env(env)
        taint: str | None = None
        generators = getattr(expr, "generators", [])
        for generator in generators:
            iter_taint, _ = self._taint(generator.iter, local)
            if taint is None:
                taint = iter_taint
            iter_alias = self._iter_alias_provenance(generator.iter, local)
            self._bind_target(
                generator.target, local, generator, value_taint=iter_taint,
                value_callable_alias=iter_alias,
            )
            for condition in generator.ifs:
                condition_taint, _ = self._taint(condition, local)
                if taint is None:
                    taint = condition_taint
        for attribute in ("elt", "key", "value"):
            item = getattr(expr, attribute, None)
            if item is None:
                continue
            item_taint, _ = self._taint(item, local)
            if taint is None:
                taint = item_taint
        return taint, None

    # -- calls -----------------------------------------------------------
    def _eval_args(self, call: ast.Call, env: _CapabilityEnv) -> list[str | None]:
        taints: list[str | None] = []
        for argument in call.args:
            taints.append(self._taint(argument, env)[0])
        for keyword in call.keywords:
            taints.append(self._taint(keyword.value, env)[0])
        return taints

    def _capability_call_name(self, expr: ast.expr) -> str | None:
        """Name of a capability/builder function called inside a wrapper body."""
        for node in ast.walk(expr):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and (
                    node.func.id in self.critical
                    or node.func.id in self.capability_functions
                )
            ):
                return node.func.id
        return None

    def _eval_call(self, call: ast.Call, env: _CapabilityEnv) -> tuple[str | None, tuple | None]:
        kind, name = self._resolve_call(call.func, env)
        if kind == "shadowed_builtin":
            self._eval_args(call, env)
            binding = env.shadowed.get(name)
            if binding is not None:
                node, label = binding
                self._violation(
                    node, 0,
                    f"{_CAPABILITY_SHADOW_TAINT_PREFIX} name {name!r} is shadowed by "
                    f"{label}; call {self._snippet(call)!r} is not the safe builtin",
                )
            else:
                self._violation(
                    call, 0,
                    f"{_CAPABILITY_SHADOW_TAINT_PREFIX} name {name!r} is shadowed; "
                    f"call {self._snippet(call)!r} is not the safe builtin",
                )
            return None, None
        if kind == "reflect":
            return self._eval_reflect_call(call, name, env)
        if kind == "factory":
            return self._eval_factory_call(call, name, env)
        if kind == "opaque_call":
            return self._eval_opaque_call(call, name, env)
        if kind == "path":
            taints = self._eval_args(call, env)
            damaged = next((item for item in taints if item is not None), None)
            if (
                len(call.args) == 1
                and not call.keywords
                and isinstance(call.args[0], ast.Name)
                and call.args[0].id == "__file__"
            ):
                return "module anchor path", None
            if damaged is not None:
                self._violation(
                    call, 0,
                    f"Path constructor receives capability/anchor argument {damaged}",
                )
            return None, None
        if kind == "type":
            return self._eval_type_call(call, env)
        if kind == "guard":
            taints = self._eval_args(call, env)
            damaged = next((item for item in taints if item is not None), None)
            if damaged is not None:
                self._violation(
                    call, 0,
                    f"guard function {name!r} receives capability/guard argument {damaged}",
                )
            return None, None
        if kind == "super":
            self._eval_args(call, env)
            return None, None
        if kind == "safe_builtin":
            taints = self._eval_args(call, env)
            damaged = next((item for item in taints if item is not None), None)
            if damaged is not None and name not in _CAPABILITY_TAINT_TOLERANT_BUILTINS:
                self._violation(
                    call, 0,
                    f"builtin {name!r} receives capability argument {damaged}",
                )
            return None, None
        if kind == "safe_accessor":
            return self._eval_accessor_call(call, env.accessors[name], env)
        if kind == "capability_value":
            self._taint(call.func, env)
            self._eval_args(call, env)
            self._violation(
                call, 0,
                f"call through protected/capability target {name!r} may deliver a guard",
            )
            return None, None
        # Unknown or local callable: evaluate callee and every argument.  A
        # capability/guard value passed to an unknown callable is never
        # ignored just because the output is unused or the callee unknown.
        callee_taint, callee_accessor = self._taint(call.func, env)
        if callee_accessor is not None:
            return self._eval_accessor_call(call, callee_accessor, env)
        taints = self._eval_args(call, env)
        damaged = next((item for item in taints if item is not None), None)
        callee_text = self._snippet(call.func)
        selector = self._selector_argument(call, env)
        if isinstance(call.func, ast.Call):
            self._violation(
                call, 0,
                f"call through result of unproven call {callee_text!r} is "
                "unproven dynamic dispatch",
            )
            return None, None
        if isinstance(call.func, ast.Subscript):
            detail = callee_taint or "unproven callable"
            self._violation(
                call, 0,
                f"call through container/subscript {callee_text!r} is unproven "
                f"dynamic dispatch ({detail})",
            )
            return None, None
        if isinstance(call.func, ast.Name):
            alias = env.callable_aliases.get(call.func.id)
            if alias is not None:
                self._violation(
                    call, 0,
                    f"call through detached local alias {call.func.id!r} "
                    f"({alias}) is unproven dynamic dispatch",
                )
                return None, None
            if _is_unresolved_taint(callee_taint):
                if damaged is not None:
                    self._violation(
                        call, 0,
                        f"call to unresolved/unbound free name {callee_text!r} "
                        f"receives guard/capability argument {damaged}",
                    )
                elif selector is not None:
                    self._violation(
                        call, 0,
                        f"call to unresolved/unbound free name {callee_text!r} "
                        f"receives capability selector {selector!r}",
                    )
                else:
                    self._violation(
                        call, 0,
                        f"call to unresolved/unbound free name {callee_text!r} "
                        "is unproven dynamic dispatch",
                    )
                return None, None
            if call.func.id in env.opaque_params and (call.args or call.keywords):
                self._violation(
                    call, 0,
                    f"call to opaque function parameter {callee_text!r} with "
                    "arguments is unproven dynamic dispatch",
                )
                return None, None
        if callee_taint is not None:
            self._violation(
                call, 0,
                f"call through capability/reflection value {callee_taint}",
            )
        elif damaged is not None:
            self._violation(
                call, 0,
                f"unknown/unapproved call {callee_text!r} receives guard/capability "
                f"argument {damaged}",
            )
        elif selector is not None:
            self._violation(
                call, 0,
                f"capability selector {selector!r} is delivered to "
                f"unknown/unapproved call {callee_text!r}",
            )
        return None, None

    def _eval_opaque_call(
        self, call: ast.Call, name: str, env: _CapabilityEnv,
    ) -> tuple[str | None, tuple | None]:
        taints = self._eval_args(call, env)
        damaged = next((item for item in taints if item is not None), None)
        if damaged is not None:
            self._violation(
                call, 0,
                f"runtime object enumeration {name!r} receives capability/guard "
                f"argument {damaged}",
            )
        return _opaque_taint(name), None

    def _eval_reflect_call(
        self, call: ast.Call, name: str, env: _CapabilityEnv,
    ) -> tuple[str | None, tuple | None]:
        taints = self._eval_args(call, env)
        if name == "getattr":
            if len(call.args) < 2:
                self._violation(call, 0, "getattr with a missing attribute argument")
                return None, None
            target_taint = taints[0]
            attr_name = _capability_constant_string(call.args[1])
            extra = [item for item in taints[2:] if item is not None]
            if extra:
                self._violation(
                    call, 0,
                    f"getattr default argument receives capability {extra[0]}",
                )
                return None, None
            if attr_name is None:
                folded = self._static_string(call.args[1], env)
                if folded is not None and self._selector_name(folded):
                    self._violation(
                        call, 0,
                        f"reflection call getattr reads capability attribute {folded!r}",
                    )
                    return None, None
                self._violation(
                    call, 0,
                    "getattr with a dynamic/unknown attribute name",
                )
                return None, None
            if (
                _capability_unsafe_name(attr_name)
                or attr_name in self.critical
                or attr_name in _CAPABILITY_CRITICAL_NAMES
            ):
                self._violation(
                    call, 0,
                    f"reflection call getattr reads capability attribute "
                    f"{attr_name!r}",
                )
                return None, None
            if attr_name in _CAPABILITY_SAFE_META_ATTRS:
                if _is_opaque_taint(target_taint):
                    return target_taint, None
                return None, None
            if target_taint is not None:
                self._violation(
                    call, 0,
                    f"getattr({target_taint}, {attr_name!r}) escapes a capability",
                )
                return f"dynamic member {attr_name!r} from getattr", None
            self._violation(
                call, 0,
                f"getattr reads unproven dynamic member {attr_name!r} from "
                f"{self._snippet(call.args[0])!r}; reflection member dispatch is refused",
            )
            return f"dynamic member {attr_name!r} from getattr", None
        self._violation(
            call, 0,
            f"reflection/dynamic call {name!r} may rewrite function code, "
            "globals or guard names",
        )
        return None, None

    def _eval_factory_call(
        self, call: ast.Call, name: str, env: _CapabilityEnv,
    ) -> tuple[str | None, tuple | None]:
        factory = name.rsplit(".", 1)[-1]
        taints = self._eval_args(call, env)
        if factory == "attrgetter":
            if call.keywords or not call.args:
                self._violation(call, 0, "attrgetter requires static literal attribute names")
                return None, None
            attributes: list[str] = []
            for argument in call.args:
                folded = _capability_constant_string(argument)
                if folded is None or not folded:
                    self._violation(
                        call, 0,
                        f"attrgetter argument is not a static literal attribute: "
                        f"{self._snippet(argument)!r}",
                    )
                    return None, None
                for segment in folded.split("."):
                    if not segment or _capability_unsafe_name(segment):
                        self._violation(
                            call, 0,
                            f"high-order attrgetter selects reflection/capability "
                            f"attribute {folded!r}",
                        )
                        return None, None
                attributes.append(folded)
            return None, ("attrgetter", tuple(attributes))
        if factory == "methodcaller":
            if not call.args:
                self._violation(call, 0, "methodcaller requires a static method name")
                return None, None
            method_name = _capability_constant_string(call.args[0])
            if method_name is None or not method_name or _capability_unsafe_name(method_name):
                self._violation(
                    call, 0,
                    f"high-order methodcaller selects reflection/dynamic method "
                    f"{method_name or self._snippet(call.args[0])!r}",
                )
                return None, None
            damaged = next(
                (item for item in [*taints[1:], *(t for t in taints if t)]),
                None,
            )
            if damaged is not None:
                self._violation(
                    call, 0,
                    f"methodcaller receives capability argument {damaged}",
                )
                return None, None
            return None, ("methodcaller", (method_name,))
        if factory == "itemgetter":
            if call.keywords or not call.args:
                self._violation(call, 0, "itemgetter requires static literal keys")
                return None, None
            keys: list[object] = []
            for argument in call.args:
                if isinstance(argument, ast.Constant) and (
                    type(argument.value) in {int, str} or argument.value is None
                ):
                    if type(argument.value) is str and _capability_unsafe_name(argument.value):
                        self._violation(
                            call, 0,
                            f"high-order itemgetter selects reflection/capability "
                            f"key {argument.value!r}",
                        )
                        return None, None
                    keys.append(argument.value)
                    continue
                folded = _capability_constant_string(argument)
                if folded is not None and not _capability_unsafe_name(folded):
                    keys.append(folded)
                    continue
                self._violation(
                    call, 0,
                    f"itemgetter argument is not a static literal key: "
                    f"{self._snippet(argument)!r}",
                )
                return None, None
            damaged = next((item for item in taints if item is not None), None)
            if damaged is not None:
                self._violation(call, 0, f"itemgetter receives capability argument {damaged}")
                return None, None
            return None, ("itemgetter", tuple(keys))
        # partial / partialmethod: bounded to a proven benign callable root and
        # capability-free arguments; attribute targets (for example
        # conn.execute or _conn.execute) and unresolved callable aliases are
        # refused instead of being trusted by method/parameter name.
        if not call.args:
            self._violation(call, 0, f"{name} requires a target callable")
            return None, None
        target = call.args[0]
        target_kind, _target_name = self._resolve_call(target, env)
        target_root_ok = (
            isinstance(target, ast.Lambda)
            or (
                isinstance(target, ast.Name)
                and target.id in env.known_callables
                and target.id not in env.shadowed
            )
            or target_kind in {"safe_builtin", "guard", "path"}
        )
        if not target_root_ok:
            self._violation(
                call, 0,
                f"{name} target {self._snippet(target)!r} is not a proven "
                "benign callable root; detached member/attribute dispatch is refused",
            )
            return None, None
        target_taint = taints[0] if taints else None
        if target_taint is not None and not _is_unresolved_taint(target_taint):
            self._violation(
                call, 0,
                f"unproven/unsafe {name} receives capability/guard target {target_taint}",
            )
            return None, None
        for item in taints[1:]:
            if item is None or _is_unresolved_taint(item):
                continue
            self._violation(
                call, 0,
                f"unproven/unsafe {name} receives capability/guard argument {item}",
            )
            return None, None
        target_accessor = self._taint(target, env)[1]
        if target_accessor is not None and target_accessor[0] == "attrgetter":
            attrs = target_accessor[1]
            if not all(attr in _CAPABILITY_SAFE_META_ATTRS for attr in attrs):
                self._violation(
                    call, 0,
                    f"unproven {name} target accessor reads {attrs!r}",
                )
                return None, None
        return None, ("partial",)

    def _eval_type_call(self, call: ast.Call, env: _CapabilityEnv) -> tuple[str | None, tuple | None]:
        taints = self._eval_args(call, env)
        damaged = next((item for item in taints if item is not None), None)
        if len(call.args) == 1 and not call.keywords:
            if damaged is not None:
                return f"type of {damaged}", None
            return None, None
        if damaged is not None:
            self._violation(
                call, 0,
                f"dynamic type(...) receives capability argument {damaged}",
            )
        return None, None

    def _eval_accessor_call(
        self, call: ast.Call, accessor: tuple, env: _CapabilityEnv,
    ) -> tuple[str | None, tuple | None]:
        kind = accessor[0]
        taints = self._eval_args(call, env)
        damaged = next((item for item in taints if item is not None), None)
        if damaged is None:
            return None, None
        if kind == "attrgetter":
            attributes = accessor[1]
            if (
                len(call.args) == 1
                and not call.keywords
                and all(attr in _CAPABILITY_SAFE_META_ATTRS for attr in attributes)
            ):
                return None, None
        self._violation(
            call, 0,
            f"high-order accessor {kind} receives capability/guard argument {damaged}",
        )
        return None, None

    # -- bindings and statements ----------------------------------------
    def _bind_target(
        self, target: ast.expr, env: _CapabilityEnv, node: ast.AST,
        *, value_taint: str | None = None, value_accessor: tuple | None = None,
        value_constant: object = _STATIC_MISSING,
        value_callable_alias: str | None = None,
        value_known_callable: bool = False,
    ) -> None:
        if isinstance(target, ast.Name):
            name = target.id
            if (
                name in self.critical
                or name in _CAPABILITY_CRITICAL_NAMES
                or name in self.protected_functions
            ):
                self._violation(
                    node, 0,
                    f"protected/capability name {name!r} is rebound; the proof "
                    "requires one canonical binding",
                )
            env.bindings.pop(name, None)
            env.modules.pop(name, None)
            env.accessors.pop(name, None)
            env.taints.pop(name, None)
            env.constants.pop(name, None)
            env.callable_aliases.pop(name, None)
            env.known_callables.discard(name)
            env.opaque_params.discard(name)
            env.known.add(name)
            if (
                name in _CAPABILITY_SHADOWABLE_BUILTINS
                and name not in env.shadowed
            ):
                env.shadowed[name] = (node, self._binding_label(node, name))
            if value_accessor is not None:
                env.accessors[name] = value_accessor
            if value_taint is not None:
                env.taints[name] = value_taint
            if value_constant is not _STATIC_MISSING:
                env.constants[name] = value_constant
            if value_callable_alias is not None:
                env.callable_aliases[name] = value_callable_alias
            if value_known_callable and value_accessor is None and value_taint is None:
                env.known_callables.add(name)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self._bind_target(
                    item, env, node,
                    value_taint=value_taint, value_accessor=value_accessor,
                    value_callable_alias=value_callable_alias,
                    value_known_callable=value_known_callable,
                )
            return
        if isinstance(target, ast.Starred):
            self._bind_target(
                target.value, env, node,
                value_taint=value_taint, value_accessor=value_accessor,
                value_callable_alias=value_callable_alias,
                value_known_callable=value_known_callable,
            )
            return
        if isinstance(target, (ast.Attribute, ast.Subscript)):
            self._taint(target, env)

    def _walk_body(self, statements: list[ast.stmt], env: _CapabilityEnv) -> None:
        for statement in statements:
            self._walk_stmt(statement, env)

    def _walk_stmt(self, statement: ast.stmt, env: _CapabilityEnv) -> None:
        if id(statement) in self.benign:
            return
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            self._apply_import(statement, env)
            return
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._walk_function(statement, env)
            return
        if isinstance(statement, ast.ClassDef):
            self._walk_class(statement, env)
            return
        if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            value = statement.value
            taint, accessor = (
                self._taint(value, env) if value is not None else (None, None)
            )
            alias = (
                self._alias_provenance(value, env)
                if value is not None and taint is None and accessor is None
                else None
            )
            known_callable = value is not None and taint is None and accessor is None and (
                isinstance(value, ast.Lambda)
                or (
                    isinstance(value, ast.Name)
                    and value.id in env.known_callables
                    and value.id not in env.shadowed
                )
            )
            if isinstance(statement, ast.Assign):
                targets = statement.targets
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
            else:
                targets = [statement.target]
            single_name = (
                len(targets) == 1
                and isinstance(targets[0], ast.Name)
                and not isinstance(statement, ast.AugAssign)
            )
            for target in targets:
                static_value = (
                    self._static_value(value, env) if value is not None
                    else _STATIC_MISSING
                )
                self._bind_target(
                    target, env, statement,
                    value_taint=taint, value_accessor=accessor,
                    value_constant=static_value,
                    value_callable_alias=alias if single_name else None,
                    value_known_callable=known_callable and single_name,
                )
            if taint is not None:
                self._violation(
                    statement, 1,
                    f"capability value {taint} is bound/assigned",
                )
            return
        if isinstance(statement, ast.Expr):
            taint, _ = self._taint(statement.value, env)
            if taint is not None:
                self._violation(
                    statement, 1,
                    f"capability value {taint} escapes in an expression statement",
                )
            return
        if isinstance(statement, ast.If):
            self._walk_test(statement.test, env)
            self._walk_body(statement.body, env)
            self._walk_body(statement.orelse, env)
            return
        if isinstance(statement, ast.While):
            self._walk_test(statement.test, env)
            self._walk_body(statement.body, env)
            self._walk_body(statement.orelse, env)
            return
        if isinstance(statement, (ast.For, ast.AsyncFor)):
            iter_taint, _ = self._taint(statement.iter, env)
            if iter_taint is not None and not _is_unresolved_taint(iter_taint):
                self._violation(
                    statement, 0,
                    f"loop iterable carries capability value {iter_taint}",
                )
            iter_alias = self._iter_alias_provenance(statement.iter, env)
            self._bind_target(
                statement.target, env, statement, value_taint=iter_taint,
                value_callable_alias=iter_alias,
            )
            self._walk_body(statement.body, env)
            self._walk_body(statement.orelse, env)
            return
        if isinstance(statement, (ast.With, ast.AsyncWith)):
            for item in statement.items:
                context_taint, _ = self._taint(item.context_expr, env)
                if context_taint is not None:
                    self._violation(
                        statement, 0,
                        f"with-context expression carries capability {context_taint}",
                    )
                if item.optional_vars is not None:
                    self._bind_target(
                        item.optional_vars, env, statement,
                        value_taint=context_taint,
                    )
            self._walk_body(statement.body, env)
            return
        if isinstance(statement, ast.Try):
            self._walk_body(statement.body, env)
            for handler in statement.handlers:
                if handler.type is not None:
                    type_taint, _ = self._taint(handler.type, env)
                    if type_taint is not None:
                        self._violation(
                            handler, 0,
                            f"exception type carries capability {type_taint}",
                        )
                if handler.name is not None:
                    # ``except ... as name`` is a real binding: a protected or
                    # capability name here replaces the module prototype (and is
                    # cleared at handler exit), so reject it like any rebind.
                    self._bind_target(
                        self._pattern_ast_name(handler.name), env, handler,
                    )
                self._walk_body(handler.body, env)
            self._walk_body(statement.orelse, env)
            self._walk_body(statement.finalbody, env)
            return
        if isinstance(statement, ast.Return):
            if statement.value is not None:
                taint, _ = self._taint(statement.value, env)
                if taint is not None:
                    self._violation(
                        statement, 1,
                        f"function returns capability value {taint}",
                    )
            return
        if isinstance(statement, (ast.Yield, ast.YieldFrom)):
            return
        if isinstance(statement, ast.Expr):
            return
        if isinstance(statement, ast.Raise):
            if statement.exc is not None:
                taint, _ = self._taint(statement.exc, env)
                if taint is not None:
                    self._violation(statement, 1, f"raised value carries capability {taint}")
            if statement.cause is not None:
                taint, _ = self._taint(statement.cause, env)
                if taint is not None:
                    self._violation(statement, 1, f"raise cause carries capability {taint}")
            return
        if isinstance(statement, ast.Assert):
            self._walk_test(statement.test, env)
            if statement.msg is not None:
                taint, _ = self._taint(statement.msg, env)
                if taint is not None:
                    self._violation(statement, 1, f"assert message carries capability {taint}")
            return
        if isinstance(statement, ast.Delete):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    self._bind_target(target, env, statement)
                else:
                    self._taint(target, env)
            return
        if isinstance(statement, ast.AnnAssign):
            return
        if isinstance(statement, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
            return
        if isinstance(statement, ast.Match):
            taint, _ = self._taint(statement.subject, env)
            if taint is not None and not _is_unresolved_taint(taint):
                self._violation(statement, 0, f"match subject carries capability {taint}")
            for case in statement.cases:
                bindings: list[tuple[str, ast.AST]] = []
                self._pattern_bindings(case.pattern, bindings)
                for name, pattern_node in bindings:
                    self._bind_target(
                        self._pattern_ast_name(name), env, pattern_node,
                    )
                if case.guard is not None:
                    self._walk_test(case.guard, env)
                self._walk_body(case.body, env)
            return
        # Fallback for other statements: walk child statements and expressions.
        for child in ast.iter_child_nodes(statement):
            if isinstance(child, ast.stmt):
                self._walk_stmt(child, env)
            elif isinstance(child, ast.expr):
                taint, _ = self._taint(child, env)
                if taint is not None:
                    self._violation(child, 1, f"capability value {taint} escapes")

    def _walk_test(self, test: ast.expr, env: _CapabilityEnv) -> None:
        taint, _ = self._taint(test, env)
        if taint is not None:
            self._violation(test, 1, f"condition carries capability/guard value {taint}")

    def _walk_function(
        self, function: ast.FunctionDef | ast.AsyncFunctionDef, env: _CapabilityEnv,
        *, in_class: bool = False,
    ) -> None:
        if in_class and function.name in _CAPABILITY_CLASS_DUNDERS:
            self._violation(
                function, 0,
                f"inline class defines capability/descriptor dunder {function.name!r}",
            )
        if function.name in self.protected_functions:
            top_defs = self.top_functions.get(function.name, [])
            if function in top_defs:
                if len(top_defs) > 1:
                    self._violation(
                        function, 0,
                        f"protected/capability function name {function.name!r} is "
                        f"defined {len(top_defs)} times; the module prototype is "
                        "ambiguous",
                    )
            elif top_defs and not in_class:
                self._violation(
                    function, 0,
                    f"protected/capability function name {function.name!r} is "
                    "redefined inside a nested scope",
                )
        top_defs = self.top_functions.get(function.name, [])
        identity_sensitive = (
            not in_class
            and function in top_defs
            and (
                function.name in self.capability_functions
                or function.name in self.critical
            )
        )
        if identity_sensitive and function.decorator_list:
            self._violation(
                function, 0,
                f"protected/capability function {function.name!r} is decorated; "
                "the module prototype is not provably the function's own body",
            )
        for decorator in function.decorator_list:
            taint, _ = self._taint(decorator, env)
            if taint is not None and not _is_unresolved_taint(taint):
                self._violation(
                    decorator, 0,
                    f"decorator expression carries capability {taint}",
                )
        arguments = function.args
        for default in [*arguments.defaults, *arguments.kw_defaults]:
            if default is None:
                continue
            taint, _ = self._taint(default, env)
            if taint is not None:
                self._violation(
                    default, 0,
                    f"function default value carries capability {taint}",
                )
        local = self._child_env(env, arguments)
        self._record_known(function.name, function, env, callable_def=True)
        env.bindings.pop(function.name, None)
        env.modules.pop(function.name, None)
        env.accessors.pop(function.name, None)
        env.taints.pop(function.name, None)
        env.constants.pop(function.name, None)
        env.callable_aliases.pop(function.name, None)
        env.opaque_params.discard(function.name)
        self._precollect_scope(function.body, local)
        self._precollect_imports(function.body, local)
        self._walk_body(function.body, local)

    def _walk_class(self, klass: ast.ClassDef, env: _CapabilityEnv) -> None:
        for decorator in klass.decorator_list:
            taint, _ = self._taint(decorator, env)
            if taint is not None:
                self._violation(decorator, 0, f"class decorator carries capability {taint}")
        for base in klass.bases:
            taint, _ = self._taint(base, env)
            if taint is not None:
                self._violation(base, 0, f"class base carries capability {taint}")
        for keyword in klass.keywords:
            taint, _ = self._taint(keyword.value, env)
            if taint is not None:
                self._violation(
                    keyword.value, 0,
                    f"class keyword carries capability {taint}",
                )
        self._record_known(klass.name, klass, env)
        env.bindings.pop(klass.name, None)
        env.modules.pop(klass.name, None)
        env.accessors.pop(klass.name, None)
        env.taints.pop(klass.name, None)
        env.constants.pop(klass.name, None)
        env.callable_aliases.pop(klass.name, None)
        env.opaque_params.discard(klass.name)
        local = _copy_env(env)
        self._precollect_scope(klass.body, local)
        self._precollect_imports(klass.body, local)
        for statement in klass.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._walk_function(statement, local, in_class=True)
            elif isinstance(statement, ast.ClassDef):
                self._walk_class(statement, local)
            elif isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr, ast.If)):
                targets: list[ast.expr] = []
                if isinstance(statement, ast.Assign):
                    targets = list(statement.targets)
                elif isinstance(statement, ast.AnnAssign):
                    targets = [statement.target]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in _CAPABILITY_CLASS_DUNDERS:
                        self._violation(
                            target, 0,
                            f"inline class defines capability/descriptor metadata "
                            f"{target.id!r}",
                        )
                self._walk_stmt(statement, local)
            else:
                self._walk_stmt(statement, local)

    def run(self) -> tuple[int, str] | None:
        env = _CapabilityEnv()
        self._precollect_scope(self.tree.body, env)
        self._precollect_imports(self.tree.body, env)
        self._walk_body(self.tree.body, env)
        return self._problem()


def _capability_escape_problem(
    tree: ast.Module, critical_functions: set[str] | frozenset[str],
) -> tuple[int, str] | None:
    """Bounded fail-closed capability scan shared by all public literal APIs."""
    return _CapabilityScanner(tree, critical_functions).run()


def _capability_audit_problem(
    tree: ast.Module,
    function_name: str | None = None,
    *,
    critical_functions: set[str] | frozenset[str] | None = None,
) -> tuple[int, str] | None:
    """Unified capability-escape audit for literal proofs and local overlays.

    This is the exact scanner used by ``prove_stock_code_in_list``,
    ``evaluate_literal_sql`` and ``evaluate_call_site_sql``.  A caller that
    accepts a non-canonical/local overlay (for example the main scanner's
    local update contract, which may legitimately read ``Path(__file__).name``
    as file metadata) can invoke this before accepting that overlay.  The
    return value is ``(line, detail)`` for the first escape, or ``None`` when
    this bounded scan found none.  ``None`` is only 'no capability escape
    found', never an SQL or authorization proof.

    Unlike ``prove_stock_code_in_list`` this audit does not apply the strict
    canonical-bootstrap shape rules, so an Unsupported result from the public
    proof can be classified as a strict-shape refusal (not a capability
    escape) when this returns ``None``.  When it returns a problem the caller
    must refuse the overlay even if the local contract would otherwise prove
    its SQL shape.
    """
    critical: set[str] = set(_CRITICAL_BOOTSTRAP_NAMES)
    if function_name is not None:
        names, _top_defs, _callees = _proof_function_names(tree, function_name)
        critical |= names
    if critical_functions is not None:
        critical |= set(critical_functions)
    return _capability_escape_problem(tree, frozenset(critical))



def _static_proof_problem(
    tree: ast.Module, function_name: str,
) -> tuple[int, str] | None:
    rebind = _critical_rebind_problem(tree, function_name)
    if rebind is not None:
        return rebind
    function_names, _top_defs, _callees = _proof_function_names(tree, function_name)
    reflection = _reflection_alias_problem(tree, function_names)
    capability = _capability_escape_problem(tree, function_names)
    if reflection is None:
        return capability
    if capability is None:
        return reflection
    reflection_line, reflection_detail = reflection
    capability_line, capability_detail = capability
    if capability_line < reflection_line and not (
        _capability_shared_token(reflection_detail, capability_detail)
    ):
        return capability
    return reflection


_CAPABILITY_SHARED_NAMES = (
    _CAPABILITY_CLASS_DUNDERS
    | _CAPABILITY_UNSAFE_PLAIN_ATTRS
    | _HARD_REFLECT_ATTRS
    | _CONDITIONAL_REFLECT_ATTRS
    | _CAPABILITY_OPERATOR_FACTORIES
    | _CAPABILITY_FUNCTOOLS_FACTORIES
    | _CAPABILITY_CRITICAL_NAMES
    | frozenset({
        "getattr", "setattr", "delattr", "vars", "locals", "eval", "exec",
        "compile", "__import__", "breakpoint", "type",
    })
)


def _capability_shared_token(left: str, right: str) -> bool:
    """True when both diagnostics name the same capability primitive."""
    left_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", left))
    right_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", right))
    left_names = left_tokens & _CAPABILITY_SHARED_NAMES
    right_names = right_tokens & _CAPABILITY_SHARED_NAMES
    return bool(left_names & right_names)


def _located_problem_reason(
    problem: tuple[int, str], *, bootstrap: bool,
) -> str:
    line, detail = problem
    if bootstrap:
        return _bootstrap_reject(line, detail)
    return f"literal proof rejected at line {line}: {detail}"


def _canonical_bootstrap_facts(tree: ast.Module) -> _BootstrapFacts:
    """Recognize and fully validate the canonical PROJECT_ROOT bootstrap.

    This is the single structural recognizer shared by the public literal
    proof and callers that slice the same AST. It never treats a slice as
    automatically safe: the complete module must first prove canonical
    import sys, canonical from pathlib import Path, the unique
    PROJECT_ROOT = Path(__file__).resolve().parents[1] binding and only the
    strict if str(PROJECT_ROOT) not in sys.path: sys.path.insert(0,
    str(PROJECT_ROOT)) statement. Any other sys/registry, guard-name,
    reflection, dynamic-namespace or alias context stays Unsupported.
    """
    if not _bootstrap_like(tree):
        return _BootstrapFacts(False, None, None, frozenset())
    inventory = BindingInventory(tree)
    module_scope = inventory.module_scope_id

    # 1. Builtin/guard-name shadowing: the bootstrap itself calls str and
    # the validator guard relies on len/str; no local rebinding is benign.
    for name in ("str", "len", "builtins"):
        events = inventory.bindings(name)
        if events:
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    events[0].line,
                    f"guard builtin {name!r} is rebound/shadowed",
                ),
                None,
                frozenset(),
            )
    for name in sorted(_GUARD_NAMES - {"str", "len", "re", "builtins"}):
        events = inventory.bindings(name, owner=module_scope)
        if events:
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    events[0].line,
                    f"guard name {name!r} is rebound/shadowed",
                ),
                None,
                frozenset(),
            )
    re_events = inventory.bindings("re", owner=module_scope)
    if re_events and not (
        len(re_events) == 1
        and re_events[0].kind == "import"
        and re_events[0].import_source == "re"
        and not re_events[0].conditional
        and re_events[0].unproven is None
        and re_events[0].escape is None
    ):
        return _BootstrapFacts(
            True,
            _bootstrap_reject(re_events[0].line, "guard name 're' is rebound"),
            None,
            frozenset(),
        )

    # 2. Canonical imports: one exact import sys and one exact
    # from pathlib import Path at module top level, no aliases/duplicates.
    sys_imports = [
        node for node in tree.body
        if isinstance(node, ast.Import)
        and len(node.names) == 1
        and node.names[0].name == "sys"
        and node.names[0].asname is None
    ]
    path_imports = [
        node for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module == "pathlib"
        and node.level == 0
        and len(node.names) == 1
        and node.names[0].name == "Path"
        and node.names[0].asname is None
    ]
    canonical_sys_import = sys_imports[0] if sys_imports else None
    canonical_path_import = path_imports[0] if path_imports else None
    if not sys_imports or not path_imports:
        missing_parts: list[str] = []
        if not sys_imports:
            missing_parts.append("top-level 'import sys'")
        if not path_imports:
            missing_parts.append("top-level 'from pathlib import Path'")
        missing_text = (
            "missing canonical " + " and ".join(missing_parts)
        )
        top_level_ids = {id(node) for node in tree.body}
        offenders: list[tuple[int, int, str]] = []

        def add_offender(node: ast.AST, detail: str) -> None:
            line = getattr(node, "lineno", None)
            if isinstance(line, int):
                offenders.append((
                    line, getattr(node, "col_offset", 0), detail,
                ))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root == "builtins":
                        add_offender(
                            node,
                            "guard name 'builtins' is rebound/shadowed by an "
                            "extra import",
                        )
                        continue
                    if root not in _BOOTSTRAP_FORBIDDEN_IMPORT_ROOTS:
                        continue
                    if root == "sys" and node is canonical_sys_import:
                        continue
                    outside = id(node) not in top_level_ids
                    if outside:
                        add_offender(
                            node,
                            f"found 'import {alias.name}' outside the module "
                            "top level instead of top-level 'import sys'",
                        )
                    elif root == "sys":
                        if alias.name != "sys":
                            add_offender(
                                node,
                                f"found non-canonical 'import {alias.name}' "
                                "instead of top-level 'import sys'",
                            )
                        elif alias.asname is not None:
                            add_offender(
                                node,
                                f"found aliased 'import sys as {alias.asname}' "
                                "(top-level import sys may not be aliased)",
                            )
                        else:
                            add_offender(
                                node,
                                "found 'import sys' combined with other names "
                                "(top-level import sys must stand alone)",
                            )
                    elif root == "pathlib":
                        if not sys_imports and path_imports:
                            add_offender(
                                node,
                                f"found non-canonical 'import {alias.name}' "
                                "where top-level 'import sys' is missing",
                            )
                        elif alias.name != "pathlib":
                            add_offender(
                                node,
                                f"found 'import {alias.name}' instead of "
                                "top-level 'from pathlib import Path'",
                            )
                        else:
                            add_offender(
                                node,
                                "found 'import pathlib' instead of top-level "
                                "'from pathlib import Path'",
                            )
                    else:
                        add_offender(
                            node,
                            f"found extra non-canonical {root!r} import",
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.level != 0:
                    bound = set(_import_local_names(node)) & {
                        "sys", "Path", "PROJECT_ROOT", "__file__",
                    }
                    if bound:
                        add_offender(
                            node,
                            f"relative import binds protected name(s) "
                            f"{sorted(bound)}",
                        )
                    continue
                module = (node.module or "").split(".")[0]
                if module == "builtins":
                    add_offender(
                        node,
                        "guard name 'builtins' is rebound/shadowed by an "
                        "extra import",
                    )
                    continue
                if module not in _BOOTSTRAP_FORBIDDEN_IMPORT_ROOTS:
                    continue
                if node is canonical_path_import:
                    continue
                if module == "pathlib":
                    if not sys_imports and path_imports:
                        names = ", ".join(alias.name for alias in node.names)
                        add_offender(
                            node,
                            f"found non-canonical 'from pathlib import {names}' "
                            "where top-level 'import sys' is missing",
                        )
                    elif (
                        len(node.names) == 1
                        and node.names[0].name == "Path"
                        and node.names[0].asname is not None
                    ):
                        add_offender(
                            node,
                            f"found 'from pathlib import Path as "
                            f"{node.names[0].asname}' (top-level Path may "
                            "not be aliased)",
                        )
                    else:
                        add_offender(
                            node,
                            "found non-canonical 'from pathlib import ...' "
                            "instead of top-level 'from pathlib import Path'",
                        )
                elif module == "sys":
                    names = ", ".join(alias.name for alias in node.names)
                    add_offender(
                        node,
                        f"found 'from sys import {names}' which does not bind "
                        "sys (requires top-level 'import sys')",
                    )
                else:
                    add_offender(
                        node,
                        f"found extra non-canonical {module!r} import",
                    )
        if offenders:
            offenders.sort(key=lambda item: (item[0], item[1]))
            line, _column, detail = offenders[0]
            return _BootstrapFacts(
                True,
                _bootstrap_reject(line, f"{missing_text}; {detail}"),
                None,
                frozenset(),
            )
        return _BootstrapFacts(
            True,
            _bootstrap_reject(None, f"{missing_text} (none found)"),
            None,
            frozenset(),
        )
    sys_import = sys_imports[0]
    path_import = path_imports[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if node is sys_import:
                    if alias.name != "sys" or alias.asname is not None:
                        return _BootstrapFacts(
                            True,
                            _bootstrap_reject(
                                node.lineno,
                                "canonical import sys may not be aliased",
                            ),
                            None,
                            frozenset(),
                        )
                    continue
                if root in _BOOTSTRAP_FORBIDDEN_IMPORT_ROOTS:
                    if root == "builtins":
                        return _BootstrapFacts(
                            True,
                            _bootstrap_reject(
                                node.lineno,
                                "guard name 'builtins' is rebound/shadowed by an "
                                "extra import",
                            ),
                            None,
                            frozenset(),
                        )
                    return _BootstrapFacts(
                        True,
                        _bootstrap_reject(
                            node.lineno,
                            f"extra non-canonical {root!r} import",
                        ),
                        None,
                        frozenset(),
                    )
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if node.level != 0:
                continue
            if module in _BOOTSTRAP_FORBIDDEN_IMPORT_ROOTS:
                if node is path_import:
                    continue
                if module == "builtins":
                    return _BootstrapFacts(
                        True,
                        _bootstrap_reject(
                            node.lineno,
                            "guard name 'builtins' is rebound/shadowed by an "
                            "extra import",
                        ),
                        None,
                        frozenset(),
                    )
                return _BootstrapFacts(
                    True,
                    _bootstrap_reject(
                        node.lineno,
                        f"extra non-canonical {module!r} import",
                    ),
                    None,
                    frozenset(),
                )
            if any(alias.name == "*" for alias in node.names):
                return _BootstrapFacts(
                    True,
                    _bootstrap_reject(
                        node.lineno,
                        "star import hides guard/registry names",
                    ),
                    None,
                    frozenset(),
                )
            for local in _import_local_names(node):
                if local in {"PROJECT_ROOT", "__file__"}:
                    return _BootstrapFacts(
                        True,
                        _bootstrap_reject(
                            node.lineno,
                            f"import binds protected name {local!r}",
                        ),
                        None,
                        frozenset(),
                    )

    # 3. Unique bindings for sys/Path/PROJECT_ROOT/__file__ and the unique
    # canonical root assignment. Original nodes/line numbers stay in the
    # diagnostics.
    for name, source_name in (
        ("sys", "import"),
        ("Path", "import_from"),
    ):
        events = inventory.bindings(name)
        expected_node = sys_import if name == "sys" else path_import
        if not (
            len(events) == 1
            and events[0].kind == source_name
            and events[0].scope_id == module_scope
            and _event_matches(events[0], expected_node)
            and not events[0].conditional
            and events[0].unproven is None
            and events[0].escape is None
            and (name != "sys" or events[0].import_source == "sys")
            and (name != "Path" or (
                events[0].import_source == "pathlib"
                and events[0].imported_name == "Path"
            ))
        ):
            extra = next(
                (event for event in events if not _event_matches(event, expected_node)),
                events[0] if events else None,
            )
            line = extra.line if extra is not None else None
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    line,
                    f"protected name {name!r} is not the single canonical "
                    f"{source_name}",
                ),
                None,
                frozenset(),
            )
    root_stores: list[ast.AST] = []
    root_assigns: list[ast.Assign] = []
    for node in ast.walk(tree):
        if (
            (
                isinstance(node, ast.Name)
                and node.id == "PROJECT_ROOT"
                and isinstance(node.ctx, (ast.Store, ast.Del))
            )
            or (isinstance(node, ast.arg) and node.arg == "PROJECT_ROOT")
            or (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == "PROJECT_ROOT"
            )
        ):
            root_stores.append(node)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "PROJECT_ROOT"
        ):
            root_assigns.append(node)
    root_events = inventory.bindings("PROJECT_ROOT")
    if not (
        len(root_stores) == 1
        and len(root_assigns) == 1
        and isinstance(root_stores[0], ast.Name)
        and root_assigns[0].targets[0] is root_stores[0]
        and len(root_events) == 1
        and root_events[0].kind == "assign"
        and _event_matches(root_events[0], root_assigns[0])
        and not root_events[0].conditional
        and root_events[0].unproven is None
        and root_events[0].escape is None
    ):
        canonical_stores = (
            {root_assigns[0].targets[0]} if root_assigns else set()
        )
        extra_store = next(
            (store for store in root_stores if store not in canonical_stores),
            None,
        )
        extra_event = next(
            (
                event for event in root_events
                if not (root_assigns and _event_matches(event, root_assigns[0]))
            ),
            root_events[0] if root_events else None,
        )
        line = (
            extra_store.lineno
            if extra_store is not None and hasattr(extra_store, "lineno")
            else (extra_event.line if extra_event is not None else None)
        )
        return _BootstrapFacts(
            True,
            _bootstrap_reject(
                line,
                "PROJECT_ROOT must have exactly one module-level assignment",
            ),
            None,
            frozenset(),
        )
    root_assign = root_assigns[0]
    if not _file_root_path_expr_ok(root_assign.value):
        return _BootstrapFacts(
            True,
            _bootstrap_reject(
                root_assign.lineno,
                "PROJECT_ROOT is not bound to the literal "
                "Path(__file__).resolve().parents[1] root",
            ),
            None,
            frozenset(),
        )

    # __file__ is the module anchor; any store/delete or dynamic member write
    # would let a fake root pass the structural shape.
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "__file__" and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            return _BootstrapFacts(
                True,
                _bootstrap_reject(node.lineno, "__file__ is rebound/deleted"),
                None,
                frozenset(),
            )
        if isinstance(node, ast.arg) and node.arg == "__file__":
            return _BootstrapFacts(
                True,
                _bootstrap_reject(node.lineno, "__file__ is shadowed"),
                None,
                frozenset(),
            )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == "__file__":
            return _BootstrapFacts(
                True,
                _bootstrap_reject(node.lineno, "__file__ is shadowed"),
                None,
                frozenset(),
            )
        if isinstance(node, ast.Attribute) and node.attr == "__file__" and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            return _BootstrapFacts(
                True,
                _bootstrap_reject(node.lineno, "__file__ is rebound"),
                None,
                frozenset(),
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {
            "setattr", "delattr",
        } and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value == "__file__":
            return _BootstrapFacts(
                True,
                _bootstrap_reject(node.lineno, "__file__ is rebound"),
                None,
                frozenset(),
            )

    # 4. Root assignment ordering and the strict bootstrap If.
    body_index = {id(node): index for index, node in enumerate(tree.body)}
    if not (
        id(sys_import) in body_index
        and id(path_import) in body_index
        and id(root_assign) in body_index
    ):
        return _BootstrapFacts(
            True,
            _bootstrap_reject(None, "bootstrap statements must be module-level"),
            None,
            frozenset(),
        )
    bootstrap_ifs = [
        node for node in tree.body
        if isinstance(node, ast.If) and _bootstrap_guard_if_ok(node)
    ]
    registry_present = any(
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
        and node.attr in _BOOTSTRAP_REGISTRY_ATTRS
        for node in ast.walk(tree)
    )
    guard_if: ast.If | None = None
    insert_call: ast.AST | None = None
    if bootstrap_ifs:
        if len(bootstrap_ifs) != 1:
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    bootstrap_ifs[1].lineno,
                    "requires exactly one strict if str(PROJECT_ROOT) not in "
                    "sys.path: sys.path.insert(0, str(PROJECT_ROOT)) statement",
                ),
                None,
                frozenset(),
            )
        guard_if = bootstrap_ifs[0]
        if not (
            body_index[id(sys_import)] < body_index[id(root_assign)]
            and body_index[id(path_import)] < body_index[id(root_assign)]
            and body_index[id(root_assign)] < body_index[id(guard_if)]
        ):
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    guard_if.lineno,
                    "imports/PROJECT_ROOT must precede the guarded sys.path insert",
                ),
                None,
                frozenset(),
            )
        insert_call = guard_if.body[0].value
        if not isinstance(insert_call, ast.Call):
            return _BootstrapFacts(
                True,
                _bootstrap_reject(guard_if.lineno, "bootstrap body is not an insert"),
                None,
                frozenset(),
            )
    elif registry_present:
        candidate_if = next(
            (
                node for node in tree.body
                if isinstance(node, ast.If)
                and any(
                    isinstance(item, ast.Attribute)
                    and isinstance(item.value, ast.Name)
                    and item.value.id == "sys"
                    for item in ast.walk(node.test)
                )
            ),
            None,
        )
        candidate_attr = next(
            (
                node for node in ast.walk(tree)
                if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "sys"
            ),
            None,
        )
        failure_line = (
            candidate_if.lineno
            if candidate_if is not None
            else (candidate_attr.lineno if candidate_attr is not None else None)
        )
        return _BootstrapFacts(
            True,
            _bootstrap_reject(
                failure_line,
                "requires exactly one strict if str(PROJECT_ROOT) not in "
                "sys.path: sys.path.insert(0, str(PROJECT_ROOT)) statement",
            ),
            None,
            frozenset(),
        )

    # 5. Any other sys/registry operation, alias or reflection/dynamic call
    # remains Unsupported; only the exact guard_if nodes are benign. An
    # already-sliced canonical body (imports + unique root binding, no
    # sys.path operation left) is valid as the scanner's sliced-tree input;
    # every other check below still applies to that exact body.
    registry_nodes = (
        {
            id(item) for item in ast.walk(guard_if)
            if isinstance(item, ast.Attribute)
            and isinstance(item.value, ast.Name)
            and item.value.id == "sys"
            and item.attr in _BOOTSTRAP_REGISTRY_ATTRS
        }
        if guard_if is not None
        else set()
    )
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "sys"
            and node.attr in _BOOTSTRAP_REGISTRY_ATTRS
            and id(node) not in registry_nodes
        ):
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    node.lineno,
                    f"non-canonical sys.{node.attr} operation",
                ),
                None,
                frozenset(),
            )
    allowed_sys_names = (
        {
            id(item) for item in ast.walk(guard_if)
            if isinstance(item, ast.Name) and item.id == "sys"
        }
        if guard_if is not None
        else set()
    )
    parents = _bootstrap_parents(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "sys" and id(node) not in allowed_sys_names:
            parent = parents.get(id(node))
            if isinstance(parent, ast.Attribute) and parent.value is node and parent.attr not in _BOOTSTRAP_REGISTRY_ATTRS:
                continue
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    node.lineno,
                    "sys module is aliased/escaped outside the canonical bootstrap",
                ),
                None,
                frozenset(),
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and node.func.id in _BOOTSTRAP_REFLECT_CALLS)
            or (isinstance(node.func, ast.Attribute) and node.func.attr in _BOOTSTRAP_REFLECT_ATTRS)
        ):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            detail = (
                f"reflection/dynamic call {name!r} may patch guard names or "
                "import hooks"
            )
            if name == "getattr" and len(node.args) >= 2:
                attribute = node.args[1]
                if (
                    isinstance(attribute, ast.Constant)
                    and isinstance(attribute.value, str)
                    and attribute.value in _BENIGN_META_ATTRS
                ):
                    # Explicitly tested benign metadata read (fn.__name__ etc.).
                    continue
                if (
                    isinstance(attribute, ast.Constant)
                    and isinstance(attribute.value, str)
                    and (
                        attribute.value in _HARD_REFLECT_ATTRS
                        or attribute.value in _CONDITIONAL_REFLECT_ATTRS
                        or attribute.value in _REFLECTION_CALL_ATTRS
                    )
                ):
                    detail = (
                        f"reflection/dynamic getattr of {attribute.value!r} on "
                        f"{ast.unparse(node.args[0])} "
                        "may read/write function code, globals or guard names"
                    )
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    node.lineno,
                    detail,
                ),
                None,
                frozenset(),
            )
        if isinstance(node, ast.Name) and node.id == "__builtins__":
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    node.lineno,
                    "reflection through __builtins__ may patch guard names",
                ),
                None,
                frozenset(),
            )
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id in {"Path", "sys"} for target in targets):
                continue
            if _bare_alias_names(node.value, frozenset({"Path", "sys"})):
                return _BootstrapFacts(
                    True,
                    _bootstrap_reject(
                        node.lineno,
                        "alias assignment of protected Path/sys name",
                    ),
                    None,
                    frozenset(),
                )

    # 6. Only the exact insert call and local literal mappings are benign
    # namespace mutations; everything else could patch guard/registry names.
    for mutation in inventory.mutations():
        if insert_call is not None and mutation.node is insert_call:
            continue
        local_literal = (
            mutation.receiver_kind == "literal_collection"
            and mutation.source_kind == "literal"
            and not mutation.native
            and mutation.unproven in {None, "dynamic_namespace_key"}
        )
        if local_literal:
            continue
        target = mutation.target
        if mutation.name in _GUARD_NAMES:
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    mutation.line,
                    f"mutation of guard name {mutation.name!r} through "
                    f"{mutation.receiver_kind}/{mutation.namespace}",
                ),
                None,
                frozenset(),
            )
        if isinstance(target, str) and (
            target.startswith("sys.")
            or (isinstance(mutation.base, str) and mutation.base.startswith("sys"))
        ):
            return _BootstrapFacts(
                True,
                _bootstrap_reject(
                    mutation.line,
                    f"non-canonical sys registry operation {target!r}",
                ),
                None,
                frozenset(),
            )
        return _BootstrapFacts(
            True,
            _bootstrap_reject(
                mutation.line,
                f"non-canonical namespace mutation {target!r} through "
                f"{mutation.receiver_kind}/{mutation.namespace} may patch "
                "guard names",
            ),
            None,
            frozenset(),
        )

    # 7. Unproven facts: only ordinary validator/function-local call-shape
    # facts and dynamic dict keys of literal mappings are permitted; the
    # canonical insert attribute-identity fact is anchored by node.
    for fact in inventory.unproven():
        if insert_call is not None and fact.node is insert_call:
            continue
        if fact.reason in _BOOTSTRAP_ALLOWED_UNPROVEN:
            continue
        return _BootstrapFacts(
            True,
            _bootstrap_reject(
                fact.line,
                f"unproven {fact.reason} may patch guard names or import hooks",
            ),
            None,
            frozenset(),
        )

    node_ids = (
        frozenset(id(item) for item in ast.walk(guard_if))
        if guard_if is not None
        else frozenset()
    )
    return _BootstrapFacts(True, None, guard_if, node_ids)


def _slice_canonical_bootstrap(
    tree: ast.Module, facts: _BootstrapFacts,
) -> ast.Module:
    """Copy only the module body minus the verified bootstrap If node."""
    guard_if = facts.guard_if
    if guard_if is None:
        return ast.Module(body=list(tree.body), type_ignores=list(tree.type_ignores))
    return ast.Module(
        body=[node for node in tree.body if node is not guard_if],
        type_ignores=list(tree.type_ignores),
    )


def prove_stock_code_in_list(
    module: ast.Module,
    function_name: str,
) -> StockCodeInListProof | Unsupported:
    """Prove an AND-narrowed IN suffix is limited to validated digit strings.

    Requirements, all structural: a top-level assignment binds the result of a
    validator called with the function's own parameter unchanged; the validator
    body normalizes to 6 characters and rejects non-digits; a ``join`` over that
    validated variable builds ``'<code>'`` elements; the final SQL appends
    ``AND <column>.stock_code IN ({in_list})`` to a literal module constant that
    already contains a WHERE. Only the clause shape is proven: no concrete code
    value, no row scope, and no authorization (yes/lock) is claimed here.

    A module carrying the canonical PROJECT_ROOT sys.path bootstrap is first
    validated structurally on the complete tree (canonical imports, unique
    root binding, strict guarded insert and no other namespace/reflection
    context) and only then proven on the same body nodes with that one
    verified If removed; the original nodes, lines and bindings are preserved.
    A bootstrap-looking but non-canonical context is Unsupported, never
    silently treated as safe.
    """
    bootstrap = _canonical_bootstrap_facts(module)
    if bootstrap.present and bootstrap.problem is not None:
        return Unsupported(bootstrap.problem)
    static_problem = _static_proof_problem(module, function_name)
    if static_problem is not None:
        return Unsupported(
            _located_problem_reason(static_problem, bootstrap=bootstrap.present)
        )
    if bootstrap.present and bootstrap.guard_if is not None:
        module = _slice_canonical_bootstrap(module, bootstrap)
    evaluator = _LiteralEvaluator(module)
    inventory = evaluator.inventory
    try:
        func = evaluator.unique_function(function_name)
        if func.decorator_list:
            _refuse(f"builder {function_name!r} is decorated; its body is not the callable")
        builder_scope = inventory.scope_id_of(func)
        if builder_scope is None:
            _refuse(f"builder {function_name!r} has no inventory scope")
        for index, statement in enumerate(func.body):
            if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                continue
            join_target = _LiteralEvaluator._single_name_target(statement)
            if join_target is None:
                continue
            join_info = _find_in_join(func, join_target)
            if join_info is None:
                continue
            separator, iterable, element_name = join_info
            iterable_event = _single_event(inventory, iterable, builder_scope)
            if (
                iterable_event is None
                or iterable_event.kind not in {"assign", "ann_assign"}
                or iterable_event.conditional
                or iterable_event.unproven
                or iterable_event.escape
            ):
                _refuse(f"IN iterable {iterable!r} has ambiguous/conditional bindings")
            join_event = _single_event(inventory, join_target, builder_scope)
            if (
                join_event is None
                or join_event.kind not in {"assign", "ann_assign"}
                or not _event_matches(join_event, statement)
                or join_event.conditional
                or join_event.unproven
                or join_event.escape
            ):
                _refuse(f"IN list {join_target!r} is rebound after the join")
            binding = _validator_binding(func, iterable)
            if binding is None:
                _refuse(
                    f"IN iterable {iterable!r} is not bound from a validator call with "
                    "the function's own parameter"
                )
            validator_name, arguments = binding
            validator = evaluator.unique_function(validator_name)
            evidence = _prove_six_digit_validator(module, validator)
            parameter = arguments[0]
            validator_index = next(
                (
                    position
                    for position, candidate in enumerate(func.body)
                    if isinstance(candidate, (ast.Assign, ast.AnnAssign))
                    and _LiteralEvaluator._single_name_target(candidate) == iterable
                ),
                None,
            )
            if validator_index is None or validator_index >= index:
                _refuse(f"IN list {join_target!r} is built before its validator binding")
            validator_statement = func.body[validator_index]
            if not _event_matches(iterable_event, validator_statement):
                _refuse(f"IN iterable {iterable!r} is not this validator assignment")
            parameter_event = _single_event(inventory, parameter, builder_scope)
            if (
                parameter_event is None
                or parameter_event.kind != "param"
                or parameter_event.conditional
                or parameter_event.unproven
                or parameter_event.escape
            ):
                _refuse(f"caller parameter {parameter!r} is rebound before the IN list")
            suffix = _find_and_suffix(func, join_target, evaluator, separator)
            if suffix is None:
                _refuse(
                    f"IN list {join_target!r} is not the final appended AND-narrowing "
                    "suffix over a WHERE-bearing literal constant"
                )
            final = func.body[-1]
            assert isinstance(final, ast.Return)
            if any(_statement_always_returns(item) for item in func.body[:-1]):
                _refuse(f"builder {function_name!r} final SQL return is unreachable")
            base_constant, column, clause_template, base_target = suffix
            base_event = _single_event(inventory, base_constant, inventory.module_scope_id)
            base_statement = evaluator.constants.get(base_constant)
            local_base_events = inventory.bindings(
                base_constant, owner=builder_scope
            )
            if (
                base_event is None
                or base_event.kind not in {"assign", "ann_assign"}
                or base_statement is None
                or not _event_matches(base_event, base_statement)
                or base_event.conditional
                or base_event.unproven
                or base_event.escape
                or any(
                    (mutation.name is None or mutation.name == base_constant)
                    and (
                        mutation.native
                        or mutation.namespace
                        in {"module_dict", "builtins", "builtins_dict", "sys.modules"}
                    )
                    for mutation in inventory.mutations()
                )
                or local_base_events
            ):
                base_line = (
                    local_base_events[0].line
                    if local_base_events
                    else (base_event.line if base_event is not None else None)
                )
                where = f" at line {base_line}" if base_line is not None else ""
                _refuse(
                    f"base SQL constant {base_constant!r} is not an immutable "
                    f"module literal{where}"
                )
            for node in ast.walk(func):
                if not isinstance(node, ast.Return) or node is final:
                    continue
                if node.value is None or not _safe_early_return(
                    node.value, evaluator, base_constant
                ):
                    _refuse(
                        f"builder {function_name!r} has a reachable early return that is "
                        "not the same base SQL constant"
                    )
            return StockCodeInListProof(
                function=function_name,
                validator=validator_name,
                parameter=parameter,
                column=column,
                separator=separator,
                element_template=f"'{{{element_name}}}'",
                clause_template=clause_template,
                base_constant=base_constant,
                narrowing="and_suffix",
                target_table=base_target.table,
                target_schema=base_target.schema,
                evidence=tuple(evidence)
                + base_target.evidence
                + (
                    "native syntax oracle: base and formed base+AND-IN SQL parse "
                    "as one :memory: statement",
                ),
            )
        _refuse(f"function {function_name!r} has no join-built IN list")
    except _Refused as error:
        return Unsupported(str(error))
