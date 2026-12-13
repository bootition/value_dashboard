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
import re
from collections.abc import Mapping
from dataclasses import dataclass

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
    evidence: tuple[str, ...]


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


def _iterable_items(value: object, what: str) -> tuple[object, ...]:
    if isinstance(value, _DictLiteral):
        return tuple(key for key, _value in value.pairs)
    if isinstance(value, tuple):
        return value
    _refuse(f"{what} is not a provably literal ordered collection")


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
        self.functions: dict[str, ast.FunctionDef] = {}
        self.constants: dict[str, ast.Assign | ast.AnnAssign] = {}
        self.ambiguous: set[str] = set()
        self._constant_cache: dict[str, tuple[_Alt, ...]] = {}
        self._constant_busy: set[str] = set()
        for node in module.body:
            if isinstance(node, ast.FunctionDef):
                self._register(self.functions, node.name, node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                target = self._single_name_target(node)
                if target is not None:
                    self._register(self.constants, target, node)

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
        return self.functions[name]

    # -- module constants -------------------------------------------------

    def constant(self, name: str, depth: int) -> tuple[_Alt, ...]:
        if name in self._constant_cache:
            return self._constant_cache[name]
        if name in self._constant_busy:
            _refuse(f"circular module constant reference through {name!r}")
        statement = self.constants.get(name)
        if statement is None or statement.value is None:
            _refuse(f"global name {name!r} is not a provable literal constant")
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
        if func.name in path:
            _refuse(f"recursive builder call through {func.name!r}")
        path = (*path, func.name)
        scope = _FuncScope(func=func, params=dict(params), locals={})
        assignments = [
            node
            for node in func.body
            if isinstance(node, (ast.Assign, ast.AnnAssign))
        ]
        targets: dict[str, int] = {}
        for node in assignments:
            target = self._single_name_target(node)
            if target is not None:
                targets[target] = targets.get(target, 0) + 1
        rebound = {name for name, count in targets.items() if count > 1}
        rebound |= set(params).intersection(targets)
        for index, statement in enumerate(func.body):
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
                if target in rebound:
                    _refuse(f"builder local {target!r} is rebound; identity not provable")
                scope.locals[target] = _Bound(
                    alts=self.eval_expr(statement.value, scope, depth + 1),
                )
                continue
            if isinstance(statement, ast.Return):
                if statement.value is None:
                    _refuse("builder function returns without a value")
                if index != len(func.body) - 1:
                    _refuse("builder function has statements after return")
                return self.eval_expr(statement.value, scope, depth + 1)
            _refuse(
                f"builder function {func.name!r} uses unsupported statement "
                f"{type(statement).__name__}"
            )
        _refuse(f"builder function {func.name!r} has no final return")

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
            return [((), bool(test.value))]
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return [
                (conds, not truth)
                for conds, truth in self._decide_test(test.operand, scope, depth + 1)
            ]
        if isinstance(test, ast.Name):
            bound = self.lookup(test.id, scope, depth + 1)
            if bound.alts is not None:
                return [(alt.conds, bool(alt.value)) for alt in bound.alts]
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


def _assigned_names(func: ast.FunctionDef) -> set[str]:
    """Every name the owner body may write (conservative call-site guard)."""
    assigned: set[str] = set()
    for node in ast.walk(func):
        targets: list[ast.expr] = []
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            if isinstance(node, ast.Assign):
                targets.extend(node.targets)
            else:
                targets.append(node.target)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            targets.append(node.target)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            targets.append(node.optional_vars)
        for target in targets:
            for child in ast.walk(target):
                if isinstance(child, ast.Name):
                    assigned.add(child.id)
    return assigned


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
        if owner is not None:
            rebound = _assigned_names(owner)
            supplied_names = set(bindings or {})
            parameter_names = {argument.arg for argument in owner.args.args}
            parameter_names |= {argument.arg for argument in owner.args.kwonlyargs}
            argument_expressions = [*call.args, *(kw.value for kw in call.keywords)]
            for expression in argument_expressions:
                for node in ast.walk(expression):
                    if not isinstance(node, ast.Name):
                        continue
                    if node.id in rebound:
                        _refuse(
                            f"call-site argument {node.id!r} is rebound in the owner body"
                        )
                    if node.id in parameter_names and node.id not in supplied_names:
                        _refuse(
                            f"call-site argument {node.id!r} is unbound at the owner"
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
                elif action == "update":
                    cursor = _expect_word(tokens, cursor, "set")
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


def _strip_string_methods(node: ast.expr, methods: set[str]) -> ast.expr:
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in methods
        and len(node.args) <= 1
        and not node.keywords
    ):
        if node.args and not isinstance(node.args[0], ast.Constant):
            _refuse("string strip argument is not a literal")
        node = node.func.value
    return node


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


def _guard_atoms(test: ast.expr, name: str) -> set[str] | None:
    """Collect recognized invalid-value checks from one reject guard."""
    if isinstance(test, ast.BoolOp):
        if not isinstance(test.op, ast.Or):
            return None
        found: set[str] = set()
        for part in test.values:
            atoms = _guard_atoms(part, name)
            if atoms is None:
                return None
            found.update(atoms)
        return found or None
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        if isinstance(test.operand, ast.BoolOp):
            return None
        return _guard_atoms(test.operand, name)
    if isinstance(test, ast.Call) and isinstance(test.func, ast.Attribute):
        if (
            isinstance(test.func.value, ast.Name)
            and test.func.value.id == name
            and test.func.attr in {"isdigit", "isdecimal", "isnumeric"}
            and not test.args
            and not test.keywords
        ):
            return {f"{name}.{test.func.attr}()"}
        if (
            test.func.attr == "fullmatch"
            and len(test.args) == 2
            and isinstance(test.func.value, ast.Name)
            and test.func.value.id == "re"
        ):
            pattern = test.args[0]
            if not (isinstance(pattern, ast.Constant) and isinstance(pattern.value, str)):
                return None
            normalized = pattern.value
            if re.fullmatch(r"\^?\[0-9\]\{6\}\$?", normalized):
                return {"re.fullmatch([0-9]{6})"}
            if re.fullmatch(r"\^?\\d\{6\}\$?", normalized):
                return {"re.fullmatch(\\d{6})"}
            return None
        return None
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.NotEq)
        and isinstance(test.left, ast.Call)
        and isinstance(test.left.func, ast.Name)
        and test.left.func.id == "len"
        and len(test.left.args) == 1
        and isinstance(test.left.args[0], ast.Name)
        and test.left.args[0].id == name
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == 6
    ):
        return {f"len({name}) != 6"}
    return None


def _guard_checks(test: ast.expr, name: str) -> set[str] | None:
    """Require a guard that rejects both non-digits and non-6-length values."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return None
    checks = _guard_atoms(test, name)
    if not checks:
        return None
    digit = any(
        marker.startswith((f"{name}.is", "re.fullmatch")) for marker in checks
    )
    length = any(marker.startswith("len(") for marker in checks)
    if not digit:
        return None
    if not length and not any(marker.startswith("re.fullmatch") for marker in checks):
        return None
    return checks


def _prove_six_digit_validator(func: ast.FunctionDef) -> list[str]:
    """Prove a validator body returns only 6-character digit strings."""
    if func.args.vararg is not None or func.args.kwarg is not None:
        _refuse(f"validator {func.name!r} uses varargs")
    if func.args.posonlyargs or func.args.kwonlyargs:
        _refuse(f"validator {func.name!r} has an unsupported parameter shape")
    if len(func.args.args) != 1:
        _refuse(f"validator {func.name!r} does not take exactly one codes argument")
    input_name = func.args.args[0].arg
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


def _constant_contains_where(evaluator: _LiteralEvaluator, name: str, seen: set[str]) -> bool:
    if name in seen:
        return False
    seen.add(name)
    statement = evaluator.constants.get(name)
    if statement is None or statement.value is None:
        return False
    for node in ast.walk(statement.value):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "where" in node.value.casefold()
        ):
            return True
        if (
            isinstance(node, ast.Name)
            and node.id in evaluator.constants
            and _constant_contains_where(evaluator, node.id, seen)
        ):
            return True
    return False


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


def _find_and_suffix(
    func: ast.FunctionDef, join_target: str, evaluator: _LiteralEvaluator,
) -> tuple[str, str, str] | None:
    """Find `base + f"... AND <column> IN ({join_target})"` as the final return."""
    for statement in func.body:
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
        base_root = _strip_string_methods(base, {"strip", "lstrip", "rstrip"})
        base_constant: str | None = None
        if isinstance(base_root, ast.Name) and base_root.id in evaluator.constants:
            if not _constant_contains_where(evaluator, base_root.id, set()):
                return None
            base_constant = base_root.id
        else:
            return None
        return base_constant, column, f"{prefix}{{{join_target}}}{closing}"
    return None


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
    """
    evaluator = _LiteralEvaluator(module)
    try:
        func = evaluator.unique_function(function_name)
        # Locate every join-built IN list at function top level.
        for statement in func.body:
            if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
                continue
            if not isinstance(statement.targets[0], ast.Name):
                continue
            join_target = statement.targets[0].id
            join_info = _find_in_join(func, join_target)
            if join_info is None:
                continue
            separator, iterable, element_name = join_info
            binding = _validator_binding(func, iterable)
            if binding is None:
                _refuse(
                    f"IN iterable {iterable!r} is not bound from a validator call with "
                    "the function's own parameter"
                )
            validator_name, arguments = binding
            validator = evaluator.unique_function(validator_name)
            evidence = _prove_six_digit_validator(validator)
            parameter = arguments[0]
            suffix = _find_and_suffix(func, join_target, evaluator)
            if suffix is None:
                _refuse(
                    f"IN list {join_target!r} is not an appended AND-narrowing suffix over "
                    "a WHERE-bearing literal constant"
                )
            base_constant, column, clause_template = suffix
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
                evidence=tuple(evidence),
            )
        _refuse(f"function {function_name!r} has no join-built IN list")
    except _Refused as error:
        return Unsupported(str(error))
