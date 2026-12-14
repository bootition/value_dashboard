'''Unified pure-AST binding and namespace-mutation inventory.

This module answers one bounded question for static provers: which names a
Python module binds, in which owner scope and with which syntax, and which
namespaces the module mutates through globals()/locals()/vars(), setattr(),
attribute stores, mapping stores or sys.modules.  It never executes the
analysed source, never authorises a name, never turns an unknown into a safe
default and never interprets arbitrary expressions.

Facts are deliberately exposed as events, not as a bool:

    inventory = BindingInventory(ast_tree)
    owner = inventory.scope_id_of(function_node)
    history = inventory.bindings('normalized', owner=owner, value_only=True)
    if len(history) != 1 or history[0].node is not expected_assign:
        ...  # rebind or no unique binding; this inventory only supplied facts
    inventory.ambiguity('normalized', owner=owner)  # the >1 events themselves
    inventory.mutations(name='re')  # literal plus unknown-name mutations
    inventory.unproven(owner=owner)  # star import, dynamic key, nonlocal, ...

Scopes are Python lexical owners (module, function, class, lambda,
comprehension).  A parameter or local assignment in a nested function is
never merged into the module owner.  global/nonlocal declarations redirect
the effective owner and keep the syntactic scope on the event; an unresolved
nonlocal and a star import are marked unproven instead of being dropped.
Namespace mutation keys that are not literal strings are tainted and kept.
Unresolved dynamic execution (exec/eval/compile), dynamic import
(__import__), object-dict namespace writes, fast-locals writes and unresolved
type parameters are all reported as Unproven instead of being dropped.

Traversal order contract
========================
``before`` is one stable, unique integer order assigned by the AST traversal of
this module.  It is not runtime order, branch dominance, loop iteration count,
cooldown or call count.  if/else bodies are visited in source order and share
the same order space; callers must combine this inventory with their own
reachability/control-flow proof before declaring a name unchanged at a point.

Alias and lookup limits
=======================
Order-aware lookup is used only for alias assignment boundaries (for example
``alias = exec`` before a later ``def exec``) and dynamic call classification.
It is not runtime SSA, dominance, reachability or call-count analysis; other
lookups are flow-insensitive traversal order.  Unknown aliases (containers,
importlib, dynamic getattr, unresolved receivers) collapse to dynamic/Unproven
instead of a native claim.  Module-level ``locals()``/``globals()`` denote the
module dict; function fast-locals and class-body ``locals()``/``vars()`` writes
are reported but marked unproven because their runtime effect is not proven.

``before`` must be an AST node visited by this inventory.  Foreign/unvisited
nodes and position tuples raise ``BeforeUnsupported`` instead of silently
falling back to line/column.  A NamedExpr's own binding is allocated after its
RHS traversal, so ``before=namedexpr_node`` excludes that own binding.

Conditional facts
=================
Bindings inside non-literal if/while/for/with/try/match/IfExp/comprehension
filter bodies carry ``conditional=True``; mutations from those sites carry the
same flag.  They are facts, not runtime dominance: callers must add their own
reachability proof.  Literal ``if True``/``if False`` bodies use the bounded
rule and only the taken branch is visited.  Conditional native import/rebind
makes later call resolution uncertain and yields
``Unproven(conditional_binding_unresolved)`` instead of a native proof.

BoolOp short-circuit
====================
For ``and``/``or`` only the first operand is unconditional; later operands
carry conditional provenance except when the first literal bounds the result
(``True and ...`` evaluates later operands, ``False and ...`` skips them;
``False or ...`` evaluates, ``True or ...`` skips).  Nested operands inherit
the outer conditional provenance and each inner BoolOp follows the same rule.

Alias RHS limits
================
Conditional provenance is decided before value-node typing: a conditionally
bound alias and any BoolOp/IfExp RHS are dynamic/native=False and uncertain
even when one branch looks like an import module.  A name alias keeps a
module/namespace identity only for an ``import`` module object (including
``sys``) or a proven ``globals()/locals()/vars()`` call.  ``Subscript`` RHS,
unknown ``Call`` RHS, constants and other wrapped expressions become
dynamic/native=False with ``unproven_alias_expression``/
``unproven_alias_object``; literal dict/list/set/tuple collections keep their
existing mapping object semantics and are never reported as an import module.
The resulting conditional provenance propagates to later mutations
(``conditional`` and ``conditional_binding_unresolved``).

Receiver/source kinds
=====================
``receiver_kind`` and ``source_kind`` are structured facts, defaulting to
``unknown``/``None`` for backward compatibility.  ``import_module`` means a
real ``import m`` module object (source is the module name);
``native_namespace`` means a proven builtins/sys.modules/globals()/locals()/
vars() context or a proven module-object ``__dict__`` (source names it);
``literal_collection`` means a single plain Name bound directly to a literal
dict/list/tuple/set (source ``literal``); ``object`` means an ordinary object,
function or from-import value; ``unknown`` means unresolved.  A lexical
``namespace`` label is not an imported-module identity, and ``native=True`` is
only a recognised native context, not a safety proof: dynamic/conditional/
unproven facts may coexist and must be combined by the consumer.
'''

from __future__ import annotations

import ast
import pathlib
from dataclasses import dataclass

__all__ = [
    'BINDING_KINDS',
    'VALUE_BINDING_KINDS',
    'BeforeUnsupported',
    'BindingEvent',
    'BindingInventory',
    'NamespaceMutation',
    'Scope',
    'Unproven',
]

VALUE_BINDING_KINDS = frozenset(
    {
        'assign',
        'ann_assign',
        'aug_assign',
        'walrus',
        'for',
        'async_for',
        'comprehension',
        'with',
        'async_with',
        'except',
        'import',
        'import_from',
        'def',
        'class',
        'param',
        'lambda_param',
        'match_capture',
        'match_star',
        'match_mapping_rest',
    }
)
BINDING_KINDS = VALUE_BINDING_KINDS | frozenset(
    {
        'annotation',
        'delete',
        'global',
        'nonlocal',
        'import_star',
        'type_alias',
        'type_param',
    }
)

_FUNCTION_KINDS = frozenset({'function', 'lambda', 'comprehension'})

_MUTATING_METHODS = frozenset(
    {
        'update',
        'setdefault',
        'pop',
        'popitem',
        'clear',
        'append',
        'extend',
        'insert',
        'remove',
        'reverse',
        'sort',
        '__setitem__',
        '__delitem__',
    }
)


@dataclass(frozen=True)
class Scope:
    '''Python lexical owner of a binding; parent links follow source nesting.'''

    scope_id: str
    kind: str
    name: str
    qualname: str
    node: ast.AST
    parent_id: str | None
    line: int
    column: int
    order: int


@dataclass(frozen=True)
class BindingEvent:
    '''One syntactic name binding or declaration; never a proof by itself.'''

    name: str
    kind: str
    scope_id: str
    syntactic_scope_id: str
    line: int
    column: int
    order: int
    value_binding: bool
    node: ast.AST
    site: ast.AST
    value_node: ast.expr | None = None
    import_source: str | None = None
    imported_name: str | None = None
    import_level: int = 0
    escape: str | None = None
    unproven: str | None = None
    conditional: bool = False
    simple_target: bool = False


@dataclass(frozen=True)
class NamespaceMutation:
    '''One namespace write/delete, with the affected target and taint state.

    ``namespace`` is the lexical scope label chosen for the receiver (for
    example ``module_mapping`` or ``sys.modules``); it is not an authority and
    not proof of an imported module object.  ``receiver_kind``/``source_kind``
    are the structured receiver provenance: ``import_module`` (real module
    object), ``native_namespace`` (proven builtins/sys.modules/globals/locals/
    vars or a proven module ``__dict__``), ``literal_collection`` (a single
    plain Name bound directly to a dict/list/tuple/set literal), ``object``
    (ordinary object/function/from-import value), ``unknown`` (unresolved).
    ``native=True`` only means a native module/namespace context was
    recognised for this fact; it is not a safety proof.  ``dynamic``,
    ``conditional`` and ``unproven`` may be combined with it, and consumers
    must combine all fields instead of treating one bool as proof.
    '''

    kind: str
    namespace: str
    target: str
    base: str
    name: str | None
    dynamic: bool
    native: bool
    scope_id: str
    affected_scope_id: str | None
    line: int
    column: int
    order: int
    node: ast.AST
    via_getattr: bool = False
    unproven: str | None = None
    conditional: bool = False
    receiver_kind: str = 'unknown'
    source_kind: str | None = None


@dataclass(frozen=True)
class Unproven:
    '''A fact the inventory could not resolve; callers must stay conservative.'''

    reason: str
    scope_id: str
    line: int
    column: int
    order: int
    node: ast.AST
    detail: str | None = None


class BeforeUnsupported(ValueError):
    '''``before`` must be a traced AST node; other inputs are not guessed.'''


@dataclass(frozen=True)
class _RawBinding:
    name: str
    kind: str
    node: ast.AST
    site: ast.AST
    syntactic_scope_id: str
    value_binding: bool
    value_node: ast.expr | None
    import_source: str | None
    imported_name: str | None
    import_level: int
    line: int
    column: int
    order: int
    unproven: str | None
    conditional: bool = False
    simple_target: bool = False


@dataclass(frozen=True)
class _RawMutation:
    kind: str
    target: ast.expr
    scope_id: str
    operation: str
    line: int
    column: int
    order: int
    conditional: bool = False


@dataclass(frozen=True)
class _Receiver:
    namespace: str
    base: str
    native: bool
    dynamic: bool
    via_getattr: bool
    unproven: str | None
    conditional: bool = False
    kind: str = 'unknown'
    source_kind: str | None = None


def _literal_truth(expr: ast.AST) -> bool | None:
    '''Bounded truthiness for plain literals; unknown stays None.'''
    if isinstance(expr, ast.Constant):
        return bool(expr.value)
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
        elements = getattr(expr, 'elts', None)
        if elements is None:
            return len(expr.keys) == 0
        return len(elements) > 0
    return None


def _rhs_conditional(expr: ast.AST) -> bool:
    '''BoolOp/IfExp RHS may evaluate to more than one holder/value.'''
    return isinstance(expr, (ast.BoolOp, ast.IfExp))


def _node_line(node: ast.AST) -> int:
    value = getattr(node, 'lineno', None)
    return value if isinstance(value, int) else 0


def _node_column(node: ast.AST) -> int:
    value = getattr(node, 'col_offset', None)
    return value if isinstance(value, int) else 0


def _expr_text(expr: ast.AST | None, depth: int = 0) -> str:
    '''Bounded human-readable expression text; never evaluated.'''
    if expr is None or depth > 6:
        return '<expr>'
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return f'{_expr_text(expr.value, depth + 1)}.{expr.attr}'
    if isinstance(expr, ast.Constant):
        text = repr(expr.value)
        return text if len(text) <= 40 else text[:37] + '...'
    if isinstance(expr, ast.Call):
        return f'{_expr_text(expr.func, depth + 1)}(...)'
    if isinstance(expr, ast.Subscript):
        return f'{_expr_text(expr.value, depth + 1)}[...]'
    if isinstance(expr, (ast.Tuple, ast.List)):
        return '(...)'
    return f'<{type(expr).__name__}>'


def _literal_key(expr: ast.AST) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    return None


def _is_literal(expr: ast.AST) -> bool:
    return isinstance(expr, ast.Constant)


def _key_text(expr: ast.AST) -> str:
    name = _literal_key(expr)
    if name is not None:
        return repr(name)
    if isinstance(expr, ast.Constant):
        return repr(expr.value)
    return '...'


def _payload_entries(call: ast.Call) -> list[tuple[str | None, bool]]:
    '''Literal names of a dict.update payload; unknown payloads become taint.'''
    if len(call.args) > 1:
        return [(None, True)]
    if call.args:
        argument = call.args[0]
        if isinstance(argument, ast.Dict):
            entries: list[tuple[str | None, bool]] = []
            for key in argument.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    entries.append((key.value, False))
                elif key is None:
                    entries.append((None, True))
                else:
                    entries.append((None, True))
            return entries
        return [(None, True)]
    entries = []
    for keyword in call.keywords:
        if keyword.arg is None:
            entries.append((None, True))
        else:
            entries.append((keyword.arg, False))
    return entries


def _module_uses_future_annotations(module: ast.Module) -> bool:
    '''True when annotations are not evaluated at runtime (PEP 563).'''
    for statement in module.body:
        if not isinstance(statement, ast.ImportFrom) or statement.module != '__future__':
            continue
        if any(alias.name == 'annotations' for alias in statement.names):
            return True
    return False


_NAMESPACE_FUNCTIONS = frozenset(
    {
        'globals',
        'locals',
        'vars',
        'getattr',
        'setattr',
        'exec',
        'eval',
        'compile',
        '__import__',
    }
)
_TYPE_ALIAS = getattr(ast, 'TypeAlias', None)
_TRY_KINDS = (ast.Try,) + (
    (ast.TryStar,) if hasattr(ast, 'TryStar') else ()
)


class _Collector:
    '''Single bounded traversal: scopes, raw bindings, raw mutation sites.'''

    def __init__(self) -> None:
        self.scopes: dict[str, Scope] = {}
        self.raw_bindings: list[_RawBinding] = []
        self.raw_mutations: list[_RawMutation] = []
        self.raw_calls: list[tuple[ast.Call, str, int]] = []
        self.node_orders: dict[int, int] = {}
        self.node_scope_ids: dict[int, str] = {}
        self.declarations: dict[str, dict[str, set[str]]] = {}
        self.order = 0
        self.module_scope_id = '<module>'
        self.future_annotations = False
        self.conditional_depth = 0
        self._stack: list[str] = []

    def run(self, module: ast.Module) -> None:
        self.future_annotations = _module_uses_future_annotations(module)
        self._new_scope(module, 'module', '<module>')
        self._visit_body(module.body)
        self._pop_scope()

    def _touch(self, node: ast.AST) -> int:
        order = self.order
        self.order += 1
        self.node_orders[id(node)] = order
        return order

    def _current_scope(self) -> str:
        return self._stack[-1]

    def _new_scope(self, node: ast.AST, kind: str, label: str) -> str:
        order = self._touch(node)
        line = _node_line(node)
        column = _node_column(node)
        if not self._stack:
            scope_id = self.module_scope_id
            qualname = '<module>'
            name = '<module>'
        else:
            parent = self._stack[-1]
            scope_id = f'{parent}.{label}@{line}:{column}'
            qualname = f'{self.scopes[parent].qualname}.{label}'
            name = label
        self.scopes[scope_id] = Scope(
            scope_id, kind, name, qualname, node, self._stack[-1] if self._stack else None,
            line, column, order,
        )
        self.node_scope_ids[id(node)] = scope_id
        self._stack.append(scope_id)
        return scope_id

    def _pop_scope(self) -> None:
        self._stack.pop()

    def _walrus_scope(self) -> str:
        for scope_id in reversed(self._stack):
            if self.scopes[scope_id].kind != 'comprehension':
                return scope_id
        return self.module_scope_id

    def _declare(self, kind: str, names: list[str], node: ast.AST) -> None:
        scope_id = self._current_scope()
        bucket = self.declarations.setdefault(
            scope_id, {'global': set(), 'nonlocal': set()},
        )
        bucket['global' if kind == 'global' else 'nonlocal'].update(names)
        for name in names:
            self._add_binding(
                name, kind, node, node, value_binding=False, unproven=None,
            )

    def _add_binding(
        self,
        name: str,
        kind: str,
        node: ast.AST,
        site: ast.AST,
        *,
        value_binding: bool,
        value_node: ast.expr | None = None,
        scope_id: str | None = None,
        import_source: str | None = None,
        imported_name: str | None = None,
        import_level: int = 0,
        unproven: str | None = None,
        simple_target: bool = False,
    ) -> None:
        syntactic = scope_id or self._current_scope()
        order = self.order
        self.order += 1
        self.raw_bindings.append(
            _RawBinding(
                name, kind, node, site, syntactic, value_binding, value_node,
                import_source, imported_name, import_level,
                _node_line(site), _node_column(site), order, unproven,
                self.conditional_depth > 0, simple_target,
            )
        )

    def _bind_target(
        self,
        target: ast.expr,
        kind: str,
        site: ast.AST,
        value_node: ast.expr | None = None,
        *,
        scope_id: str | None = None,
        value_binding: bool = True,
        operation: str = 'store',
        simple: bool = False,
    ) -> None:
        if isinstance(target, ast.Name):
            self._touch(target)
            self._add_binding(
                target.id, kind, site, target, value_binding=value_binding,
                value_node=value_node, scope_id=scope_id, simple_target=simple,
            )
        elif isinstance(target, ast.Starred):
            self._bind_target(
                target.value, kind, site, value_node, scope_id=scope_id,
                value_binding=value_binding, operation=operation, simple=False,
            )
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._bind_target(
                    element, kind, site, value_node, scope_id=scope_id,
                    value_binding=value_binding, operation=operation,
                    simple=False,
                )
        elif isinstance(target, (ast.Attribute, ast.Subscript)):
            self._record_store(target, operation)

    def _record_store(self, target: ast.expr, operation: str) -> None:
        kind = 'attribute' if isinstance(target, ast.Attribute) else 'mapping'
        self.raw_mutations.append(
            _RawMutation(
                kind, target, self._current_scope(), operation,
                _node_line(target), _node_column(target), self._touch(target),
                self.conditional_depth > 0,
            )
        )

    def _visit_body(self, statements: list[ast.stmt]) -> None:
        for statement in statements:
            self._visit_stmt(statement)

    def _visit_conditional_body(self, statements: list[ast.stmt]) -> None:
        self.conditional_depth += 1
        try:
            self._visit_body(statements)
        finally:
            self.conditional_depth -= 1

    def _visit_stmt(self, node: ast.stmt) -> None:
        self._touch(node)
        if isinstance(node, ast.Assign):
            self._visit_expr(node.value)
            for target in node.targets:
                self._bind_target(
                    target, 'assign', node, node.value,
                    simple=(len(node.targets) == 1 and isinstance(target, ast.Name)),
                )
            return
        if isinstance(node, ast.AnnAssign):
            if not self.future_annotations:
                self._visit_expr(node.annotation)
            if node.value is None:
                if isinstance(node.target, ast.Name):
                    self._add_binding(
                        node.target.id, 'annotation', node, node.target,
                        value_binding=False,
                    )
                return
            self._visit_expr(node.value)
            self._bind_target(
                node.target, 'ann_assign', node, node.value,
                simple=isinstance(node.target, ast.Name),
            )
            return
        if isinstance(node, ast.AugAssign):
            self._visit_expr(node.value)
            self._bind_target(
                node.target, 'aug_assign', node, node.value, operation='aug_store',
            )
            return
        if isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self._add_binding(
                        target.id, 'delete', node, target, value_binding=False,
                    )
                elif isinstance(target, (ast.Attribute, ast.Subscript)):
                    self._record_store(target, 'delete')
            return
        if isinstance(node, ast.For):
            self._visit_expr(node.iter)
            self.conditional_depth += 1
            try:
                self._bind_target(node.target, 'for', node)
                self._visit_body(node.body)
                self._visit_body(node.orelse)
            finally:
                self.conditional_depth -= 1
            return
        if isinstance(node, ast.AsyncFor):
            self._visit_expr(node.iter)
            self.conditional_depth += 1
            try:
                self._bind_target(node.target, 'async_for', node)
                self._visit_body(node.body)
                self._visit_body(node.orelse)
            finally:
                self.conditional_depth -= 1
            return
        if isinstance(node, ast.With):
            for item in node.items:
                self._visit_expr(item.context_expr)
            self.conditional_depth += 1
            try:
                for item in node.items:
                    if item.optional_vars is not None:
                        self._bind_target(item.optional_vars, 'with', item)
                self._visit_body(node.body)
            finally:
                self.conditional_depth -= 1
            return
        if isinstance(node, ast.AsyncWith):
            for item in node.items:
                self._visit_expr(item.context_expr)
            self.conditional_depth += 1
            try:
                for item in node.items:
                    if item.optional_vars is not None:
                        self._bind_target(item.optional_vars, 'async_with', item)
                self._visit_body(node.body)
            finally:
                self.conditional_depth -= 1
            return
        if isinstance(node, ast.If):
            self._visit_expr(node.test)
            if isinstance(node.test, ast.Constant) and isinstance(node.test.value, bool):
                self._visit_body(node.body if node.test.value else node.orelse)
                return
            self._visit_conditional_body(node.body)
            self._visit_conditional_body(node.orelse)
            return
        if isinstance(node, ast.While):
            self._visit_expr(node.test)
            self._visit_conditional_body(node.body)
            self._visit_conditional_body(node.orelse)
            return
        if isinstance(node, _TRY_KINDS):
            self.conditional_depth += 1
            try:
                self._visit_body(node.body)
                for handler in node.handlers:
                    if handler.type is not None:
                        self._visit_expr(handler.type)
                    if handler.name is not None:
                        self._add_binding(
                            handler.name, 'except', handler, handler,
                            value_binding=True,
                        )
                    self._visit_body(handler.body)
                self._visit_body(node.orelse)
                self._visit_body(node.finalbody)
            finally:
                self.conditional_depth -= 1
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split('.')[0]
                self._add_binding(
                    name, 'import', node, alias, value_binding=True,
                    import_source=alias.name, imported_name=alias.name,
                )
            return
        if isinstance(node, ast.ImportFrom):
            source = f"{'.' * node.level}{node.module or ''}"
            for alias in node.names:
                if alias.name == '*':
                    self._add_binding(
                        '*', 'import_star', node, alias, value_binding=False,
                        import_source=source, imported_name=alias.name,
                        import_level=node.level,
                        unproven='star_import_unknown_names',
                    )
                else:
                    self._add_binding(
                        alias.asname or alias.name, 'import_from', node, alias,
                        value_binding=True, import_source=source,
                        imported_name=alias.name, import_level=node.level,
                    )
            return
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            kind = 'global' if isinstance(node, ast.Global) else 'nonlocal'
            self._declare(kind, list(node.names), node)
            return
        if _TYPE_ALIAS is not None and isinstance(node, _TYPE_ALIAS):
            self._add_binding(
                node.name.id, 'type_alias', node, node.name, value_binding=True,
            )
            type_params = getattr(node, 'type_params', ())
            if type_params:
                self._push_type_param_scope(node, type_params)
                self._visit_expr(node.value)
                self._pop_scope()
            else:
                self._visit_expr(node.value)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                self._visit_expr(decorator)
            type_params = getattr(node, 'type_params', ())
            if type_params:
                self._push_type_param_scope(node, type_params)
                self._visit_arguments_expressions(node.args)
                if node.returns is not None and not self.future_annotations:
                    self._visit_expr(node.returns)
                self._pop_scope()
            else:
                self._visit_arguments_expressions(node.args)
                if node.returns is not None and not self.future_annotations:
                    self._visit_expr(node.returns)
            self._add_binding(node.name, 'def', node, node, value_binding=True)
            self._new_scope(node, 'function', node.name)
            self._bind_parameters(node.args, node)
            self._visit_body(node.body)
            self._pop_scope()
            return
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                self._visit_expr(decorator)
            type_params = getattr(node, 'type_params', ())
            if type_params:
                self._push_type_param_scope(node, type_params)
                for base in node.bases:
                    self._visit_expr(base)
                for keyword in node.keywords:
                    self._visit_expr(keyword.value)
                self._pop_scope()
            else:
                for base in node.bases:
                    self._visit_expr(base)
                for keyword in node.keywords:
                    self._visit_expr(keyword.value)
            self._add_binding(node.name, 'class', node, node, value_binding=True)
            self._new_scope(node, 'class', node.name)
            self._visit_body(node.body)
            self._pop_scope()
            return
        if isinstance(node, ast.Match):
            self._visit_expr(node.subject)
            self.conditional_depth += 1
            try:
                for case in node.cases:
                    self._visit_pattern(case.pattern)
                    if case.guard is not None:
                        self._visit_expr(case.guard)
                    self._visit_body(case.body)
            finally:
                self.conditional_depth -= 1
            return
        if isinstance(node, (ast.Return, ast.Expr, ast.Raise, ast.Assert, ast.Yield)):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    self._visit_expr(child)
            return
        for child in ast.iter_child_nodes(node):
            self.visit(child)

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.stmt):
            self._visit_stmt(node)
        elif isinstance(node, ast.expr):
            self._visit_expr(node)
        else:
            for child in ast.iter_child_nodes(node):
                self.visit(child)

    def _visit_arguments_expressions(self, args: ast.arguments) -> None:
        for default in args.defaults:
            self._visit_expr(default)
        for default in args.kw_defaults:
            if default is not None:
                self._visit_expr(default)
        if not self.future_annotations:
            for argument in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                if argument.annotation is not None:
                    self._visit_expr(argument.annotation)
            for argument in (args.vararg, args.kwarg):
                if argument is not None and argument.annotation is not None:
                    self._visit_expr(argument.annotation)

    def _bind_parameters(
        self, args: ast.arguments, owner: ast.AST, kind: str = 'param',
    ) -> None:
        positional = [*args.posonlyargs, *args.args]
        defaults: list[ast.expr | None] = [None] * (len(positional) - len(args.defaults))
        defaults.extend(args.defaults)
        for argument, default in zip(positional, defaults, strict=True):
            self._add_binding(
                argument.arg, kind, owner, argument, value_binding=True,
                value_node=default,
            )
        if args.vararg is not None:
            self._add_binding(
                args.vararg.arg, kind, owner, args.vararg, value_binding=True,
            )
        for argument, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
            self._add_binding(
                argument.arg, kind, owner, argument, value_binding=True,
                value_node=default,
            )
        if args.kwarg is not None:
            self._add_binding(
                args.kwarg.arg, kind, owner, args.kwarg, value_binding=True,
            )

    def _push_type_param_scope(
        self, owner: ast.AST, params: tuple[ast.AST, ...] | list[ast.AST],
    ) -> None:
        self._new_scope(owner, 'type_param', '<type_params>')
        for param in params:
            name = getattr(param, 'name', None)
            if isinstance(name, str):
                self._add_binding(
                    name, 'type_param', owner, param, value_binding=True,
                )
            else:
                self._add_binding(
                    '<unresolved_type_param>', 'type_param', owner, param,
                    value_binding=False, unproven='unresolved_type_parameter',
                )
            for attribute in ('bound', 'default_value'):
                bound = getattr(param, attribute, None)
                if isinstance(bound, ast.expr):
                    self._visit_expr(bound)

    def _visit_comprehension(
        self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
    ) -> None:
        label = f'<{type(node).__name__.lower()}>'
        self._new_scope(node, 'comprehension', label)
        for index, generator in enumerate(node.generators):
            if index > 0:
                self.conditional_depth += 1
                try:
                    self._visit_expr(generator.iter)
                finally:
                    self.conditional_depth -= 1
            else:
                self._visit_expr(generator.iter)
        self.conditional_depth += 1
        try:
            for generator in node.generators:
                self._bind_target(generator.target, 'comprehension', generator)
                for condition in generator.ifs:
                    self._visit_expr(condition)
            if isinstance(node, ast.DictComp):
                self._visit_expr(node.key)
                self._visit_expr(node.value)
            else:
                self._visit_expr(node.elt)
        finally:
            self.conditional_depth -= 1
        self._pop_scope()

    def _visit_pattern(self, pattern: ast.pattern) -> None:
        self._touch(pattern)
        if isinstance(pattern, ast.MatchAs):
            if pattern.pattern is not None:
                self._visit_pattern(pattern.pattern)
            if pattern.name is not None:
                self._add_binding(
                    pattern.name, 'match_capture', pattern, pattern,
                    value_binding=True,
                )
        elif isinstance(pattern, ast.MatchStar):
            if pattern.name is not None:
                self._add_binding(
                    pattern.name, 'match_star', pattern, pattern, value_binding=True,
                )
        elif isinstance(pattern, ast.MatchMapping):
            if pattern.rest is not None:
                self._add_binding(
                    pattern.rest, 'match_mapping_rest', pattern, pattern,
                    value_binding=True,
                )
            for key in pattern.keys:
                self._visit_expr(key)
            for subpattern in pattern.patterns:
                self._visit_pattern(subpattern)
        elif isinstance(pattern, ast.MatchSequence):
            for subpattern in pattern.patterns:
                self._visit_pattern(subpattern)
        elif isinstance(pattern, ast.MatchClass):
            self._visit_expr(pattern.cls)
            for subpattern in pattern.patterns:
                self._visit_pattern(subpattern)
            for subpattern in pattern.kwd_patterns:
                self._visit_pattern(subpattern)
        elif isinstance(pattern, ast.MatchOr):
            for subpattern in pattern.patterns:
                self._visit_pattern(subpattern)
        elif isinstance(pattern, ast.MatchValue):
            self._visit_expr(pattern.value)

    def _visit_expr(self, node: ast.expr) -> None:
        self._touch(node)
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            unknown = False
            for index, value in enumerate(node.values):
                if index > 0 and unknown:
                    self.conditional_depth += 1
                    try:
                        self._visit_expr(value)
                    finally:
                        self.conditional_depth -= 1
                else:
                    self._visit_expr(value)
                truth = _literal_truth(value)
                if truth is None:
                    unknown = True
                    continue
                if (is_and and truth is False) or (not is_and and truth is True):
                    return
            return
        if isinstance(node, ast.IfExp):
            self._visit_expr(node.test)
            self.conditional_depth += 1
            try:
                self._visit_expr(node.body)
                self._visit_expr(node.orelse)
            finally:
                self.conditional_depth -= 1
            return
        if isinstance(node, ast.NamedExpr):
            self._visit_expr(node.value)
            self._bind_target(
                node.target, 'walrus', node, node.value, scope_id=self._walrus_scope(),
            )
            return
        if isinstance(node, ast.Lambda):
            self._visit_arguments_expressions(node.args)
            self._new_scope(node, 'lambda', '<lambda>')
            self._bind_parameters(node.args, node, 'lambda_param')
            self._visit_expr(node.body)
            self._pop_scope()
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            self._visit_comprehension(node)
            return
        if isinstance(node, ast.Call):
            self._record_call(node)
            self._visit_expr(node.func)
            for argument in node.args:
                self._visit_expr(argument)
            for keyword in node.keywords:
                self._visit_expr(keyword.value)
            return
        if isinstance(node, ast.Attribute):
            self._visit_expr(node.value)
            return
        if isinstance(node, ast.Subscript):
            self._visit_expr(node.value)
            self._visit_expr(node.slice)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._visit_expr(child)

    def _record_call(self, node: ast.Call) -> None:
        self.raw_calls.append(
            (node, self._current_scope(), self.node_orders.get(id(node), self.order)),
        )
        function = node.func
        if isinstance(function, ast.Name) and function.id == 'setattr':
            self._add_call_mutation(node, 'setattr')
            return
        if isinstance(function, ast.Attribute) and function.attr in _MUTATING_METHODS:
            self._add_call_mutation(node, 'mapping_call')

    def _add_call_mutation(self, node: ast.Call, kind: str) -> None:
        order = self.order
        self.order += 1
        self.raw_mutations.append(
            _RawMutation(
                kind, node, self._current_scope(), 'call',
                _node_line(node), _node_column(node), order,
                self.conditional_depth > 0,
            )
        )


class BindingInventory:
    '''Bounded facts about name bindings and namespace mutations in one module.'''

    def __init__(self, module: ast.Module) -> None:
        if not isinstance(module, ast.Module):
            raise TypeError('BindingInventory needs an ast.Module')
        collector = _Collector()
        collector.run(module)
        self._scopes = collector.scopes
        self._declarations = {
            scope_id: {
                'global': frozenset(bucket['global']),
                'nonlocal': frozenset(bucket['nonlocal']),
            }
            for scope_id, bucket in collector.declarations.items()
        }
        self._node_orders = collector.node_orders
        self._node_scope_ids = collector.node_scope_ids
        self._events = self._resolve_bindings(collector.raw_bindings)
        self._by_scope = self._index_events(self._events)
        self._mutations = self._resolve_mutations(collector.raw_mutations)
        self._dynamic_unproven = self._resolve_dynamic_calls(collector.raw_calls)
        self._unproven = self._collect_unproven()

    @classmethod
    def from_source(
        cls, source: str, filename: str = '<inventory>',
    ) -> BindingInventory:
        '''Parse source into an inventory; does not execute anything.'''
        return cls(ast.parse(source, filename=filename, mode='exec'))

    @classmethod
    def from_path(
        cls, path: str | pathlib.Path, encoding: str = 'utf-8',
    ) -> BindingInventory:
        '''Read and parse one file into an inventory; never executes it.'''
        target = pathlib.Path(path)
        return cls.from_source(target.read_text(encoding=encoding), filename=str(target))

    @property
    def module_scope_id(self) -> str:
        return '<module>'

    @property
    def module_scope(self) -> Scope:
        return self._scopes[self.module_scope_id]

    def scopes(self) -> tuple[Scope, ...]:
        return tuple(sorted(self._scopes.values(), key=lambda scope: scope.order))

    def scope(self, scope_id: str) -> Scope:
        return self._scopes[scope_id]

    def scope_id_of(self, node: ast.AST) -> str | None:
        return self._node_scope_ids.get(id(node))

    def _owner_id(self, owner: str | ast.AST | None) -> str | None:
        if owner is None:
            return None
        if isinstance(owner, ast.Module):
            return self.module_scope_id
        if isinstance(owner, str):
            if owner not in self._scopes:
                raise KeyError(f'unknown scope id {owner!r}')
            return owner
        if isinstance(owner, ast.AST):
            scope_id = self._node_scope_ids.get(id(owner))
            if scope_id is None:
                raise ValueError(f'{type(owner).__name__} is not a scope node')
            return scope_id
        raise TypeError('owner must be a scope id, a scope node or None')

    def _index_events(
        self, events: tuple[BindingEvent, ...],
    ) -> dict[str, dict[str, tuple[BindingEvent, ...]]]:
        index: dict[str, dict[str, list[BindingEvent]]] = {}
        for event in events:
            per_name = index.setdefault(event.scope_id, {})
            per_name.setdefault(event.name, []).append(event)
        return {
            scope_id: {name: tuple(items) for name, items in per_name.items()}
            for scope_id, per_name in index.items()
        }

    def _find_nonlocal_target(
        self,
        scope_id: str,
        name: str,
        candidates: dict[tuple[str, str], list[_RawBinding]],
    ) -> str | None:
        parent = self._scopes[scope_id].parent_id
        while parent is not None:
            scope = self._scopes[parent]
            if scope.kind != 'class' and (parent, name) in candidates:
                return parent
            declarations = self._declarations.get(parent)
            if declarations is not None and name in declarations['global']:
                return None
            parent = scope.parent_id
        return None

    def _resolve_bindings(
        self, raw_bindings: list[_RawBinding],
    ) -> tuple[BindingEvent, ...]:
        candidates: dict[tuple[str, str], list[_RawBinding]] = {}
        for item in raw_bindings:
            candidates.setdefault(
                (item.syntactic_scope_id, item.name), []
            ).append(item)
        events: list[BindingEvent] = []
        for item in raw_bindings:
            effective = item.syntactic_scope_id
            escape: str | None = None
            unproven = item.unproven
            declarations = self._declarations.get(item.syntactic_scope_id)
            if item.kind in ('global', 'nonlocal'):
                escape = item.kind
                if item.kind == 'nonlocal':
                    target = self._find_nonlocal_target(
                        item.syntactic_scope_id, item.name, candidates,
                    )
                    if target is None:
                        unproven = 'nonlocal_without_enclosing_binding'
            elif declarations is not None:
                if item.name in declarations['global']:
                    effective = self.module_scope_id
                    escape = 'global'
                elif item.name in declarations['nonlocal']:
                    target = self._find_nonlocal_target(
                        item.syntactic_scope_id, item.name, candidates,
                    )
                    if target is None:
                        unproven = 'nonlocal_without_enclosing_binding'
                    else:
                        effective = target
                    escape = 'nonlocal'
            events.append(
                BindingEvent(
                    item.name, item.kind, effective, item.syntactic_scope_id,
                    item.line, item.column, item.order, item.value_binding,
                    item.node, item.site, item.value_node, item.import_source,
                    item.imported_name, item.import_level, escape, unproven,
                    item.conditional, item.simple_target,
                )
            )
        events.sort(key=lambda event: event.order)
        return tuple(events)

    @staticmethod
    def _events_before(
        events: tuple[BindingEvent, ...], before_order: int | None,
    ) -> tuple[BindingEvent, ...]:
        if before_order is None:
            return events
        return tuple(event for event in events if event.order < before_order)

    def _conditional_names_for(
        self, exprs: list[ast.AST], scope_id: str, before_order: int,
    ) -> bool:
        names = {
            node.id
            for expr in exprs
            for node in ast.walk(expr)
            if isinstance(node, ast.Name)
        }
        for name in names:
            current: str | None = scope_id
            while current is not None:
                events = self._events_before(
                    self._by_scope.get(current, {}).get(name, ()), before_order,
                )
                if any(event.conditional for event in events):
                    return True
                current = self._scopes[current].parent_id
        return False

    def _lookup_name(
        self, scope_id: str, name: str, before_order: int | None = None,
    ) -> tuple[str, BindingEvent | None]:
        '''Approximate lexical lookup used only to classify receivers.

        ``before_order`` limits the visible bindings to this stable traversal
        order; this is an alias-assignment boundary, not runtime SSA/dominance.
        '''
        current: str | None = scope_id
        while current is not None:
            scope = self._scopes[current]
            declarations = self._declarations.get(current)
            if (
                declarations is not None
                and name in declarations['global']
                and current != self.module_scope_id
            ):
                return self._lookup_module(name, before_order)
            events = self._events_before(
                self._by_scope.get(current, {}).get(name, ()), before_order,
            )
            if events and events[-1].kind == 'delete':
                return 'delete', events[-1]
            if events:
                value = [
                    event for event in events
                    if event.value_binding and event.kind not in ('global', 'nonlocal')
                ]
                if value:
                    latest = value[-1]
                    if latest.kind in ('import', 'import_from'):
                        return 'import', latest
                    return ('module' if current == self.module_scope_id else 'local'), latest
                return 'local', events[-1]
            if declarations is not None and name in declarations['nonlocal']:
                current = scope.parent_id
                continue
            parent = scope.parent_id
            if parent is None:
                return 'unbound', None
            if scope.kind in _FUNCTION_KINDS and self._scopes[parent].kind == 'class':
                parent = self._scopes[parent].parent_id
            current = parent
        return 'unbound', None

    def _lookup_module(
        self, name: str, before_order: int | None = None,
    ) -> tuple[str, BindingEvent | None]:
        events = self._events_before(
            self._by_scope.get(self.module_scope_id, {}).get(name, ()),
            before_order,
        )
        if not events:
            return 'unbound', None
        if events[-1].kind == 'delete':
            return 'delete', events[-1]
        value = [
            event for event in events
            if event.value_binding and event.kind not in ('global', 'nonlocal')
        ]
        if value:
            latest = value[-1]
            if latest.kind in ('import', 'import_from'):
                return 'import', latest
            return 'module', latest
        return 'module', events[-1]

    def _resolve_dynamic_calls(
        self, raw_calls: list[tuple[ast.Call, str, int]],
    ) -> tuple[Unproven, ...]:
        '''Unbound builtin exec/eval/compile/__import__ calls are never silent.'''
        items: list[Unproven] = []
        for call, scope_id, order in raw_calls:
            conditional = self._conditional_names_for([call.func], scope_id, order)
            canonical = self._builtin_function_name(
                call.func, scope_id, before_order=order,
            )
            if conditional:
                items.append(
                    Unproven(
                        'conditional_binding_unresolved', scope_id,
                        _node_line(call), _node_column(call), order, call,
                        detail=f'{canonical or _expr_text(call.func)}(...)',
                    )
                )
                continue
            if canonical in ('exec', 'eval', 'compile'):
                reason = 'dynamic_execution'
            elif canonical == '__import__':
                reason = 'dynamic_import'
            else:
                continue
            patched = any(
                mutation.namespace == 'builtins'
                and mutation.name == canonical
                and mutation.order < order
                for mutation in self._mutations
            )
            if patched:
                reason = 'monkey_patched_builtin'
            items.append(
                Unproven(
                    reason, scope_id, _node_line(call), _node_column(call),
                    order, call, detail=f'{canonical}(...)',
                )
            )
        return tuple(items)

    def _is_builtins_module(
        self, expr: ast.AST, scope_id: str, before_order: int | None = None,
        depth: int = 0,
    ) -> bool:
        '''True only for the real builtins module or an order-local alias.'''
        if depth > 5:
            return False
        if isinstance(expr, ast.Attribute) and expr.attr == '__dict__':
            return self._is_builtins_module(expr.value, scope_id, before_order, depth + 1)
        if not isinstance(expr, ast.Name):
            return False
        fact, event = self._lookup_name(scope_id, expr.id, before_order)
        if fact == 'unbound':
            return expr.id == 'builtins'
        if fact == 'import' and event is not None:
            if event.conditional:
                return False
            if event.kind == 'import':
                return event.import_source == 'builtins'
            return event.import_source == 'builtins' and event.imported_name == 'builtins'
        if (
            fact in ('module', 'local')
            and event is not None
            and isinstance(event.value_node, (ast.Name, ast.Attribute))
            and event.value_node is not None
        ):
            if event.conditional:
                return False
            return self._is_builtins_module(
                event.value_node, event.scope_id, event.order, depth + 1,
            )
        return False

    def _builtin_function_name(
        self, expr: ast.AST, scope_id: str, depth: int = 0,
        before_order: int | None = None,
    ) -> str | None:
        '''Canonical builtin/alias name, or None when bound to something else.

        Aliases are followed only through a value binding at assignment order;
        this is not runtime SSA and does not model branch dominance.
        '''
        if depth > 5:
            return None
        if isinstance(expr, ast.Name):
            fact, event = self._lookup_name(scope_id, expr.id, before_order)
            if fact == 'unbound':
                return expr.id if expr.id in _NAMESPACE_FUNCTIONS else None
            if fact == 'import' and event is not None:
                if event.conditional:
                    return None
                if (
                    event.import_source == 'builtins'
                    and event.imported_name in _NAMESPACE_FUNCTIONS
                ):
                    return event.imported_name
                return None
            if (
                fact in ('module', 'local')
                and event is not None
                and not event.conditional
                and isinstance(
                    event.value_node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript)
                )
            ):
                return self._builtin_function_name(
                    event.value_node, event.scope_id, depth + 1, event.order,
                )
            return None
        if isinstance(expr, ast.Attribute):
            if expr.attr in _NAMESPACE_FUNCTIONS and self._is_builtins_module(
                expr.value, scope_id, before_order,
            ):
                return expr.attr
            return None
        if isinstance(expr, ast.Subscript):
            if (
                isinstance(expr.value, ast.Attribute)
                and expr.value.attr == '__dict__'
                and self._is_builtins_module(expr.value.value, scope_id, before_order)
            ):
                name = _literal_key(expr.slice)
                if name in _NAMESPACE_FUNCTIONS:
                    return name
            return None
        if isinstance(expr, ast.Call):
            canonical = self._builtin_function_name(
                expr.func, scope_id, depth + 1, before_order,
            )
            if (
                canonical == 'getattr'
                and len(expr.args) >= 2
                and self._is_builtins_module(expr.args[0], scope_id, before_order)
            ):
                name = _literal_key(expr.args[1])
                if name in _NAMESPACE_FUNCTIONS:
                    return name
            return None
        return None

    def _module_source(
        self, expr: ast.AST, scope_id: str, depth: int = 0,
        before_order: int | None = None,
    ) -> str | None:
        '''Import source when expr is proven to be a module object, else None.

        Only ``import m`` (and order-local aliases of such module objects)
        proves a module.  ``from m import obj`` binds an attribute object, never
        a source module.
        '''
        if depth > 5 or not isinstance(expr, ast.Name):
            return None
        fact, event = self._lookup_name(scope_id, expr.id, before_order)
        if fact == 'unbound':
            return 'builtins' if expr.id == 'builtins' else None
        if fact == 'import' and event is not None:
            if event.kind != 'import' or event.conditional:
                return None
            source = event.import_source or ''
            return source or None
        if (
            fact in ('module', 'local')
            and event is not None
            and not event.conditional
            and isinstance(event.value_node, ast.Name)
        ):
            return self._module_source(
                event.value_node, event.scope_id, depth + 1, event.order,
            )
        return None

    @staticmethod
    def _dict_namespace(source: str) -> str:
        return 'builtins_dict' if source == 'builtins' else 'module_dict'

    def _describe(
        self, expr: ast.AST, scope_id: str, depth: int = 0,
        before_order: int | None = None,
    ) -> _Receiver:
        '''Describe the namespace object a mutation target is reached through.'''
        if depth > 8:
            return _Receiver('dynamic', _expr_text(expr), False, True, False, 'dynamic_receiver')
        if isinstance(expr, ast.Name):
            return self._describe_name(expr.id, scope_id, depth + 1, before_order)
        if isinstance(expr, ast.Attribute):
            inner = self._describe(expr.value, scope_id, depth + 1, before_order)
            base = f'{inner.base}.{expr.attr}'
            if expr.attr == 'modules':
                source = self._module_source(expr.value, scope_id, before_order=before_order)
                if source == 'sys' and not inner.conditional:
                    return _Receiver(
                        'sys.modules', 'sys.modules', True, inner.dynamic,
                        False, inner.unproven, inner.conditional,
                        'native_namespace', 'sys.modules',
                    )
                return _Receiver(
                    'dynamic', base, False, True, True,
                    inner.unproven or 'unproven_attribute_identity',
                    inner.conditional, 'unknown', None,
                )
            if expr.attr == '__dict__':
                source = self._module_source(expr.value, scope_id, before_order=before_order)
                if source is not None and not inner.conditional:
                    return _Receiver(
                        self._dict_namespace(source), base, True,
                        inner.dynamic, inner.via_getattr, inner.unproven,
                        inner.conditional, 'native_namespace', f'{source}.__dict__',
                    )
                if inner.namespace in ('builtins', 'builtins_dict') and not inner.conditional:
                    return _Receiver(
                        'builtins_dict', base, True, inner.dynamic,
                        inner.via_getattr, inner.unproven, inner.conditional,
                        'native_namespace', 'builtins.__dict__',
                    )
                return _Receiver(
                    'object_dict', base, False, True, True,
                    inner.unproven or 'unproven_object_namespace',
                    inner.conditional, 'unknown', None,
                )
            if inner.namespace == 'object':
                return _Receiver(
                    'dynamic', base, False, True, False, inner.unproven,
                    inner.conditional, 'unknown', None,
                )
            if inner.namespace in ('builtins', 'builtins_dict'):
                return _Receiver(
                    'builtins', base, True, inner.dynamic, inner.via_getattr,
                    inner.unproven, inner.conditional, 'builtins_module', 'builtins',
                )
            return _Receiver(
                'dynamic', base, False, True, True,
                inner.unproven or 'unproven_attribute_identity',
                inner.conditional, 'unknown', None,
            )
        if isinstance(expr, ast.Call):
            return self._describe_call(expr, scope_id, depth, before_order)
        if isinstance(expr, ast.Subscript):
            inner = self._describe(expr.value, scope_id, depth + 1, before_order)
            tainted = inner.dynamic or not _is_literal(expr.slice)
            return _Receiver(
                inner.namespace, f'{inner.base}[...]', inner.native, tainted,
                False, inner.unproven or 'unproven_mapping_value',
                inner.conditional, inner.kind, inner.source_kind,
            )
        return _Receiver('dynamic', _expr_text(expr), False, True, False, 'dynamic_receiver')

    def _describe_name(
        self, name: str, scope_id: str, depth: int = 0,
        before_order: int | None = None,
    ) -> _Receiver:
        if depth > 6:
            return _Receiver('dynamic', name, False, True, False, 'dynamic_receiver')
        if name == '__builtins__':
            fact, event = self._lookup_name(scope_id, name, before_order)
            if fact == 'unbound':
                return _Receiver('builtins', name, True, False, False, None)
            if (
                fact == 'import' and event is not None
                and event.kind == 'import'
                and event.import_source == 'builtins'
                and not event.conditional
            ):
                return _Receiver('builtins', name, True, False, False, None)
            return _Receiver(
                'dynamic', name, False, True, False, 'unproven_builtins_shadowed',
            )
        if name in ('builtins', 'sys'):
            fact, event = self._lookup_name(scope_id, name, before_order)
            if fact == 'unbound':
                return _Receiver(name, name, True, False, False, None)
            if fact == 'import' and event is not None:
                if event.kind == 'import' and event.import_source == name and not event.conditional:
                    return _Receiver(name, name, True, False, False, None)
                if event.kind == 'import' and not event.conditional:
                    return _Receiver('module', name, True, False, False, None)
                return _Receiver(
                    'dynamic', name, False, True, False,
                    'conditional_binding_unresolved' if event.conditional else f'unproven_{name}_shadowed',
                    event.conditional,
                )
            return _Receiver(
                'dynamic', name, False, True, False, f'unproven_{name}_shadowed',
            )
        if name in ('globals', 'locals', 'vars'):
            fact, event = self._lookup_name(scope_id, name, before_order)
            if fact == 'unbound':
                return _Receiver(name, name, True, False, False, None)
            if (
                fact == 'import' and event is not None
                and not event.conditional
                and event.kind == 'import'
                and event.import_source == 'builtins'
            ):
                return _Receiver('module', name, True, False, False, None)
        fact, event = self._lookup_name(scope_id, name, before_order)
        if fact == 'delete':
            return _Receiver(
                'dynamic', name, False, True, False, 'unproven_deleted_name',
                False, 'unknown', None,
            )
        if fact == 'import' and event is not None:
            if event.conditional:
                return _Receiver(
                    'dynamic', name, False, True, False,
                    'conditional_binding_unresolved', True,
                )
            if event.kind == 'import_from':
                if event.import_source == 'sys' and event.imported_name == 'modules':
                    return _Receiver('sys.modules', name, True, False, False, None)
                if (
                    event.import_source == 'builtins'
                    and event.imported_name == 'builtins'
                ):
                    return _Receiver('builtins', name, True, False, False, None)
                return _Receiver(
                    'object', name, False, True, False, 'from_import_not_module',
                )
            if event.import_source == 'builtins':
                return _Receiver(
                    'builtins', name, True, False, False, None, False,
                    'builtins_module', 'builtins',
                )
            return _Receiver(
                'module', name, True, False, False, None, False,
                'import_module', event.import_source,
            )
        if fact in ('module', 'local') and event is not None:
            is_import = event.kind in ('import', 'import_from')
            value_node = event.value_node
            if event.conditional and not is_import:
                return _Receiver(
                    'dynamic', name, False, True, False,
                    'conditional_binding_unresolved', True, 'unknown', None,
                )
            if (
                not is_import
                and value_node is not None
                and not (isinstance(value_node, ast.Name) and value_node.id == name)
            ):
                # Conditional provenance is decided BEFORE value-node typing.
                if event.conditional:
                    return _Receiver(
                        'dynamic', name, False, True, False,
                        'conditional_binding_unresolved', True,
                    )
                if event.kind == 'walrus':
                    return _Receiver(
                        'dynamic', name, False, True, False,
                        'unproven_alias_expression', True,
                    )
                if _rhs_conditional(value_node):
                    return _Receiver(
                        'dynamic', name, False, True, False,
                        'unproven_alias_expression', True,
                    )
                if isinstance(value_node, ast.Subscript):
                    return _Receiver(
                        'dynamic', name, False, True, False,
                        'unproven_alias_expression',
                    )
                if isinstance(value_node, ast.Call):
                    alias = self._describe(
                        value_node, event.scope_id, depth + 1, event.order,
                    )
                    if alias.namespace in ('globals', 'locals', 'vars', 'sys.modules'):
                        return _Receiver(
                            alias.namespace, name, alias.native, alias.dynamic,
                            alias.via_getattr, alias.unproven,
                            alias.conditional, alias.kind, alias.source_kind,
                        )
                    return _Receiver(
                        'dynamic', name, False, True, False,
                        'unproven_alias_expression',
                    )
                if isinstance(value_node, (ast.Name, ast.Attribute)):
                    alias = self._describe(
                        value_node, event.scope_id, depth + 1, event.order,
                    )
                    strong = {
                        'globals', 'locals', 'vars', 'sys.modules', 'builtins',
                        'sys', 'module', 'module_dict', 'builtins_dict',
                    }
                    if isinstance(value_node, ast.Attribute):
                        allowed_attribute = {'sys.modules', 'module_dict', 'builtins_dict'}
                    else:
                        allowed_attribute = strong
                    if alias.namespace in allowed_attribute and alias.namespace in strong:
                        return _Receiver(
                            alias.namespace, name, alias.native, alias.dynamic,
                            alias.via_getattr, alias.unproven,
                            alias.conditional, alias.kind, alias.source_kind,
                        )
                    return _Receiver(
                        'dynamic', name, False, True, False, 'unproven_alias_object',
                    )
                if isinstance(value_node, ast.Constant):
                    return _Receiver(
                        'dynamic', name, False, True, False, 'unproven_alias_object',
                    )
                if not isinstance(value_node, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
                    return _Receiver(
                        'dynamic', name, False, True, False,
                        'unproven_alias_expression',
                    )
            owner_kind = self._scopes[event.scope_id].kind
            if is_import:
                namespace = 'module' if owner_kind == 'module' else 'local'
                return _Receiver(
                    namespace, name, namespace == 'module', False, False, None,
                    False, 'import_module' if namespace == 'module' else 'object',
                    event.import_source,
                )
            namespace = 'module_value' if owner_kind == 'module' else 'local'
            literal_container = isinstance(
                value_node, (ast.Dict, ast.List, ast.Tuple, ast.Set),
            )
            if literal_container and not event.simple_target:
                return _Receiver(
                    'dynamic', name, False, True, False,
                    'unproven_destructured_value', False, 'unknown', None,
                )
            return _Receiver(
                namespace, name, False, False, False, None, False,
                'literal_collection' if literal_container else 'object',
                'literal' if literal_container else None,
            )
        if fact == 'module':
            return _Receiver(
                'module_value', name, True, False, False, None,
                False, 'object', None,
            )
        if fact == 'local':
            return _Receiver('local', name, False, False, False, None)
        return _Receiver(
            'implicit_global', name, True, False, False, 'receiver_not_bound',
            False, 'unknown', None,
        )

    def _describe_call(
        self, expr: ast.Call, scope_id: str, depth: int,
        before_order: int | None = None,
    ) -> _Receiver:
        canonical = self._builtin_function_name(
            expr.func, scope_id, before_order=before_order,
        )
        if canonical in ('globals', 'locals', 'vars'):
            if canonical == 'vars' and expr.args:
                inner = self._describe(
                    expr.args[0], scope_id, depth + 1, before_order,
                )
                source = self._module_source(
                    expr.args[0], scope_id, before_order=before_order,
                )
                if source is not None and not inner.conditional:
                    return _Receiver(
                        self._dict_namespace(source), f'vars({inner.base})',
                        True, inner.dynamic, False, inner.unproven,
                        inner.conditional, 'native_namespace', f'{source}.__dict__',
                    )
                return _Receiver(
                    'object_dict', f'vars({inner.base})', False, True, False,
                    inner.unproven or 'unproven_object_namespace',
                    inner.conditional, inner.kind, inner.source_kind,
                )
            text = f'{_expr_text(expr.func)}()'
            return _Receiver(canonical, text, True, False, False, None)
        if canonical == 'getattr' and len(expr.args) >= 2:
            inner = self._describe(expr.args[0], scope_id, depth + 1, before_order)
            attribute = expr.args[1]
            if isinstance(attribute, ast.Constant) and isinstance(attribute.value, str):
                text = f'getattr({inner.base}, {attribute.value!r})'
                if attribute.value == '__dict__':
                    source = self._module_source(
                        expr.args[0], scope_id, before_order=before_order,
                    )
                    if source is not None and not inner.conditional:
                        return _Receiver(
                            self._dict_namespace(source), text, True,
                            inner.dynamic, True, inner.unproven,
                            inner.conditional, 'native_namespace',
                            f'{source}.__dict__',
                        )
                    return _Receiver(
                        'object_dict', text, False, True, True,
                        inner.unproven or 'unproven_object_namespace',
                        inner.conditional, inner.kind, inner.source_kind,
                    )
                if attribute.value == 'modules' and inner.namespace == 'sys':
                    return _Receiver(
                        'sys.modules', text, True, inner.dynamic, True,
                        inner.unproven, inner.conditional, 'native_namespace',
                        'sys.modules',
                    )
                if inner.namespace == 'builtins' and not inner.conditional:
                    return _Receiver(
                        'builtins', text, True, inner.dynamic, True,
                        inner.unproven, inner.conditional, 'builtins_module',
                        'builtins',
                    )
                return _Receiver(
                    'dynamic', text, False, True, True,
                    inner.unproven or 'unproven_attribute_identity',
                    inner.conditional, 'unknown', None,
                )
            return _Receiver(
                'dynamic', f'getattr({inner.base}, ...)', False, True, True,
                inner.unproven or 'dynamic_getattr_attribute',
                inner.conditional, 'unknown', None,
            )
        return _Receiver('dynamic', _expr_text(expr), False, True, False, 'dynamic_receiver')

    def _affected_scope(self, scope_id: str, namespace: str) -> str | None:
        if namespace == 'globals':
            return self.module_scope_id
        if namespace in ('locals', 'vars'):
            # Function fast-locals writes are not proven to rebind a named slot.
            return self.module_scope_id if self._scopes[scope_id].kind == 'module' else None
        return None

    def _namespace_unproven(
        self, raw: _RawMutation, namespace: str, unproven: str | None,
    ) -> str | None:
        if unproven is not None:
            return unproven
        scope_kind = self._scopes[raw.scope_id].kind
        if namespace in ('locals', 'vars'):
            if scope_kind in _FUNCTION_KINDS:
                return 'fast_locals_not_rebinding'
            if scope_kind == 'class':
                return 'class_locals_not_rebinding'
        return None

    def _attribute_namespace(self, namespace: str) -> str:
        if namespace in ('builtins', 'builtins_dict'):
            return 'builtins'
        if namespace == 'object':
            return 'dynamic'
        if namespace in ('module', 'module_value', 'module_dict'):
            return 'module_attribute'
        if namespace == 'implicit_global':
            return 'dynamic'
        if namespace in ('local', 'object_dict'):
            return 'local_attribute'
        if namespace == 'sys.modules':
            return 'sys.modules'
        if namespace == 'sys':
            return 'module_attribute'
        if namespace in ('globals', 'locals', 'vars'):
            return f'{namespace}_attribute'
        return namespace

    def _mapping_namespace(self, namespace: str) -> str:
        if namespace in ('globals', 'locals', 'vars', 'sys.modules'):
            return namespace
        if namespace in ('builtins', 'builtins_dict'):
            return 'builtins'
        if namespace in ('module', 'module_value', 'module_dict'):
            return 'module_mapping'
        if namespace == 'local':
            return 'local_mapping'
        if namespace in ('object_dict', 'implicit_global'):
            return 'dynamic'
        return 'dynamic' if namespace == 'dynamic' else namespace

    @staticmethod
    def _dynamic_state(
        receiver: _Receiver,
        namespace: str,
        dynamic: bool,
        native: bool,
        unproven: str | None,
    ) -> tuple[bool, bool, str | None]:
        if namespace == 'dynamic':
            reason = unproven or receiver.unproven or 'unknown_namespace'
            return True, False, reason
        return dynamic, native, unproven

    def _make_mutation(
        self,
        raw: _RawMutation,
        operation: str,
        namespace: str,
        target: str,
        base: str,
        name: str | None,
        dynamic: bool,
        native: bool,
        *,
        unproven: str | None = None,
        via_getattr: bool = False,
        conditional: bool = False,
        receiver_kind: str = 'unknown',
        source_kind: str | None = None,
    ) -> NamespaceMutation:
        return NamespaceMutation(
            operation, namespace, target, base, name, dynamic, native,
            raw.scope_id, self._affected_scope(raw.scope_id, namespace),
            raw.line, raw.column, raw.order, raw.target, via_getattr, unproven,
            raw.conditional or conditional, receiver_kind, source_kind,
        )

    def _resolve_mutations(
        self, raw_mutations: list[_RawMutation],
    ) -> tuple[NamespaceMutation, ...]:
        mutations: list[NamespaceMutation] = []
        for raw in raw_mutations:
            if raw.kind == 'attribute':
                mutations.append(self._mutate_attribute(raw))
            elif raw.kind == 'mapping':
                mutations.extend(self._mutate_mapping(raw))
            elif raw.kind == 'setattr':
                mutations.append(self._mutate_setattr(raw))
            elif raw.kind == 'mapping_call':
                mutations.extend(self._mutate_mapping_call(raw))
        mutations.sort(key=lambda mutation: mutation.order)
        return tuple(mutations)

    def _mutate_attribute(self, raw: _RawMutation) -> NamespaceMutation:
        target = raw.target
        receiver = self._describe(target.value, raw.scope_id, before_order=raw.order) if isinstance(target, ast.Attribute) else _Receiver(
            'dynamic', '<target>', False, True, False, 'dynamic_receiver',
        )
        namespace = self._attribute_namespace(receiver.namespace)
        name = target.attr if isinstance(target, ast.Attribute) else None
        dynamic, native, unproven = self._dynamic_state(
            receiver, namespace, receiver.dynamic, receiver.native,
            receiver.unproven,
        )
        return self._make_mutation(
            raw, raw.operation, namespace, f'{receiver.base}.{name}', receiver.base,
            name, dynamic, native,
            unproven=unproven,
            via_getattr=receiver.via_getattr,
            conditional=receiver.conditional,
            receiver_kind=receiver.kind,
            source_kind=receiver.source_kind,
        )

    def _mutate_mapping(self, raw: _RawMutation) -> list[NamespaceMutation]:
        target = raw.target
        if not isinstance(target, ast.Subscript):
            return []
        receiver = self._describe(target.value, raw.scope_id, before_order=raw.order)
        name = _literal_key(target.slice)
        literal = _is_literal(target.slice)
        dynamic = receiver.dynamic or not literal
        unproven = receiver.unproven
        if dynamic and unproven is None:
            unproven = 'dynamic_namespace_key'
        namespace = self._mapping_namespace(receiver.namespace)
        if receiver.namespace == 'object_dict':
            dynamic = True
            if unproven is None:
                unproven = 'unproven_object_namespace'
        unproven = self._namespace_unproven(raw, namespace, unproven)
        dynamic, native, unproven = self._dynamic_state(
            receiver, namespace, dynamic, receiver.native, unproven,
        )
        text = f'{receiver.base}[{_key_text(target.slice)}]'
        return [
            self._make_mutation(
                raw, raw.operation, namespace, text, receiver.base, name,
                dynamic, native, unproven=unproven,
                via_getattr=receiver.via_getattr,
                conditional=receiver.conditional,
            receiver_kind=receiver.kind,
            source_kind=receiver.source_kind,
            )
        ]

    def _mutate_setattr(self, raw: _RawMutation) -> NamespaceMutation:
        call = raw.target
        canonical = (
            self._builtin_function_name(
                call.func, raw.scope_id, before_order=raw.order,
            )
            if isinstance(call, ast.Call)
            else None
        )
        if not isinstance(call, ast.Call) or canonical != 'setattr':
            return self._make_mutation(
                raw, 'setattr', 'dynamic', _expr_text(raw.target), '<expr>',
                None, True, False, unproven='setattr_shadowed',
            )
        receiver = (
            self._describe(call.args[0], raw.scope_id, before_order=raw.order)
            if call.args
            else _Receiver('dynamic', '<expr>', False, True, False, 'dynamic_receiver')
        )
        name: str | None = None
        if len(call.args) >= 2:
            name = _literal_key(call.args[1])
        dynamic = receiver.dynamic or name is None
        unproven = receiver.unproven
        if name is None:
            unproven = 'dynamic_attribute_name'
        namespace = self._attribute_namespace(receiver.namespace)
        dynamic, native, unproven = self._dynamic_state(
            receiver, namespace, dynamic, receiver.native, unproven,
        )
        text = f'setattr({receiver.base}, {name!r})' if name is not None else f'setattr({receiver.base}, ...)'
        return self._make_mutation(
            raw, 'setattr', namespace, text, receiver.base, name, dynamic,
            native, unproven=unproven,
            conditional=receiver.conditional,
            receiver_kind=receiver.kind,
            source_kind=receiver.source_kind,
        )

    def _mutate_mapping_call(self, raw: _RawMutation) -> list[NamespaceMutation]:
        call = raw.target
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            return []
        method = call.func.attr
        receiver = self._describe(call.func.value, raw.scope_id, before_order=raw.order)
        namespace = self._mapping_namespace(receiver.namespace)
        base = receiver.base
        native = receiver.native
        base_unproven = self._namespace_unproven(
            raw, namespace, receiver.unproven,
        )
        if receiver.namespace == 'object_dict' and base_unproven is None:
            base_unproven = 'unproven_object_namespace'
        base_dynamic, base_native, base_unproven = self._dynamic_state(
            receiver, namespace, receiver.dynamic, native, base_unproven,
        )
        results: list[NamespaceMutation] = []
        if method == 'update':
            entries = _payload_entries(call)
            for name, tainted in entries:
                dynamic = tainted or base_dynamic
                unproven = base_unproven
                if tainted and unproven is None:
                    unproven = 'dynamic_namespace_payload'
                results.append(
                    self._make_mutation(
                        raw, 'update', namespace, f'{base}.update(...)', base,
                        name, dynamic, base_native, unproven=unproven,
                        conditional=receiver.conditional,
                        via_getattr=receiver.via_getattr,
                        receiver_kind=receiver.kind,
                        source_kind=receiver.source_kind,
                    )
                )
            return results
        if method in {'append', 'extend', 'insert', 'remove', 'reverse', 'sort'}:
            expected_args = 2 if method == 'insert' else (0 if method in {'reverse', 'sort'} else 1)
            signature_ok = (
                len(call.args) == expected_args
                and not call.keywords
                and not any(isinstance(argument, ast.Starred) for argument in call.args)
            )
            unproven = base_unproven
            if not signature_ok and unproven is None:
                unproven = 'unsupported_sequence_call_signature'
            return [
                self._make_mutation(
                    raw, method, namespace, f'{base}.{method}(...)', base,
                    None, base_dynamic, base_native, unproven=unproven,
                    conditional=receiver.conditional,
                    via_getattr=receiver.via_getattr,
                    receiver_kind=receiver.kind,
                    source_kind=receiver.source_kind,
                )
            ]
        if method in ('setdefault', 'pop', 'popitem', 'clear', '__setitem__', '__delitem__'):
            if method in ('popitem', 'clear'):
                return [
                    self._make_mutation(
                        raw, method, namespace, f'{base}.{method}()', base,
                        None, base_dynamic, base_native,
                        unproven=base_unproven,
                        conditional=receiver.conditional,
                        via_getattr=receiver.via_getattr,
                        receiver_kind=receiver.kind,
                        source_kind=receiver.source_kind,
                    )
                ]
            name: str | None = None
            tainted = True
            if call.args:
                name = _literal_key(call.args[0])
                tainted = name is None and not _is_literal(call.args[0])
            unproven = base_unproven
            if not call.args and unproven is None:
                unproven = 'missing_key_argument'
            elif tainted and unproven is None:
                unproven = 'dynamic_namespace_key'
            operation = {
                'setdefault': 'setdefault',
                'pop': 'pop',
                '__setitem__': 'store',
                '__delitem__': 'delete',
            }[method]
            text = f'{base}.{method}({name!r})' if name is not None else f'{base}.{method}(...)'
            return [
                self._make_mutation(
                    raw, operation, namespace, text, base, name,
                    tainted or base_dynamic, base_native, unproven=unproven,
                    conditional=receiver.conditional,
                    via_getattr=receiver.via_getattr,
                    receiver_kind=receiver.kind,
                    source_kind=receiver.source_kind,
                )
            ]
        return results

    def _collect_unproven(self) -> tuple[Unproven, ...]:
        items: list[Unproven] = list(self._dynamic_unproven)
        for event in self._events:
            if event.unproven is not None:
                items.append(
                    Unproven(
                        event.unproven, event.syntactic_scope_id, event.line,
                        event.column, event.order, event.node,
                    )
                )
        for mutation in self._mutations:
            if mutation.unproven is not None:
                items.append(
                    Unproven(
                        mutation.unproven, mutation.scope_id, mutation.line,
                        mutation.column, mutation.order, mutation.node,
                    )
                )
        items.sort(key=lambda item: item.order)
        return tuple(items)

    def _cutoff(
        self, before: ast.AST | tuple[int, int] | None,
    ) -> tuple[int | None, tuple[int, int] | None]:
        if before is None:
            return None, None
        if isinstance(before, ast.AST):
            order = self._node_orders.get(id(before))
            if order is None:
                raise BeforeUnsupported(
                    'before node was not visited by this inventory; pass a '
                    'node from the analysed tree (stored Name/Attribute/'
                    'Subscript targets are registered), not a foreign node',
                )
            return order, None
        if isinstance(before, tuple):
            raise BeforeUnsupported(
                'position tuple before is ambiguous; pass an AST node visited '
                'by this inventory',
            )
        raise TypeError('before must be an ast node visited by this inventory')

    @staticmethod
    def _before(
        order: int,
        line: int,
        column: int,
        cutoff_order: int | None,
        cutoff_position: tuple[int, int] | None,
    ) -> bool:
        if cutoff_order is not None:
            return order < cutoff_order
        if cutoff_position is not None:
            return (line, column) < cutoff_position
        return True

    def bindings(
        self,
        name: str,
        owner: str | ast.AST | None = None,
        *,
        before: ast.AST | tuple[int, int] | None = None,
        value_only: bool = False,
    ) -> tuple[BindingEvent, ...]:
        '''Effective-owner binding history for one name (evidence, not a bool).

        ``before`` is the stable AST traversal order of this inventory, never
        runtime order or branch dominance; combine with control-flow proof.
        It must be a node visited by this inventory; stored Name, Attribute
        and Subscript target nodes are registered, while foreign/unregistered
        nodes and position tuples raise ``BeforeUnsupported``.  A NamedExpr's
        own binding and a target's own binding are allocated after the node
        order, so ``before`` that node excludes its own binding.
        '''
        owner_id = self._owner_id(owner)
        cutoff_order, cutoff_position = self._cutoff(before)
        result: list[BindingEvent] = []
        for event in self._events:
            if event.name != name:
                continue
            if owner_id is not None and event.scope_id != owner_id:
                continue
            if value_only and not event.value_binding:
                continue
            if not self._before(
                event.order, event.line, event.column, cutoff_order, cutoff_position,
            ):
                continue
            result.append(event)
        return tuple(result)

    def syntactic_bindings(
        self,
        name: str,
        owner: str | ast.AST | None = None,
        *,
        before: ast.AST | tuple[int, int] | None = None,
        value_only: bool = False,
    ) -> tuple[BindingEvent, ...]:
        '''Bindings whose syntactic scope is owner, ignoring global redirects.

        ``before`` is stable AST traversal order, not runtime order or
        branch dominance.
        '''
        owner_id = self._owner_id(owner)
        cutoff_order, cutoff_position = self._cutoff(before)
        result: list[BindingEvent] = []
        for event in self._events:
            if event.name != name:
                continue
            if owner_id is not None and event.syntactic_scope_id != owner_id:
                continue
            if value_only and not event.value_binding:
                continue
            if not self._before(
                event.order, event.line, event.column, cutoff_order, cutoff_position,
            ):
                continue
            result.append(event)
        return tuple(result)

    def conditional_bindings(
        self,
        name: str,
        owner: str | ast.AST | None = None,
        *,
        before: ast.AST | None = None,
    ) -> tuple[BindingEvent, ...]:
        '''Bindings of name executed only on a conditional path (facts only).'''
        return tuple(
            event
            for event in self.bindings(name, owner, before=before)
            if event.conditional
        )

    def ambiguity(
        self,
        name: str,
        owner: str | ast.AST | None = None,
        *,
        before: ast.AST | tuple[int, int] | None = None,
    ) -> tuple[BindingEvent, ...]:
        '''Every state-changing binding (value bind or delete) when >1 exists.

        ``before`` is stable AST traversal order, never runtime order; callers
        must add their own reachability proof.
        '''
        history = tuple(
            event
            for event in self.bindings(name, owner, before=before)
            if event.value_binding or event.kind == 'delete'
        )
        return history if len(history) > 1 else ()

    def mutations(
        self,
        *,
        name: str | None = None,
        namespace: str | None = None,
        owner: str | ast.AST | None = None,
        before: ast.AST | tuple[int, int] | None = None,
        native_only: bool = False,
    ) -> tuple[NamespaceMutation, ...]:
        '''Namespace mutations; name=None mutations can hit every name.

        ``before`` is the stable AST traversal order, not runtime order,
        branch dominance or call count.
        '''
        owner_id = self._owner_id(owner)
        cutoff_order, cutoff_position = self._cutoff(before)
        result: list[NamespaceMutation] = []
        for mutation in self._mutations:
            if name is not None and mutation.name != name and mutation.name is not None:
                continue
            if namespace is not None and mutation.namespace != namespace:
                continue
            if native_only and not mutation.native:
                continue
            if owner_id is not None and owner_id not in (
                mutation.scope_id, mutation.affected_scope_id,
            ):
                continue
            if not self._before(
                mutation.order, mutation.line, mutation.column, cutoff_order,
                cutoff_position,
            ):
                continue
            result.append(mutation)
        return tuple(result)

    def unproven(
        self,
        owner: str | ast.AST | None = None,
        *,
        before: ast.AST | tuple[int, int] | None = None,
    ) -> tuple[Unproven, ...]:
        '''Unresolved escapes/taints in owner syntax; never silently dropped.

        Includes dynamic_execution/dynamic_import, fast_locals_not_rebinding,
        unproven_object_namespace and unresolved type parameters.  ``before``
        is traversal order, not runtime/dominance order.
        '''
        owner_id = self._owner_id(owner)
        cutoff_order, cutoff_position = self._cutoff(before)
        result: list[Unproven] = []
        for item in self._unproven:
            if owner_id is not None and item.scope_id != owner_id:
                continue
            if not self._before(
                item.order, item.line, item.column, cutoff_order, cutoff_position,
            ):
                continue
            result.append(item)
        return tuple(result)
