"""Bounded, file-local AST proof for the cold-archive physical-switch DDL.

Why this module exists (task-88, 2026-12-13)
-------------------------------------------
scripts/cold_archive_switch.py executes two batches of DDL that a plain
scanner only sees as connection.execute(statement):

* create_views() (line ~551) executes the statements returned by
  plan_create_views(): DROP INDEX IF EXISTS <idx>,
  ALTER TABLE <t> RENAME TO <t>__cold_parked and
  CREATE OR REPLACE VIEW <t> AS SELECT * FROM read_parquet(...).
  These are DDL with real effects (an index is dropped and a physical table is
  renamed); they are NOT harmless reads and they are NOT a DROP TABLE check.
* drop_tables() (line ~655) executes DROP TABLE <t>__cold_parked produced by
  plan_drop_tables().

Both batches are fed from "authorized", returned by
cold_archive_split.authorized_write_tables(config, package.manifest, ...).
That module is loaded from the literal file path SPLIT_SCRIPT, so a proof must
read the actual sibling source definitions (PARKED_SUFFIX, switched filter,
manifest present/required/allowed, None rejection) instead of trusting function
or attribute names.

Trust model / sidebar (this is intentionally NOT an arbitrary Python prover)
--------------------------------------------------------------------------
* File-local only. The analyzer parses two files with ast.parse: the switch
  script and the sibling module reachable through spec_from_file_location.
  It never imports, executes, or resolves values at runtime.
* The result is an explicit ColdDdlProof:
  - status == "proved" with four serializable descriptors
    (operation / target / authority / evidence / site), or
  - status == "unsupported" with the concrete unsupported reasons and an
    EMPTY descriptor list. There is no vague boolean and no partial proof.
* Supported shapes are bounded: literal path expressions
  (PROJECT_ROOT / "scripts" / ..., Path(__file__), .resolve(), .parents[n]),
  split = _load_split_module() where that function body loads exactly that
  literal path via spec_from_file_location, module literal constants, local
  list.append(<f-string>) accumulation, one tuple return, tuple unpacking into
  a "for ... in statements" loop whose body calls connection.execute(statement),
  and a verified quote-escaping helper.
* Unsupported / rejected: dynamic or aliased split paths, import-based
  namespaces, module-member assignments, rebinding of the statements list,
  appends of unknown expressions, unknown SQL templates, a raw-returning
  _ident, a non-dominating or dead None guard, present = set(allowed),
  authorized from config.tables instead of switched_tables(), a DROP TABLE
  without the parked suffix, a DELETE posing as the drop, and a weakened
  identifier regex. Any of those returns unsupported, never a guessed
  descriptor.
* The proof never changes production semantics and never executes DDL.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scripts._sql_ast_bindings import BindingInventory
from scripts._sql_readonly_ast import SqlFact, readonly_sql_fact

__all__ = ["ColdDdlProof", "EXPECTED_OPERATIONS", "prove_cold_archive_ddl"]

EXPECTED_OPERATIONS: tuple[str, ...] = (
    "drop_index",
    "alter_table_rename",
    "create_view",
    "drop_table",
)

_TOKEN_TABLE = "<IDENT:table>"
_TOKEN_PARKED = "<IDENT:parked>"
_TOKEN_INDEX = "<IDENT:index>"
_TOKEN_SQL_LITERAL = "<SQLLIT:parquet>"

_SQL_TEMPLATES: dict[str, str] = {
    "DROP INDEX IF EXISTS " + _TOKEN_INDEX: "drop_index",
    "ALTER TABLE " + _TOKEN_TABLE + " RENAME TO " + _TOKEN_PARKED: "alter_table_rename",
    "CREATE OR REPLACE VIEW " + _TOKEN_TABLE
    + " AS SELECT * FROM read_parquet(" + _TOKEN_SQL_LITERAL + ")": "create_view",
    "DROP TABLE " + _TOKEN_PARKED: "drop_table",
}

_EXPECTED_BY_ENTRY: dict[str, tuple[str, ...]] = {
    "create": ("drop_index", "alter_table_rename", "create_view"),
    "drop": ("drop_table",),
}

_STATES = {"switched", "pending"}
_NAMESPACE_ATTRS = frozenset(
    {"PARKED_SUFFIX", "authorized_write_tables", "manifest_scope_violations"}
)
_SUFFIX_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


class _Unsupported(Exception):
    """Raised when the bounded proof cannot be completed; never a silent skip."""


@dataclass(frozen=True)
class ColdDdlProof:
    """Explicit proof result: all descriptors, or none plus concrete reasons."""

    status: str
    switch_path: str
    split_path: str
    descriptors: tuple[dict[str, Any], ...] = ()
    unsupported: tuple[str, ...] = ()

    @property
    def proved(self) -> bool:
        return self.status == "proved"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "switch_path": self.switch_path,
            "split_path": self.split_path,
            "descriptors": [dict(item) for item in self.descriptors],
            "unsupported": list(self.unsupported),
        }


def prove_cold_archive_ddl(switch_path: str | Path) -> ColdDdlProof:
    """Prove the four cold-switch DDL call sites from the real source definitions.

    Returns an explicit unsupported result (empty descriptors) whenever a
    bounded shape cannot be proven. The caller must treat an unsupported result
    as fail-closed; it is not a warning.
    """
    path = Path(switch_path).expanduser().resolve()
    try:
        descriptors, split_path = _prove(path)
    except _Unsupported as error:
        return ColdDdlProof("unsupported", str(path), "", (), (str(error),))
    except OSError as error:
        return ColdDdlProof("unsupported", str(path), "", (), (f"os_error:{error}",))
    return ColdDdlProof("proved", str(path), str(split_path), tuple(descriptors), ())


# --------------------------------------------------------------------------- #
# AST primitives
# --------------------------------------------------------------------------- #
def _parse(path: Path) -> ast.Module:
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as error:
        raise _Unsupported(f"unreadable_source:{path.name}") from error
    try:
        return ast.parse(source, filename=str(path))
    except SyntaxError as error:
        raise _Unsupported(f"source_not_python:{path.name}:{error.lineno}") from error


def _top_assignments(tree: ast.Module) -> dict[str, list[ast.expr]]:
    values: dict[str, list[ast.expr]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        else:
            continue
        if value is None or len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        values.setdefault(targets[0].id, []).append(value)
    return values


def _top_functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    functions: dict[str, ast.FunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            if node.name in functions:
                raise _Unsupported(f"duplicate_function:{node.name}")
            functions[node.name] = node
    return functions


def _top_classes(tree: ast.Module) -> list[ast.ClassDef]:
    return [node for node in tree.body if isinstance(node, ast.ClassDef)]


def _single(exprs: list[ast.expr] | None, name: str) -> ast.expr:
    if not exprs:
        raise _Unsupported(f"missing_name:{name}")
    if len(exprs) != 1:
        raise _Unsupported(f"ambiguous_name:{name}")
    return exprs[0]


def _module_constant(assignments: dict[str, list[ast.expr]], name: str) -> str:
    expr = _single(assignments.get(name), name)
    if not isinstance(expr, ast.Constant) or not isinstance(expr.value, str):
        raise _Unsupported(f"not_a_literal_constant:{name}")
    return expr.value


def _local_values(function: ast.FunctionDef) -> dict[str, list[ast.expr]]:
    values: dict[str, list[ast.expr]] = {}
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            values.setdefault(node.targets[0].id, []).append(node.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            values.setdefault(node.target.id, []).append(node.value)
    return values


def _target_contains(target: ast.expr, name: str) -> bool:
    if isinstance(target, ast.Name):
        return target.id == name
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_target_contains(item, name) for item in target.elts)
    if isinstance(target, ast.Starred):
        return _target_contains(target.value, name)
    return False


def _binding_nodes(scope: ast.AST, name: str) -> list[ast.AST]:
    """Every binding form for a simple local name, including indirect ones.

    A proof that only looks at ast.Assign would miss AugAssign, loop targets,
    with-as targets, walrus assignments and delete statements. Rebinding any of
    the values the proof depends on must fail closed.
    """
    found: list[ast.AST] = []
    for node in ast.walk(scope):
        targets: list[ast.expr | None] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [item.optional_vars for item in node.items if item.optional_vars]
        elif isinstance(node, ast.NamedExpr):
            targets = [node.target]
        elif isinstance(node, ast.Delete):
            targets = list(node.targets)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            bound = node.rest if isinstance(node, ast.MatchMapping) else node.name
            if bound == name:
                found.append(node)
        else:
            continue
        if any(
            target is not None and _target_contains(target, name) for target in targets
        ) and not any(item is node for item in found):
            found.append(node)
    return found


def _parents(root: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(root):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _ancestors(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> list[ast.AST]:
    chain: list[ast.AST] = []
    current = parents.get(node)
    while current is not None:
        chain.append(current)
        current = parents.get(current)
    return chain


def _is_ancestor(ancestor: ast.AST, node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    return any(item is ancestor for item in _ancestors(node, parents))


def _positional_params(function: ast.FunctionDef) -> list[str]:
    return [argument.arg for argument in function.args.posonlyargs + function.args.args]


def _argument_names(function: ast.FunctionDef) -> list[str]:
    """Positional then keyword-only parameter names, in declaration order."""
    return _positional_params(function) + [argument.arg for argument in function.args.kwonlyargs]


def _returns(function: ast.FunctionDef) -> list[ast.Return]:
    return sorted(
        (node for node in ast.walk(function) if isinstance(node, ast.Return)),
        key=lambda node: (node.lineno, node.col_offset),
    )


# --------------------------------------------------------------------------- #
# Literal sibling path / namespace resolution
# --------------------------------------------------------------------------- #
def _resolve_path(expr: ast.expr, base_file: Path, lookup: Any, depth: int = 0) -> Path:
    if depth > 24:
        raise _Unsupported("path_expression_too_deep")
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return Path(expr.value)
    if isinstance(expr, ast.Name):
        if expr.id == "__file__":
            return base_file
        return _resolve_path(lookup(expr.id), base_file, lookup, depth + 1)
    if isinstance(expr, ast.Call):
        func = expr.func
        if (
            isinstance(func, ast.Name)
            and func.id == "Path"
            and len(expr.args) == 1
            and not expr.keywords
        ):
            return _resolve_path(expr.args[0], base_file, lookup, depth + 1)
        if (
            isinstance(func, ast.Attribute)
            and func.attr in {"resolve", "expanduser"}
            and not expr.args
            and not expr.keywords
        ):
            return _resolve_path(func.value, base_file, lookup, depth + 1)
        raise _Unsupported(f"unsupported_path_call:{ast.unparse(func)}")
    if isinstance(expr, ast.Subscript):
        base = expr.value
        if (
            isinstance(base, ast.Attribute)
            and base.attr == "parents"
            and isinstance(expr.slice, ast.Constant)
            and isinstance(expr.slice.value, int)
        ):
            path = _resolve_path(base.value, base_file, lookup, depth + 1)
            if expr.slice.value < 0 or expr.slice.value > 8:
                raise _Unsupported("unsupported_parents_index")
            for _ in range(expr.slice.value + 1):
                path = path.parent
            return path
        raise _Unsupported("unsupported_path_subscript")
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        left = _resolve_path(expr.left, base_file, lookup, depth + 1)
        if isinstance(expr.right, ast.Constant) and isinstance(expr.right.value, str):
            right = Path(expr.right.value)
        else:
            right = _resolve_path(expr.right, base_file, lookup, depth + 1)
        if right.is_absolute():
            raise _Unsupported("absolute_path_join")
        return left / right
    raise _Unsupported(f"unsupported_path_expression:{type(expr).__name__}")


def _lookup_factory(
    module: dict[str, list[ast.expr]], local: dict[str, list[ast.expr]]
) -> Any:
    def lookup(name: str) -> ast.expr:
        if name in local:
            return _single(local[name], name)
        return _single(module.get(name), name)

    return lookup


def _is_sys_modules_cache(value: ast.expr | None) -> bool:
    return (
        isinstance(value, ast.Subscript)
        and isinstance(value.value, ast.Attribute)
        and value.value.attr == "modules"
        and isinstance(value.value.value, ast.Name)
        and value.value.value.id == "sys"
    )


def _assigned_name(scope: ast.AST, value: ast.expr) -> str:
    for node in ast.walk(scope):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        if not isinstance(node.targets[0], ast.Name):
            continue
        if node.value is value:
            return node.targets[0].id
    raise _Unsupported("assignment_target_missing")


def _module_single_assign(tree: ast.Module, name: str) -> ast.Assign:
    assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == name
    ]
    if len(assignments) != 1:
        raise _Unsupported(f"module_literal_binding_not_unique:{name}")
    if _binding_nodes(tree, name) != assignments:
        raise _Unsupported(f"module_literal_binding_rebound:{name}")
    return assignments[0]


def _verify_standard_path_names(tree: ast.Module, expr: ast.expr) -> None:
    """Every free name of the literal SPLIT_SCRIPT path must be a standard binding."""
    free_names = {node.id for node in ast.walk(expr) if isinstance(node, ast.Name)}
    if not free_names <= {"SPLIT_SCRIPT", "PROJECT_ROOT", "Path", "__file__"}:
        raise _Unsupported(f"path_free_names:{sorted(free_names)}")
    split_assign = _module_single_assign(tree, "SPLIT_SCRIPT")
    value = split_assign.value
    if not (
        isinstance(value, ast.BinOp)
        and isinstance(value.op, ast.Div)
        and isinstance(value.right, ast.Constant)
        and value.right.value == "cold_archive_split.py"
        and isinstance(value.left, ast.BinOp)
        and isinstance(value.left.op, ast.Div)
        and isinstance(value.left.right, ast.Constant)
        and value.left.right.value == "scripts"
        and isinstance(value.left.left, ast.Name)
        and value.left.left.id == "PROJECT_ROOT"
    ):
        raise _Unsupported("split_script_not_standard_literal")
    project_assign = _module_single_assign(tree, "PROJECT_ROOT")
    project_value = project_assign.value
    if not (
        isinstance(project_value, ast.Subscript)
        and isinstance(project_value.value, ast.Attribute)
        and project_value.value.attr == "parents"
        and isinstance(project_value.slice, ast.Constant)
        and isinstance(project_value.slice.value, int)
        and isinstance(project_value.value.value, ast.Call)
        and isinstance(project_value.value.value.func, ast.Attribute)
        and project_value.value.value.func.attr == "resolve"
        and not project_value.value.value.args
        and not project_value.value.value.keywords
        and isinstance(project_value.value.value.func.value, ast.Call)
        and isinstance(project_value.value.value.func.value.func, ast.Name)
        and project_value.value.value.func.value.func.id == "Path"
        and len(project_value.value.value.func.value.args) == 1
        and isinstance(project_value.value.value.func.value.args[0], ast.Name)
        and project_value.value.value.func.value.args[0].id == "__file__"
    ):
        raise _Unsupported("project_root_not_standard_path")
    path_imports = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module == "pathlib"
        and any(alias.name == "Path" for alias in node.names)
    ]
    if len(path_imports) != 1:
        raise _Unsupported("path_import_not_unique")
    path_local = [
        alias.asname or alias.name
        for alias in path_imports[0].names
        if alias.name == "Path"
    ]
    if path_local != ["Path"]:
        raise _Unsupported("path_import_alias")
    _verify_path_binding_origins(tree)
    for guarded in ("SPLIT_SCRIPT", "PROJECT_ROOT"):
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if (alias.asname or alias.name.split(".")[0]) == guarded:
                        raise _Unsupported(f"path_free_name_imported:{guarded}")
    alias_map: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Name)
        ):
            alias_map[node.targets[0].id] = node.value.id

    def resolves_to_namespace(expr: ast.expr) -> bool:
        if not (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)):
            return False
        name = expr.func.id
        seen: set[str] = set()
        while name in alias_map and name not in seen:
            seen.add(name)
            name = alias_map[name]
        return name in {"globals", "locals", "vars"}

    for name in ("Path", "__file__"):
        if _binding_nodes(tree, name):
            raise _Unsupported(f"path_free_name_rebound:{name}")
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == name
            for node in ast.walk(tree)
        ):
            raise _Unsupported(f"path_free_name_defined:{name}")
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if (alias.asname or alias.name.split(".")[0]) == name and node is not path_imports[0]:
                        raise _Unsupported(f"path_free_name_imported:{name}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval", "compile", "__import__"}:
            raise _Unsupported(f"dynamic_execution:{node.func.id}")
        if isinstance(node, ast.Attribute) and node.attr in {"__dict__", "__setattr__", "__setitem__", "__delitem__"}:
            raise _Unsupported(f"namespace_reflection:{node.attr}")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"update", "setdefault", "clear", "pop"}
            and resolves_to_namespace(node.func.value)
        ):
            raise _Unsupported("namespace_reflection_update")
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
            assigned = (
                list(node.targets)
                if isinstance(node, (ast.Assign, ast.Delete))
                else [node.target]
            )
            for target in assigned:
                if isinstance(target, ast.Subscript) and resolves_to_namespace(target.value):
                    raise _Unsupported("namespace_reflection_store")
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Attribute)
                    and target.value.attr == "modules"
                    and isinstance(target.value.value, ast.Name)
                    and target.value.value.id == "sys"
                ):
                    if isinstance(node, (ast.AugAssign, ast.Delete)):
                        raise _Unsupported("sys_modules_write")
                    if not (
                        isinstance(target.slice, ast.Name)
                        and isinstance(node.value, ast.Name)
                    ):
                        raise _Unsupported("sys_modules_write")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"update", "setdefault", "clear", "pop"}
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "modules"
            and isinstance(node.func.value.value, ast.Name)
            and node.func.value.value.id == "sys"
        ):
            raise _Unsupported("sys_modules_method_mutation")


# --------------------------------------------------------------------------- #
# Privileged resource ownership: BindingInventory-backed bounded value origins
# --------------------------------------------------------------------------- #
# The loader proof must know which expressions can reach the module namespace,
# the sys.modules registry or the importlib primitives.  A name is not an
# identity: class fields, container elements, loop targets, annotated fields,
# parameters and function returns can all carry the same object.  The bounded
# lattice below only grants "plain data" to positively-proven fresh literals and
# local data objects; every unresolved call/field/subscript/return stays
# "unknown" and is never treated as plain data for a privileged write.
_PRIVILEGED_KINDS = frozenset(
    {
        "privileged",
        "sys_module",
        "importlib_module",
        "importlib_util",
        "registry",
        "namespace",
        "self_module",
    }
)
_RESOURCE_MUTATING_METHODS = frozenset(
    {
        "__delitem__",
        "__setattr__",
        "__setitem__",
        "add",
        "append",
        "clear",
        "discard",
        "extend",
        "insert",
        "pop",
        "popitem",
        "remove",
        "reverse",
        "setdefault",
        "sort",
        "update",
    }
)
_RESOURCE_REFLECTION_BUILTINS = frozenset({"getattr", "globals", "locals", "vars"})
_RESOURCE_DYNAMIC_BUILTINS = frozenset({"__import__", "compile", "eval", "exec"})
_RESOURCE_BUILTIN_NAMES = frozenset(
    {
        "__import__",
        "bool",
        "compile",
        "delattr",
        "dict",
        "eval",
        "exec",
        "frozenset",
        "getattr",
        "globals",
        "hasattr",
        "int",
        "isinstance",
        "iter",
        "len",
        "list",
        "locals",
        "repr",
        "reversed",
        "set",
        "setattr",
        "sorted",
        "str",
        "tuple",
        "vars",
        "zip",
        "enumerate",
    }
)
_UNPROVEN_RESOURCE_REASONS = frozenset(
    {
        "dynamic_execution",
        "dynamic_import",
        "fast_locals_not_rebinding",
        "import_star",
        "nonlocal_unresolved",
        "type_parameter_unresolved",
        "unproven_object_namespace",
    }
)
_ORIGIN_CONTAINER_BUILTINS = frozenset(
    {"dict", "frozenset", "list", "reversed", "set", "sorted", "tuple"}
)


@dataclass(frozen=True)
class _Origin:
    """Bounded value origin; unknown is never a plain-data default."""

    kind: str = "unknown"
    text: str | None = None
    fields: tuple[tuple[str, _Origin], ...] = ()
    elems: tuple[_Origin, ...] = ()
    items: tuple[tuple[str, _Origin], ...] = ()
    index: int = -1


_ORIGIN_UNKNOWN = _Origin()
_ORIGIN_PLAIN = _Origin("plain")
_ORIGIN_PRIVILEGED = _Origin("privileged")
_ORIGIN_ENTRY = _Origin("entry")
_ORIGIN_REGISTRY = _Origin("registry")
_ORIGIN_SELF_MODULE = _Origin("self_module")
_ORIGIN_NAMESPACE = _Origin("namespace")
_ORIGIN_SYS_MODULE = _Origin("sys_module")
_ORIGIN_IMPORTLIB_MODULE = _Origin("importlib_module")
_ORIGIN_IMPORTLIB_UTIL = _Origin("importlib_util")
_ORIGIN_FRESH_OBJECT = _Origin("fresh_object")
_ORIGIN_MODULE_OBJECT = _Origin("module_object")
_POSITIVE_WRITE_KINDS = frozenset({"plain", "container", "mapping", "fresh_object"})


def _origin_plain(text: str | None = None) -> _Origin:
    return _Origin("plain", text=text) if text is not None else _ORIGIN_PLAIN


def _origin_object(fields: tuple[tuple[str, _Origin], ...] = ()) -> _Origin:
    merged: dict[str, _Origin] = {}
    for key, value in fields:
        merged[key] = _origin_join(merged[key], value) if key in merged else value
    return _Origin("fresh_object", fields=tuple(sorted(merged.items())))


def _origin_container(elems: tuple[_Origin, ...] | list[_Origin]) -> _Origin:
    return _Origin("container", elems=tuple(elems))


def _origin_mapping(
    items: dict[str, _Origin] | tuple[tuple[str, _Origin], ...],
) -> _Origin:
    return _Origin("mapping", items=tuple(sorted(dict(items).items())))


def _origin_module_object() -> _Origin:
    return _ORIGIN_MODULE_OBJECT


def _origin_builtin(name: str) -> _Origin:
    return _Origin("builtin", text=name)


def _origin_param(index: int) -> _Origin:
    return _Origin("param", index=index)


def _origin_is_privileged(origin: _Origin) -> bool:
    return origin.kind in _PRIVILEGED_KINDS


def _origin_has_privilege(origin: _Origin) -> bool:
    if _origin_is_privileged(origin):
        return True
    if origin.kind == "fresh_object":
        return any(_origin_has_privilege(value) for _, value in origin.fields)
    if origin.kind == "container":
        return any(_origin_has_privilege(item) for item in origin.elems)
    if origin.kind == "mapping":
        return any(_origin_has_privilege(value) for _, value in origin.items)
    return False


def _origin_join_all(origins: list[_Origin]) -> _Origin:
    if not origins:
        return _ORIGIN_UNKNOWN
    result = origins[0]
    for origin in origins[1:]:
        result = _origin_join(result, origin)
    return result


def _origin_join(left: _Origin, right: _Origin) -> _Origin:
    """Conservative join: privilege never decays into plain data."""
    if left == right:
        return left
    if left.kind == "unknown":
        if _origin_is_privileged(right) or right.kind == "entry":
            return right
        return _ORIGIN_UNKNOWN
    if right.kind == "unknown":
        if _origin_is_privileged(left) or left.kind == "entry":
            return left
        return _ORIGIN_UNKNOWN
    if _origin_is_privileged(left) or _origin_is_privileged(right):
        return _ORIGIN_PRIVILEGED
    if left.kind == "fresh_object" and right.kind == "fresh_object":
        return _origin_object(left.fields + right.fields)
    if left.kind == "container" and right.kind == "container":
        if len(left.elems) == len(right.elems):
            return _origin_container(
                [
                    _origin_join(a, b)
                    for a, b in zip(left.elems, right.elems, strict=True)
                ]
            )
        uniform = _origin_join_all(list(left.elems) + list(right.elems))
        size = max(len(left.elems), len(right.elems))
        return _origin_container([uniform] * size)
    if left.kind == "mapping" and right.kind == "mapping":
        items = dict(left.items)
        for key, value in right.items:
            items[key] = _origin_join(items[key], value) if key in items else value
        return _origin_mapping(items)
    if "entry" in (left.kind, right.kind):
        return _ORIGIN_ENTRY
    return _ORIGIN_UNKNOWN


def _origin_field(origin: _Origin, name: str) -> _Origin:
    if origin.kind == "fresh_object":
        for key, value in origin.fields:
            if key == name:
                return value
        return _ORIGIN_UNKNOWN
    if origin.kind in {"entry", "self_module"} and name == "__dict__":
        return _ORIGIN_PRIVILEGED
    return _ORIGIN_UNKNOWN


def _origin_element(origin: _Origin, index: int) -> _Origin:
    if origin.kind == "container" and -len(origin.elems) <= index < len(origin.elems):
        return origin.elems[index]
    if origin.kind == "container":
        return _origin_join_all(list(origin.elems))
    return _ORIGIN_UNKNOWN


def _origin_iteration(origin: _Origin) -> _Origin:
    if origin.kind == "container":
        return _origin_join_all(list(origin.elems))
    if origin.kind == "mapping":
        return _origin_join_all([value for _, value in origin.items])
    return _ORIGIN_UNKNOWN


def _origin_mapping_get(origin: _Origin, key: _Origin) -> _Origin:
    if origin.kind != "mapping":
        return _ORIGIN_UNKNOWN
    if key.kind == "plain" and key.text is not None:
        for name, value in origin.items:
            if name == key.text:
                return value
        return _ORIGIN_UNKNOWN
    return _origin_join_all([value for _, value in origin.items])


def _origin_substitute(origin: _Origin, roles: dict[int, _Origin]) -> _Origin:
    if origin.kind == "param":
        return roles.get(origin.index, _ORIGIN_UNKNOWN)
    if origin.kind == "fresh_object":
        return _origin_object(
            tuple((key, _origin_substitute(value, roles)) for key, value in origin.fields)
        )
    if origin.kind == "container":
        return _origin_container(
            [_origin_substitute(item, roles) for item in origin.elems]
        )
    if origin.kind == "mapping":
        return _origin_mapping(
            tuple((key, _origin_substitute(value, roles)) for key, value in origin.items)
        )
    return origin


@dataclass
class _OriginContext:
    env: dict[str, _Origin] = field(default_factory=dict)
    owner: str | None = None
    audit: bool = False
    returns: list[_Origin] = field(default_factory=list)
    calls: list[tuple[str, tuple[_Origin, ...], dict[str, _Origin]]] = field(
        default_factory=list
    )


def _resource_merge_env(
    base: dict[str, _Origin], other: dict[str, _Origin]
) -> dict[str, _Origin]:
    merged: dict[str, _Origin] = {}
    for name in set(base) | set(other):
        left = base.get(name, _ORIGIN_UNKNOWN)
        right = other.get(name, _ORIGIN_UNKNOWN)
        merged[name] = _origin_join(left, right)
    return merged


class _ResourceOrigins:
    """Positive ownership of module/registry resources inside one script tree."""

    def __init__(
        self,
        tree: ast.Module,
        inventory: BindingInventory,
        sys_name: str,
        importlib_name: str,
    ) -> None:
        self.tree = tree
        self.inventory = inventory
        self.module_scope = inventory.module_scope_id
        self.sys_name = sys_name
        self.importlib_name = importlib_name
        self.functions: dict[str, ast.FunctionDef] = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
        }
        self.function_ids = {id(node) for node in self.functions.values()}
        self.class_names: set[str] = {
            node.name for node in tree.body if isinstance(node, ast.ClassDef)
        }
        self.class_fields: dict[str, tuple[tuple[str, _Origin], ...]] = {}
        self.module_env: dict[str, _Origin] = {}
        self.module_calls: list[tuple[str, tuple[_Origin, ...], dict[str, _Origin]]] = []
        self.param_roles: dict[tuple[str, str], _Origin] = {}
        self.summaries: dict[str, _Origin] = {
            name: _ORIGIN_UNKNOWN for name in self.functions
        }
        self.allowed_sys_write: tuple[int, int] = (0, 0)

    # -- shared inventory facts --------------------------------------------
    def _audit_inventory_facts(self) -> None:
        for fact in self.inventory.unproven():
            if fact.reason in _UNPROVEN_RESOURCE_REASONS:
                raise _Unsupported(f"loader_unproven_binding:{fact.reason}")
        canonical_line = self.allowed_sys_write[0]
        for mutation in self.inventory.mutations(native_only=True):
            if mutation.kind in {"store", "delete"} and mutation.line != canonical_line:
                raise _Unsupported(
                    f"loader_privileged_native_mutation:line:{mutation.line}"
                )

    # -- expression evaluation ---------------------------------------------
    def _resolve_name(self, name: str, ctx: _OriginContext) -> _Origin:
        if name in ctx.env:
            return ctx.env[name]
        if name in self.module_env:
            return self.module_env[name]
        if name == self.sys_name:
            return _ORIGIN_SYS_MODULE
        if name == self.importlib_name:
            return _ORIGIN_IMPORTLIB_MODULE
        if name in _RESOURCE_BUILTIN_NAMES:
            return _origin_builtin(name)
        return _ORIGIN_UNKNOWN

    def _eval(self, node: ast.expr | None, ctx: _OriginContext) -> _Origin:
        if node is None:
            return _ORIGIN_PLAIN
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                return _origin_plain(node.value)
            return _ORIGIN_PLAIN
        if isinstance(node, ast.Name):
            return self._resolve_name(node.id, ctx)
        if isinstance(node, ast.Attribute):
            return self._eval_attribute(node, ctx)
        if isinstance(node, ast.Subscript):
            return self._eval_subscript(node, ctx)
        if isinstance(node, ast.Call):
            return self._eval_call(node, ctx)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return _origin_container([self._eval(item, ctx) for item in node.elts])
        if isinstance(node, ast.Dict):
            items: dict[str, _Origin] = {}
            for key, value in zip(node.keys, node.values, strict=True):
                value_role = self._eval(value, ctx)
                key_role = self._eval(key, ctx) if key is not None else None
                if (
                    key_role is not None
                    and key_role.kind == "plain"
                    and key_role.text is not None
                ):
                    items[key_role.text] = value_role
            return _origin_mapping(items)
        if isinstance(node, ast.NamedExpr):
            value_role = self._eval(node.value, ctx)
            self._bind_target(node.target, value_role, ctx)
            return value_role
        if isinstance(node, ast.BoolOp):
            return _origin_join_all([self._eval(value, ctx) for value in node.values])
        if isinstance(node, ast.IfExp):
            self._eval(node.test, ctx)
            return _origin_join(
                self._eval(node.body, ctx), self._eval(node.orelse, ctx)
            )
        if isinstance(node, ast.Starred):
            return self._eval(node.value, ctx)
        if isinstance(node, (ast.Await, ast.Yield, ast.YieldFrom)):
            return self._eval(node.value, ctx)
        if isinstance(node, ast.Lambda):
            return _ORIGIN_FRESH_OBJECT
        if isinstance(node, ast.ListComp):
            return self._eval_comprehension(node, ctx)
        if isinstance(node, (ast.SetComp, ast.GeneratorExp)):
            return self._eval_comprehension(node, ctx)
        if isinstance(node, ast.DictComp):
            return self._eval_comprehension(node, ctx)
        if isinstance(node, (ast.JoinedStr, ast.Compare, ast.UnaryOp, ast.BinOp)):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    self._eval(child, ctx)
            return _ORIGIN_PLAIN
        return _ORIGIN_UNKNOWN

    def _eval_attribute(self, node: ast.Attribute, ctx: _OriginContext) -> _Origin:
        base = self._eval(node.value, ctx)
        if base.kind == "sys_module":
            if node.attr == "modules":
                return _ORIGIN_REGISTRY
            return _ORIGIN_PLAIN if node.attr == "path" else _ORIGIN_UNKNOWN
        if base.kind == "importlib_module":
            if node.attr == "util":
                return _ORIGIN_IMPORTLIB_UTIL
            return _ORIGIN_UNKNOWN
        if base.kind in {"self_module", "namespace"}:
            if node.attr == "__dict__":
                return _ORIGIN_PRIVILEGED
            return self.module_env.get(node.attr, _ORIGIN_UNKNOWN)
        return _origin_field(base, node.attr)

    def _registry_key(self, key: _Origin) -> _Origin:
        if key.kind == "plain" and key.text is not None:
            return _ORIGIN_SELF_MODULE if key.text == "__name__" else _ORIGIN_ENTRY
        return _ORIGIN_PRIVILEGED

    def _eval_subscript(self, node: ast.Subscript, ctx: _OriginContext) -> _Origin:
        base = self._eval(node.value, ctx)
        key = self._eval(node.slice, ctx)
        if base.kind == "registry":
            return self._registry_key(key)
        if base.kind in {"self_module", "namespace"}:
            if key.kind == "plain" and key.text is not None:
                return self.module_env.get(key.text, _ORIGIN_UNKNOWN)
            return _ORIGIN_UNKNOWN
        if base.kind == "mapping":
            return _origin_mapping_get(base, key)
        if base.kind == "container":
            literal = self._literal_value(node.slice)
            if isinstance(literal, int):
                return _origin_element(base, literal)
            return _origin_iteration(base)
        return _ORIGIN_UNKNOWN

    @staticmethod
    def _literal_value(node: ast.expr) -> str | int | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, int)):
            return node.value
        return None

    def _builtin_result(self, name: str, args: list[_Origin]) -> _Origin:
        if name in {"globals", "locals", "vars"}:
            return _ORIGIN_UNKNOWN
        if name in {"getattr", "hasattr", "repr", "len", "int", "bool", "str", "iter"}:
            return _ORIGIN_PLAIN
        if name == "dict":
            items: dict[str, _Origin] = {}
            for arg in args:
                if arg.kind == "mapping":
                    for key, value in arg.items:
                        items[key] = value
            return _origin_mapping(items)
        if name in _ORIGIN_CONTAINER_BUILTINS:
            elems: list[_Origin] = []
            for arg in args:
                if arg.kind == "container":
                    elems.extend(arg.elems)
                else:
                    elems.append(arg)
            return _origin_container(elems)
        return _ORIGIN_UNKNOWN

    def _call_bindings(
        self,
        callee: str,
        positional: list[_Origin],
        keywords: dict[str, _Origin],
    ) -> dict[int, _Origin]:
        params = _argument_names(self.functions[callee])
        roles: dict[int, _Origin] = {}
        for index, role in enumerate(positional):
            if index < len(params):
                roles[index] = role
        for name, role in keywords.items():
            if name in params:
                roles[params.index(name)] = role
        return roles

    def _eval_call(self, node: ast.Call, ctx: _OriginContext) -> _Origin:
        func = node.func
        positional = [self._eval(arg, ctx) for arg in node.args]
        keywords = {
            keyword.arg: self._eval(keyword.value, ctx)
            for keyword in node.keywords
            if keyword.arg is not None
        }
        starred = any(isinstance(arg, ast.Starred) for arg in node.args) or any(
            keyword.arg is None for keyword in node.keywords
        )
        escaped = any(_origin_has_privilege(role) for role in positional) or any(
            _origin_has_privilege(role) for role in keywords.values()
        )
        if isinstance(func, ast.Name):
            role = self._resolve_name(func.id, ctx)
            if role.kind == "builtin":
                name = role.text or ""
                if name in {"setattr", "delattr"}:
                    raise _Unsupported("loader_builtin_setter_alias")
                if name in _RESOURCE_DYNAMIC_BUILTINS:
                    raise _Unsupported(f"dynamic_execution:{name}")
                if (
                    ctx.audit
                    and name in _RESOURCE_REFLECTION_BUILTINS
                    and positional
                    and (
                        _origin_is_privileged(positional[0])
                        or positional[0].kind == "entry"
                    )
                ):
                    raise _Unsupported("loader_dynamic_member_address")
                if ctx.audit and name not in _PURE_BUILTINS and escaped:
                    raise _Unsupported("loader_privileged_arg_escape")
                if name in {"globals", "locals", "vars"} and not positional:
                    return _ORIGIN_NAMESPACE if ctx.owner is None else _ORIGIN_UNKNOWN
                return self._builtin_result(name, positional)
            if func.id in self.functions:
                if ctx.audit and starred and escaped:
                    raise _Unsupported("loader_privileged_arg_escape")
                if starred:
                    return _ORIGIN_UNKNOWN
                return _origin_substitute(
                    self.summaries.get(func.id, _ORIGIN_UNKNOWN),
                    self._call_bindings(func.id, positional, keywords),
                )
            if func.id in self.class_names:
                return self.module_env.get(func.id, role)
            if ctx.audit and escaped:
                raise _Unsupported("loader_privileged_arg_escape")
            return _ORIGIN_UNKNOWN
        if isinstance(func, ast.Attribute):
            base = self._eval(func.value, ctx)
            return self._attribute_call(base, func.attr, positional, keywords, ctx)
        if ctx.audit and escaped:
            raise _Unsupported("loader_privileged_arg_escape")
        self._eval(func, ctx)
        return _ORIGIN_UNKNOWN

    def _audit_receiver(self, base: _Origin, method: str) -> None:
        if method not in _RESOURCE_MUTATING_METHODS:
            return
        if base.kind == "entry" or _origin_is_privileged(base):
            raise _Unsupported(f"loader_privileged_member_write:{method}")
        if base.kind not in _POSITIVE_WRITE_KINDS:
            raise _Unsupported(f"loader_mutator_target_not_fresh:{base.kind}")

    def _attribute_call(
        self,
        base: _Origin,
        method: str,
        positional: list[_Origin],
        keywords: dict[str, _Origin],
        ctx: _OriginContext,
    ) -> _Origin:
        escaped = any(_origin_has_privilege(role) for role in positional) or any(
            _origin_has_privilege(role) for role in keywords.values()
        )
        if ctx.audit:
            self._audit_receiver(base, method)
            if escaped:
                raise _Unsupported("loader_privileged_arg_escape")
        if base.kind == "registry":
            if method == "get" and positional:
                return self._registry_key(positional[0])
            if method == "copy":
                return _ORIGIN_PRIVILEGED
            return _ORIGIN_UNKNOWN
        if base.kind == "importlib_util":
            if method in {"spec_from_file_location", "module_from_spec"}:
                return _origin_object()
            return _ORIGIN_UNKNOWN
        if base.kind == "mapping" and method == "get" and positional:
            return _origin_mapping_get(base, positional[0])
        return _ORIGIN_UNKNOWN

    def _eval_comprehension(
        self, node: ast.expr, ctx: _OriginContext
    ) -> _Origin:
        inner = _OriginContext(env=dict(ctx.env), owner=ctx.owner, audit=ctx.audit)
        generators = getattr(node, "generators", [])
        for generator in generators:
            iter_role = self._eval(generator.iter, inner)
            self._bind_target(generator.target, _origin_iteration(iter_role), inner)
            for condition in generator.ifs:
                self._eval(condition, inner)
        if isinstance(node, ast.DictComp):
            key_role = self._eval(node.key, inner)
            value_role = self._eval(node.value, inner)
            items: dict[str, _Origin] = {}
            if key_role.kind == "plain" and key_role.text is not None:
                items[key_role.text] = value_role
            return _origin_mapping(items)
        elt = getattr(node, "elt", None)
        return _origin_container([self._eval(elt, inner)])

    # -- binding ------------------------------------------------------------
    def _bind_target(
        self,
        target: ast.expr,
        role: _Origin,
        ctx: _OriginContext,
        *,
        allow_canonical: bool = False,
    ) -> None:
        if isinstance(target, ast.Name):
            ctx.env[target.id] = role
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            for index, item in enumerate(target.elts):
                if isinstance(item, ast.Starred):
                    self._bind_target(item.value, _ORIGIN_UNKNOWN, ctx)
                else:
                    self._bind_target(item, _origin_element(role, index), ctx)
            return
        if isinstance(target, ast.Starred):
            self._bind_target(target.value, _ORIGIN_UNKNOWN, ctx)
            return
        if isinstance(target, ast.Attribute):
            base_role = self._eval(target.value, ctx)
            if ctx.audit and not allow_canonical:
                self._audit_store(base_role, target)
            if isinstance(target.value, ast.Name):
                holder = ctx.env.get(
                    target.value.id,
                    self.module_env.get(target.value.id, _ORIGIN_UNKNOWN),
                )
                if holder.kind == "object":
                    ctx.env[target.value.id] = _origin_object(
                        holder.fields + ((target.attr, role),)
                    )
                else:
                    ctx.env[target.value.id] = _origin_object(((target.attr, role),))
            return
        if isinstance(target, ast.Subscript):
            base_role = self._eval(target.value, ctx)
            if ctx.audit and not allow_canonical:
                self._audit_store(base_role, target)
            literal = self._literal_value(target.slice)
            if isinstance(target.value, ast.Name):
                holder = ctx.env.get(
                    target.value.id,
                    self.module_env.get(target.value.id, _ORIGIN_UNKNOWN),
                )
                if holder.kind == "mapping" and isinstance(literal, str):
                    items = dict(holder.items)
                    items[literal] = role
                    ctx.env[target.value.id] = _origin_mapping(items)
                elif holder.kind == "container" and isinstance(literal, int):
                    elems = list(holder.elems)
                    if -len(elems) <= literal < len(elems):
                        elems[literal] = role
                        ctx.env[target.value.id] = _origin_container(elems)
            return

    def _audit_store(self, base_role: _Origin, target: ast.expr) -> None:
        if base_role.kind == "entry" or _origin_is_privileged(base_role):
            raise _Unsupported(
                f"loader_privileged_member_write:line:{getattr(target, 'lineno', 0)}"
            )
        if base_role.kind not in _POSITIVE_WRITE_KINDS:
            raise _Unsupported(
                "loader_write_target_not_fresh:"
                f"{base_role.kind}:line:{getattr(target, 'lineno', 0)}"
            )

    # -- statements ---------------------------------------------------------
    def _is_canonical_store(self, node: ast.Assign) -> bool:
        return (
            (node.lineno, node.col_offset) == self.allowed_sys_write
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Subscript)
        )

    def _walk_statements(self, statements: list[ast.stmt], ctx: _OriginContext) -> None:
        for statement in statements:
            self._walk_statement(statement, ctx)

    def _walk_statement(self, node: ast.stmt, ctx: _OriginContext) -> None:
        if isinstance(node, ast.Assign):
            value_role = self._eval(node.value, ctx)
            canonical = ctx.audit and self._is_canonical_store(node)
            for target in node.targets:
                self._bind_target(target, value_role, ctx, allow_canonical=canonical)
            return
        if isinstance(node, ast.AnnAssign):
            value_role = self._eval(node.value, ctx)
            self._bind_target(node.target, value_role, ctx)
            return
        if isinstance(node, ast.AugAssign):
            value_role = self._eval(node.value, ctx)
            if isinstance(node.target, ast.Name):
                previous = self._resolve_name(node.target.id, ctx)
                ctx.env[node.target.id] = _origin_join(previous, value_role)
            elif isinstance(node.target, (ast.Attribute, ast.Subscript)):
                base_role = self._eval(node.target.value, ctx)
                if ctx.audit:
                    self._audit_store(base_role, node.target.value)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            iter_role = self._eval(node.iter, ctx)
            before = dict(ctx.env)
            self._bind_target(node.target, _origin_iteration(iter_role), ctx)
            body_ctx = _OriginContext(env=dict(ctx.env), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.body, body_ctx)
            merged = _resource_merge_env(ctx.env, body_ctx.env)
            orelse_ctx = _OriginContext(env=dict(merged), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.orelse, orelse_ctx)
            ctx.env = _resource_merge_env(before, orelse_ctx.env)
            return
        if isinstance(node, ast.While):
            self._eval(node.test, ctx)
            before = dict(ctx.env)
            body_ctx = _OriginContext(env=dict(ctx.env), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.body, body_ctx)
            merged = _resource_merge_env(before, body_ctx.env)
            orelse_ctx = _OriginContext(env=dict(merged), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.orelse, orelse_ctx)
            ctx.env = orelse_ctx.env
            return
        if isinstance(node, ast.If):
            self._eval(node.test, ctx)
            before = dict(ctx.env)
            body_ctx = _OriginContext(env=dict(before), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.body, body_ctx)
            else_ctx = _OriginContext(env=dict(before), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.orelse, else_ctx)
            ctx.env = _resource_merge_env(body_ctx.env, else_ctx.env)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._eval(item.context_expr, ctx)
                if item.optional_vars is not None:
                    self._bind_target(item.optional_vars, _ORIGIN_UNKNOWN, ctx)
            self._walk_statements(node.body, ctx)
            return
        if isinstance(node, ast.Try) or (
            hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)
        ):
            before = dict(ctx.env)
            body_ctx = _OriginContext(env=dict(before), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.body, body_ctx)
            merged = _resource_merge_env(before, body_ctx.env)
            for handler in node.handlers:
                handler_ctx = _OriginContext(
                    env=dict(merged), owner=ctx.owner, audit=ctx.audit
                )
                if handler.name:
                    handler_ctx.env[handler.name] = _ORIGIN_UNKNOWN
                self._eval(handler.type, handler_ctx)
                self._walk_statements(handler.body, handler_ctx)
                merged = _resource_merge_env(merged, handler_ctx.env)
            orelse_ctx = _OriginContext(env=dict(merged), owner=ctx.owner, audit=ctx.audit)
            self._walk_statements(node.orelse, orelse_ctx)
            self._walk_statements(node.finalbody, orelse_ctx)
            ctx.env = orelse_ctx.env
            return
        if isinstance(node, ast.Match):
            subject_role = self._eval(node.subject, ctx)
            before = dict(ctx.env)
            result = dict(before)
            for case in node.cases:
                case_ctx = _OriginContext(env=dict(before), owner=ctx.owner, audit=ctx.audit)
                self._bind_pattern(case.pattern, subject_role, case_ctx)
                self._eval(case.guard, case_ctx)
                self._walk_statements(case.body, case_ctx)
                result = _resource_merge_env(result, case_ctx.env)
            ctx.env = result
            return
        if isinstance(node, ast.ClassDef):
            self._visit_class(node, ctx)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ctx.env[node.name] = _ORIGIN_UNKNOWN
            if ctx.audit and id(node) not in self.function_ids:
                self._audit_nested_function(node)
            return
        if isinstance(node, ast.Return):
            ctx.returns.append(self._eval(node.value, ctx))
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            self._bind_import(node, ctx)
            return
        if isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, (ast.Attribute, ast.Subscript)):
                    base_role = self._eval(target.value, ctx)
                    if ctx.audit:
                        self._audit_store(base_role, target.value)
                if isinstance(target, ast.Name):
                    ctx.env[target.id] = _ORIGIN_UNKNOWN
            return
        if isinstance(node, ast.Expr):
            self._eval(node.value, ctx)
            return
        if isinstance(node, ast.Raise):
            self._eval(node.exc, ctx)
            self._eval(node.cause, ctx)
            return
        if isinstance(node, ast.Assert):
            self._eval(node.test, ctx)
            self._eval(node.msg, ctx)
            return
        if isinstance(
            node, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)
        ):
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                self._walk_statement(child, ctx)
            elif isinstance(child, ast.expr):
                self._eval(child, ctx)

    def _bind_pattern(
        self, pattern: ast.pattern, subject: _Origin, ctx: _OriginContext
    ) -> None:
        if isinstance(pattern, ast.MatchAs):
            if pattern.name is not None:
                ctx.env[pattern.name] = subject
            elif pattern.pattern is not None:
                self._bind_pattern(pattern.pattern, subject, ctx)
            return
        if isinstance(pattern, ast.MatchStar):
            if pattern.name is not None:
                ctx.env[pattern.name] = _ORIGIN_UNKNOWN
            return
        if isinstance(pattern, ast.MatchMapping):
            for key in pattern.keys:
                self._eval(key, ctx)
            for sub_pattern in pattern.patterns:
                self._bind_pattern(sub_pattern, _ORIGIN_UNKNOWN, ctx)
            if pattern.rest is not None:
                ctx.env[pattern.rest] = _ORIGIN_UNKNOWN
            return
        if isinstance(pattern, ast.MatchSequence):
            for index, sub_pattern in enumerate(pattern.patterns):
                self._bind_pattern(sub_pattern, _origin_element(subject, index), ctx)
            return
        if isinstance(pattern, ast.MatchOr):
            joined = _ORIGIN_UNKNOWN
            for _sub_pattern in pattern.patterns:
                joined = _origin_join(joined, subject)
            for name in _pattern_names(pattern):
                ctx.env[name] = joined
            for sub_pattern in pattern.patterns:
                self._bind_pattern(sub_pattern, subject, ctx)
            return
        if isinstance(pattern, ast.MatchValue):
            self._eval(pattern.value, ctx)
            return
        if isinstance(pattern, ast.MatchClass):
            for sub_pattern in pattern.patterns:
                self._bind_pattern(sub_pattern, _ORIGIN_UNKNOWN, ctx)
            for sub_pattern in pattern.kwd_patterns:
                self._bind_pattern(sub_pattern, _ORIGIN_UNKNOWN, ctx)

    def _bind_import(
        self, node: ast.Import | ast.ImportFrom, ctx: _OriginContext
    ) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                root = alias.name.split(".")[0]
                if root == self.sys_name:
                    ctx.env[local] = _ORIGIN_SYS_MODULE
                elif root == self.importlib_name:
                    ctx.env[local] = _ORIGIN_IMPORTLIB_MODULE
                else:
                    ctx.env[local] = _origin_module_object()
            return
        module = node.module or ""
        root = module.split(".")[0]
        for alias in node.names:
            local = alias.asname or alias.name
            if root in {self.sys_name, self.importlib_name}:
                if alias.name == "modules":
                    ctx.env[local] = _ORIGIN_REGISTRY
                elif alias.name == "util":
                    ctx.env[local] = _ORIGIN_IMPORTLIB_UTIL
                else:
                    ctx.env[local] = _ORIGIN_PRIVILEGED
            elif module == "builtins" and alias.name in _RESOURCE_BUILTIN_NAMES:
                ctx.env[local] = _origin_builtin(alias.name)
            else:
                ctx.env[local] = _ORIGIN_UNKNOWN

    def _visit_class(self, node: ast.ClassDef, ctx: _OriginContext) -> None:
        class_ctx = _OriginContext(env=dict(ctx.env), owner=node.name, audit=False)
        self._walk_statements(node.body, class_ctx)
        fields: dict[str, _Origin] = {}
        for statement in node.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        fields[target.id] = self._eval(statement.value, class_ctx)
            elif isinstance(statement, ast.AnnAssign) and isinstance(
                statement.target, ast.Name
            ):
                fields[statement.target.id] = self._eval(statement.value, class_ctx)
        merged = _origin_object(tuple(fields.items()))
        self.class_fields[node.name] = merged.fields
        self.class_names.add(node.name)
        ctx.env[node.name] = merged
        if ctx.audit:
            audit_ctx = _OriginContext(env=dict(ctx.env), owner=node.name, audit=True)
            self._walk_statements(node.body, audit_ctx)

    # -- function summaries / parameter provenance --------------------------
    def _params(self, node: ast.FunctionDef) -> list[str]:
        return _argument_names(node)

    def _function_context(
        self, node: ast.FunctionDef, *, markers: bool
    ) -> _OriginContext:
        ctx = _OriginContext(env=dict(self.module_env), owner=node.name, audit=False)
        params = self._params(node)
        for index, name in enumerate(params):
            if markers:
                ctx.env[name] = _origin_param(index)
            else:
                ctx.env[name] = self.param_roles.get((node.name, name), _ORIGIN_UNKNOWN)
        if node.args.vararg is not None:
            ctx.env[node.args.vararg.arg] = _ORIGIN_UNKNOWN
        if node.args.kwarg is not None:
            ctx.env[node.args.kwarg.arg] = _ORIGIN_UNKNOWN
        return ctx

    def _analyze_function(
        self, node: ast.FunctionDef, *, markers: bool
    ) -> tuple[_Origin, _OriginContext]:
        ctx = self._function_context(node, markers=markers)
        self._walk_statements(node.body, ctx)
        summary = _origin_join_all(ctx.returns) if ctx.returns else _ORIGIN_PLAIN
        return summary, ctx

    def prepare(self) -> None:
        module_ctx = _OriginContext(env={}, audit=False)
        self._walk_statements(self.tree.body, module_ctx)
        self.module_env = dict(module_ctx.env)
        self.module_calls = []
        self._collect_calls(self.tree.body, module_ctx, self.module_calls)
        for _ in range(8):
            previous_params = dict(self.param_roles)
            previous_summaries = dict(self.summaries)
            summaries: dict[str, _Origin] = {}
            collected: list[tuple[str, tuple[_Origin, ...], dict[str, _Origin]]] = (
                list(self.module_calls)
            )
            for name, node in self.functions.items():
                summary, _ctx = self._analyze_function(node, markers=True)
                summaries[name] = summary
            self.summaries = summaries
            for _name, node in self.functions.items():
                ctx = self._function_context(node, markers=False)
                self._walk_statements(node.body, ctx)
                self._collect_calls(node.body, ctx, collected)
            for callee, positional, keywords in collected:
                params = self._params(self.functions[callee])
                for index, role in enumerate(positional):
                    if index < len(params):
                        key = (callee, params[index])
                        self.param_roles[key] = _origin_join(
                            self.param_roles.get(key, _ORIGIN_UNKNOWN), role
                        )
                for keyword, role in keywords.items():
                    if keyword in params:
                        key = (callee, keyword)
                        self.param_roles[key] = _origin_join(
                            self.param_roles.get(key, _ORIGIN_UNKNOWN), role
                        )
            if self.param_roles == previous_params and summaries == previous_summaries:
                break

    def _collect_calls(
        self,
        statements: list[ast.stmt],
        ctx: _OriginContext,
        sink: list[tuple[str, tuple[_Origin, ...], dict[str, _Origin]]],
    ) -> None:
        for statement in statements:
            for child in ast.walk(statement):
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                    callee = child.func.id
                    if callee not in self.functions:
                        continue
                    roles = tuple(self._eval(arg, ctx) for arg in child.args)
                    keyword_roles = {
                        keyword.arg: self._eval(keyword.value, ctx)
                        for keyword in child.keywords
                        if keyword.arg is not None
                    }
                    sink.append((callee, roles, keyword_roles))

    def _audit_nested_function(self, node: ast.FunctionDef) -> None:
        ctx = _OriginContext(env=dict(self.module_env), owner=node.name, audit=True)
        for name in self._params(node):
            ctx.env[name] = _ORIGIN_UNKNOWN
        self._walk_statements(node.body, ctx)

    def audit(self, allowed_sys_write: tuple[int, int]) -> None:
        self.allowed_sys_write = allowed_sys_write
        self._audit_inventory_facts()
        module_ctx = _OriginContext(env=dict(self.module_env), audit=True)
        self._walk_statements(self.tree.body, module_ctx)
        for _name, node in self.functions.items():
            ctx = self._function_context(node, markers=False)
            ctx.audit = True
            self._walk_statements(node.body, ctx)


def _pattern_names(pattern: ast.pattern) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(pattern):
        name = getattr(node, "name", None)
        if isinstance(name, str):
            names.add(name)
        rest = getattr(node, "rest", None)
        if isinstance(rest, str):
            names.add(rest)
    return names


def _verify_path_binding_origins(tree: ast.Module) -> None:
    """SPLIT_SCRIPT/PROJECT_ROOT/Path/__file__ must keep literal binding origins."""
    inventory = BindingInventory(tree)
    module_scope = inventory.module_scope_id
    for name in ("PROJECT_ROOT", "SPLIT_SCRIPT"):
        events = inventory.bindings(name)
        if not events:
            raise _Unsupported(f"module_literal_binding_not_unique:{name}")
        if len(events) != 1:
            raise _Unsupported(f"module_literal_binding_rebound:{name}")
        event = events[0]
        if (
            event.scope_id != module_scope
            or event.kind != "assign"
            or not event.simple_target
            or not event.value_binding
            or event.conditional
            or event.unproven is not None
        ):
            raise _Unsupported(f"module_literal_binding_rebound:{name}")
    path_events = inventory.bindings("Path")
    if (
        len(path_events) != 1
        or path_events[0].scope_id != module_scope
        or path_events[0].kind != "import_from"
        or path_events[0].import_source != "pathlib"
        or path_events[0].imported_name != "Path"
        or path_events[0].conditional
    ):
        raise _Unsupported("path_import_origin_unproven")
    if inventory.bindings("__file__"):
        raise _Unsupported("path_free_name_rebound:__file__")


def _verify_canonical_import_identity(
    tree: ast.Module,
    inventory: BindingInventory,
    sys_name: str,
    importlib_name: str,
) -> None:
    """The privileged names must be the unique real stdlib imports, no aliasing."""
    module_scope = inventory.module_scope_id
    for name, expected in ((sys_name, "sys"), (importlib_name, "importlib")):
        events = inventory.bindings(name)
        if len(events) != 1:
            raise _Unsupported(f"loader_import_origin_not_unique:{name}")
        event = events[0]
        source = event.import_source or ""
        if (
            event.scope_id != module_scope
            or event.syntactic_scope_id != module_scope
            or event.kind != "import"
            or source.split(".")[0] != expected
            or event.conditional
            or event.unproven is not None
        ):
            raise _Unsupported(f"loader_import_origin_unproven:{name}")
    privileged_roots = {sys_name, importlib_name}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in privileged_roots:
                raise _Unsupported(
                    f"loader_import_origin_from_import:{node.module}"
                )
            if node.module == "builtins" and any(
                alias.name in {"setattr", "delattr"} for alias in node.names
            ):
                raise _Unsupported("loader_builtin_writer_import")


def _audit_privileged_source_escapes(
    tree: ast.Module,
    sys_name: str,
    importlib_name: str,
    allowed_sys_write: tuple[int, int],
) -> None:
    """Reject any unproven route from a privileged resource to a write/call.

    Source facts come from the shared BindingInventory (canonical import
    identity, unproven escapes, native namespace mutations); value ownership is
    the bounded _ResourceOrigins lattice, so class fields, container elements,
    loop targets, annotated fields, parameters and function returns keep their
    privileged kind instead of decaying into ordinary data.
    """
    inventory = BindingInventory(tree)
    _verify_canonical_import_identity(tree, inventory, sys_name, importlib_name)
    origins = _ResourceOrigins(tree, inventory, sys_name, importlib_name)
    origins.prepare()
    origins.audit(allowed_sys_write)


def _audit_loader_namespace_integrity(
    tree: ast.Module, allowed_sys_write: tuple[int, int]
) -> None:
    sys_locals: list[str] = []
    importlib_locals: list[str] = []
    import_locals: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Import):
            continue
        for alias in node.names:
            local_name = alias.asname or alias.name.split(".")[0]
            import_locals.append(local_name)
            if alias.name == "sys":
                sys_locals.append(local_name)
            elif alias.name.split(".")[0] == "importlib":
                importlib_locals.append(local_name)
    if len(sys_locals) != 1 or len(importlib_locals) != 1:
        raise _Unsupported("loader_import_source_not_unique")
    sys_name, importlib_name = sys_locals[0], importlib_locals[0]
    if sys_name != "sys" or importlib_name != "importlib":
        raise _Unsupported("loader_import_alias_unsupported")
    _verify_canonical_import_identity(
        tree, BindingInventory(tree), sys_name, importlib_name
    )
    _audit_privileged_source_escapes(
        tree, sys_name, importlib_name, allowed_sys_write
    )
    from_sys_aliases: set[str] = set()
    from_importlib_aliases: set[str] = set()
    guarded_import_locals: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        for alias in node.names:
            local_name = alias.asname or alias.name
            if node.module == "sys" and alias.name == "modules":
                from_sys_aliases.add(local_name)
                guarded_import_locals.add(local_name)
            elif node.module == "importlib":
                from_importlib_aliases.add(local_name)
                guarded_import_locals.add(local_name)
            elif node.module == "builtins" and alias.name in {"setattr", "delattr", "getattr"}:
                raise _Unsupported("loader_builtin_writer_import")
    for local_name in guarded_import_locals:
        if _binding_nodes(tree, local_name):
            raise _Unsupported(f"loader_import_rebound:{local_name}")
        if any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and item.name == local_name
            for item in ast.walk(tree)
        ):
            raise _Unsupported(f"loader_import_shadowed:{local_name}")
    for local_name in (sys_name, importlib_name):
        if _binding_nodes(tree, local_name):
            raise _Unsupported(f"loader_import_rebound:{local_name}")
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == local_name
            for node in ast.walk(tree)
        ):
            raise _Unsupported(f"loader_import_shadowed:{local_name}")
        if sum(1 for item in import_locals if item == local_name) != 1:
            raise _Unsupported(f"loader_import_duplicated:{local_name}")
    alias_map: dict[str, str] = {}
    for node in tree.body:
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            continue
        target = node.targets[0].id
        value = node.value
        if isinstance(value, ast.Name):
            alias_map[target] = value.id
        elif (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in {"globals", "locals", "vars"}
        ):
            alias_map[target] = "__namespace__"

    def resolve(name: str) -> str:
        seen: set[str] = set()
        while name in alias_map and name not in seen:
            seen.add(name)
            name = alias_map[name]
        return name

    self_module_names: set[str] = set()
    for node in tree.body:
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Subscript)
            and isinstance(node.value.value, ast.Attribute)
            and node.value.value.attr == "modules"
            and isinstance(node.value.value.value, ast.Name)
            and resolve(node.value.value.value.id) == sys_name
            and isinstance(node.value.slice, ast.Name)
            and node.value.slice.id == "__name__"
        ):
            continue
        self_module_names.add(node.targets[0].id)

    def is_self_module(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name) and expr.id in self_module_names:
            return True
        return (
            isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Attribute)
            and expr.value.attr == "modules"
            and isinstance(expr.value.value, ast.Name)
            and resolve(expr.value.value.id) == sys_name
            and isinstance(expr.slice, ast.Name)
            and expr.slice.id == "__name__"
        )

    def root_name(expr: ast.expr) -> str | None:
        current: ast.expr = expr
        while isinstance(current, (ast.Attribute, ast.Subscript)):
            current = current.value
        if isinstance(current, ast.Call) and isinstance(current.func, ast.Name):
            return current.func.id
        return current.id if isinstance(current, ast.Name) else None

    registry_aliases = {sys_name} | from_sys_aliases
    util_aliases = {importlib_name} | from_importlib_aliases
    entry_aliases: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in tree.body:
            if not (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                continue
            target = node.targets[0].id
            value = node.value
            if isinstance(value, ast.Name):
                resolved = resolve(value.id)
                if resolved in registry_aliases and target not in registry_aliases:
                    registry_aliases.add(target)
                    changed = True
                if resolved in util_aliases and target not in util_aliases:
                    util_aliases.add(target)
                    changed = True
                if resolved in entry_aliases and target not in entry_aliases:
                    entry_aliases.add(target)
                    changed = True
            if (
                isinstance(value, ast.Attribute)
                and value.attr == "modules"
                and isinstance(value.value, ast.Name)
                and resolve(value.value.id) in registry_aliases
                and target not in registry_aliases
            ):
                registry_aliases.add(target)
                changed = True
            if (
                isinstance(value, ast.Attribute)
                and isinstance(value.value, ast.Name)
                and resolve(value.value.id) == importlib_name
                and target not in util_aliases
            ):
                util_aliases.add(target)
                changed = True
            if (
                isinstance(value, ast.Subscript)
                and isinstance(value.value, ast.Attribute)
                and value.value.attr == "modules"
                and isinstance(value.value.value, ast.Name)
                and resolve(value.value.value.id) in registry_aliases
                and target not in entry_aliases
            ):
                entry_aliases.add(target)
                changed = True
            if is_self_module(value) and target not in entry_aliases:
                entry_aliases.add(target)
                changed = True

    def mutates_module_state(target: ast.expr) -> bool:
        if is_self_module(target):
            return True
        if isinstance(target, (ast.Attribute, ast.Subscript)) and is_self_module(target.value):
            return True
        if (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "modules"
            and isinstance(target.value.value, ast.Name)
            and resolve(target.value.value.id) == sys_name
        ):
            return True
        root = root_name(target)
        return root is not None and (
            resolve(root) == "__namespace__"
            or root in registry_aliases
            or root in entry_aliases
        )

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"setattr", "delattr"}
        ):
            raise _Unsupported("loader_dynamic_attribute_writer")
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
            assigned = (
                list(node.targets)
                if isinstance(node, (ast.Assign, ast.Delete))
                else [node.target]
            )
            for target in assigned:
                root = root_name(target)
                if root is not None and root in util_aliases:
                    raise _Unsupported("loader_importlib_member_write")
                if not mutates_module_state(target):
                    continue
                canonical = (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and (node.lineno, node.col_offset) == allowed_sys_write
                    and isinstance(target, ast.Subscript)
                )
                if not canonical:
                    raise _Unsupported("loader_module_state_write")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"update", "setdefault", "clear", "pop", "__setitem__", "__delitem__"}
        ):
            receiver = node.func.value
            if (
                is_self_module(receiver)
                or (isinstance(receiver, ast.Name) and resolve(receiver.id) == sys_name)
                or (
                    isinstance(receiver, ast.Name)
                    and resolve(receiver.id) in registry_aliases
                )
                or (
                    isinstance(receiver, ast.Attribute)
                    and receiver.attr == "modules"
                    and isinstance(receiver.value, ast.Name)
                    and resolve(receiver.value.id) == sys_name
                )
                or root_name(receiver) == "__namespace__"
                or (
                    root_name(receiver) is not None
                    and root_name(receiver) in (registry_aliases | entry_aliases | util_aliases)
                )
            ):
                raise _Unsupported("loader_module_state_method")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
        ):
            if any(
                isinstance(argument, ast.Constant)
                and argument.value in {"__dict__", "__class__", "__mro__", "__bases__"}
                for argument in node.args
            ):
                raise _Unsupported("loader_dynamic_member_address")
            if node.args:
                first = node.args[0]
                if (
                    is_self_module(first)
                    or (
                        isinstance(first, ast.Name)
                        and resolve(first.id) in (registry_aliases | util_aliases | entry_aliases)
                    )
                ):
                    raise _Unsupported("loader_dynamic_member_address")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"vars", "globals", "locals"}
            and node.args
        ):
            first = node.args[0]
            if (
                is_self_module(first)
                or (
                    isinstance(first, ast.Name)
                    and resolve(first.id) in (registry_aliases | util_aliases | entry_aliases)
                )
            ):
                raise _Unsupported("loader_dynamic_member_address")


def _verify_loader(
    loader: ast.FunctionDef,
    switch_file: Path,
    module: dict[str, list[ast.expr]],
    functions: dict[str, ast.FunctionDef],
) -> tuple[Path, str]:
    if loader.decorator_list:
        raise _Unsupported(f"loader_decorated:{loader.name}")
    args = loader.args
    if args.posonlyargs or args.args or args.vararg or args.kwonlyargs or args.kwarg:
        raise _Unsupported(f"loader_signature_not_literal:{loader.name}")
    body = [
        statement
        for statement in loader.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    if len(body) != 10:
        raise _Unsupported(f"loader_statement_sequence:{len(body)}")
    switch_tree = _parse(switch_file)

    def single_name_assign(statement: ast.stmt) -> str:
        if not (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
        ):
            raise _Unsupported(f"loader_statement_not_assign:{type(statement).__name__}")
        return statement.targets[0].id

    name_var = single_name_assign(body[0])
    if not (
        isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
        and body[0].value.value
    ):
        raise _Unsupported("loader_name_not_literal")
    existing_var = single_name_assign(body[1])
    if not (
        isinstance(body[1].value, ast.Call)
        and isinstance(body[1].value.func, ast.Attribute)
        and body[1].value.func.attr == "get"
        and isinstance(body[1].value.func.value, ast.Attribute)
        and body[1].value.func.value.attr == "modules"
        and isinstance(body[1].value.func.value.value, ast.Name)
        and body[1].value.func.value.value.id == "sys"
        and len(body[1].value.args) == 1
        and isinstance(body[1].value.args[0], ast.Name)
        and body[1].value.args[0].id == name_var
        and not body[1].value.keywords
    ):
        raise _Unsupported("loader_cache_lookup")
    if not (
        isinstance(body[2], ast.If)
        and not body[2].orelse
        and len(body[2].body) == 1
        and isinstance(body[2].body[0], ast.Return)
        and isinstance(body[2].test, ast.Call)
        and isinstance(body[2].test.func, ast.Name)
        and len(body[2].test.args) == 1
        and isinstance(body[2].test.args[0], ast.Name)
        and body[2].test.args[0].id == existing_var
        and not body[2].test.keywords
    ):
        raise _Unsupported("loader_cache_positive_branch")
    if not (
        isinstance(body[3], ast.Assign)
        and len(body[3].targets) == 1
        and isinstance(body[3].targets[0], ast.Name)
    ):
        raise _Unsupported("loader_spec_assignment")
    spec_var = body[3].targets[0].id
    spec_call = body[3].value
    if not (
        isinstance(spec_call, ast.Call)
        and isinstance(spec_call.func, ast.Attribute)
        and spec_call.func.attr == "spec_from_file_location"
        and isinstance(spec_call.func.value, ast.Attribute)
        and spec_call.func.value.attr == "util"
        and isinstance(spec_call.func.value.value, ast.Name)
        and spec_call.func.value.value.id == "importlib"
        and len(spec_call.args) == 2
        and isinstance(spec_call.args[0], ast.Name)
        and spec_call.args[0].id == name_var
        and not spec_call.keywords
    ):
        raise _Unsupported("loader_spec_call")
    path_expr = spec_call.args[1]
    _verify_standard_path_names(switch_tree, path_expr)
    lookup = _lookup_factory(module, _local_values(loader))
    split_path = _resolve_path(path_expr, switch_file, lookup)
    if not split_path.is_file():
        raise _Unsupported(f"split_source_missing:{split_path.name}")
    if split_path.name != "cold_archive_split.py" or split_path.parent.name != "scripts":
        raise _Unsupported(f"loader_spec_path_not_literal_sibling:{split_path.name}")
    if not (
        isinstance(body[4], ast.If)
        and not body[4].orelse
        and len(body[4].body) == 1
        and isinstance(body[4].body[0], ast.Raise)
        and isinstance(body[4].test, ast.BoolOp)
        and isinstance(body[4].test.op, ast.Or)
        and len(body[4].test.values) == 2
    ):
        raise _Unsupported("loader_spec_loader_check")
    checked_spec = False
    checked_loader = False
    for child in ast.walk(body[4].test):
        if not (isinstance(child, ast.Compare) and any(isinstance(op, ast.Is) for op in child.ops)):
            continue
        if (
            isinstance(child.left, ast.Name)
            and child.left.id == spec_var
            and any(isinstance(item, ast.Constant) and item.value is None for item in child.comparators)
        ):
            checked_spec = True
        if (
            isinstance(child.left, ast.Attribute)
            and child.left.attr == "loader"
            and isinstance(child.left.value, ast.Name)
            and child.left.value.id == spec_var
            and any(isinstance(item, ast.Constant) and item.value is None for item in child.comparators)
        ):
            checked_loader = True
    if not (checked_spec and checked_loader):
        raise _Unsupported("loader_spec_loader_unchecked")
    module_var = single_name_assign(body[5])
    if not (
        isinstance(body[5].value, ast.Call)
        and isinstance(body[5].value.func, ast.Attribute)
        and body[5].value.func.attr == "module_from_spec"
        and isinstance(body[5].value.func.value, ast.Attribute)
        and body[5].value.func.value.attr == "util"
        and isinstance(body[5].value.func.value.value, ast.Name)
        and body[5].value.func.value.value.id == "importlib"
        and len(body[5].value.args) == 1
        and isinstance(body[5].value.args[0], ast.Name)
        and body[5].value.args[0].id == spec_var
        and not body[5].value.keywords
    ):
        raise _Unsupported("loader_module_from_spec")
    if not (
        isinstance(body[6], ast.Assign)
        and len(body[6].targets) == 1
        and isinstance(body[6].targets[0], ast.Subscript)
        and isinstance(body[6].targets[0].value, ast.Attribute)
        and body[6].targets[0].value.attr == "modules"
        and isinstance(body[6].targets[0].value.value, ast.Name)
        and body[6].targets[0].value.value.id == "sys"
        and isinstance(body[6].targets[0].slice, ast.Name)
        and body[6].targets[0].slice.id == name_var
        and isinstance(body[6].value, ast.Name)
        and body[6].value.id == module_var
    ):
        raise _Unsupported("loader_registry_store")
    if not (
        isinstance(body[7], ast.Expr)
        and isinstance(body[7].value, ast.Call)
        and isinstance(body[7].value.func, ast.Attribute)
        and body[7].value.func.attr == "exec_module"
        and isinstance(body[7].value.func.value, ast.Attribute)
        and body[7].value.func.value.attr == "loader"
        and isinstance(body[7].value.func.value.value, ast.Name)
        and body[7].value.func.value.value.id == spec_var
        and len(body[7].value.args) == 1
        and isinstance(body[7].value.args[0], ast.Name)
        and body[7].value.args[0].id == module_var
        and not body[7].value.keywords
    ):
        raise _Unsupported("loader_exec_module")
    if not (
        isinstance(body[8], ast.Assign)
        and len(body[8].targets) == 1
        and isinstance(body[8].targets[0], ast.Attribute)
        and isinstance(body[8].targets[0].value, ast.Name)
        and body[8].targets[0].value.id == module_var
        and isinstance(body[8].targets[0].attr, str)
        and isinstance(body[8].value, ast.Attribute)
        and body[8].value.attr == "st_mtime_ns"
        and isinstance(body[8].value.value, ast.Call)
        and isinstance(body[8].value.value.func, ast.Attribute)
        and body[8].value.value.func.attr == "stat"
        and isinstance(body[8].value.value.func.value, ast.Name)
        and body[8].value.value.func.value.id == _path_root_name(path_expr)
        and not body[8].value.value.args
        and not body[8].value.value.keywords
    ):
        raise _Unsupported("loader_marker_assignment")
    if not (
        isinstance(body[9], ast.Return)
        and isinstance(body[9].value, ast.Name)
        and body[9].value.id == module_var
    ):
        raise _Unsupported("loader_final_return")
    _audit_loader_namespace_integrity(
        switch_tree, (body[6].lineno, body[6].col_offset)
    )
    tree_parents = _parents(switch_tree)

    def enclosing_function(node: ast.AST) -> ast.AST | None:
        current = tree_parents.get(node)
        while current is not None and not isinstance(current, ast.FunctionDef):
            current = tree_parents.get(current)
        return current

    sys_registry_writes = [
        node
        for node in ast.walk(switch_tree)
        if isinstance(node, ast.Assign)
        and isinstance(enclosing_function(node), ast.FunctionDef)
        and enclosing_function(node).name == loader.name
        and enclosing_function(node).lineno == loader.lineno
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Subscript)
        and isinstance(node.targets[0].value, ast.Attribute)
        and node.targets[0].value.attr == "modules"
        and isinstance(node.targets[0].value.value, ast.Name)
        and node.targets[0].value.value.id == "sys"
    ]
    if len(sys_registry_writes) != 1 or (
        sys_registry_writes[0].lineno,
        sys_registry_writes[0].col_offset,
    ) != (body[6].lineno, body[6].col_offset):
        raise _Unsupported("loader_registry_writes")
    for node in switch_tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".")[0]
                if local_name in {name_var, spec_var, module_var, loader.name}:
                    raise _Unsupported(f"loader_module_name_imported:{local_name}")
    canonical_positions = {
        (body[0].lineno, body[0].col_offset),
        (body[3].lineno, body[3].col_offset),
        (body[5].lineno, body[5].col_offset),
    }
    for guarded_name in {name_var, spec_var, module_var}:
        for site in _binding_nodes(switch_tree, guarded_name):
            owner = enclosing_function(site)
            if (
                owner is not None
                and not (
                    isinstance(owner, ast.FunctionDef)
                    and owner.name == loader.name
                    and owner.lineno == loader.lineno
                )
            ):
                continue
            if (site.lineno, site.col_offset) not in canonical_positions:
                raise _Unsupported(f"loader_name_conflict:{guarded_name}")
    if _binding_nodes(switch_tree, loader.name):
        raise _Unsupported(f"loader_name_rebound:{loader.name}")
    if _binding_nodes(loader, name_var) != [body[0]] or _binding_nodes(loader, existing_var) != [body[1]]:
        raise _Unsupported("loader_cache_names_rebound")
    if _binding_nodes(loader, spec_var) != [body[3]] or _binding_nodes(loader, module_var) != [body[5]]:
        raise _Unsupported("loader_alias_rebound")
    if not _verify_cache_guard(
        body[2].body[0], loader, switch_file, split_path, module, _local_values(loader), lookup, functions
    ):
        raise _Unsupported(f"loader_extra_return:{loader.name}")
    evidence = (
        f"{loader.name}: canonical 10-statement literal sibling loader sequence; "
        f"source={split_path.name}"
    )
    return split_path.resolve(), evidence


def _path_root_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    raise _Unsupported("loader_path_not_name")


def _module_scope_conflict(
    tree: ast.Module,
    protected: set[str],
    allowed_nodes: set[int] | None = None,
) -> bool:
    allowed = allowed_nodes or set()
    for name in protected:
        if any(id(node) not in allowed for node in _binding_nodes(tree, name)):
            return True

    def targets_of(node: ast.AST) -> list[ast.expr]:
        if isinstance(node, ast.Assign):
            return list(node.targets)
        if isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            return [node.target]
        if isinstance(node, ast.Delete):
            return list(node.targets)
        return []

    for node in ast.walk(tree):
        if id(node) in allowed:
            continue
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name in protected
        ):
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".")[0]
                if local_name in protected:
                    return True
        for target in targets_of(node):
            for child in ast.walk(target):
                if isinstance(child, ast.Name) and child.id in protected:
                    return True
                if isinstance(child, ast.Attribute) and child.attr in protected:
                    return True
                if (
                    isinstance(child, ast.Subscript)
                    and isinstance(child.slice, ast.Constant)
                    and isinstance(child.slice.value, str)
                    and (
                        child.slice.value in protected
                        or "module_identity" in child.slice.value
                    )
                ):
                    return True
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Call)
                and isinstance(target.value.func, ast.Name)
                and target.value.func.id in {"globals", "locals", "vars"}
            ):
                return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "setattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and (
                node.args[1].value in protected
                or "module_identity" in str(getattr(node.args[0], "value", ""))
            )
        ):
            return True
    return False


def _verify_cache_guard(
    return_node: ast.Return,
    loader: ast.FunctionDef,
    switch_file: Path,
    split_path: Path,
    module: dict[str, list[ast.expr]],
    local: dict[str, list[ast.expr]],
    lookup: Any,
    functions: dict[str, ast.FunctionDef],
) -> bool:
    """Verify the single call-shape that may reuse a cached module.

    The loader may return a cached object only through a direct positive branch
    of _is_current_split_module(existing) whose helper body is nothing but a
    return of the independently committed primitive imported by its real
    module/name identity, called with the exact module argument, the literal
    SPLIT_SCRIPT source path and the literal marker attribute that the loader
    itself wrote after exec. Origin/file/mtime heuristics are not interpreted
    here; that contract belongs to the reviewed primitive.
    """
    value = return_node.value
    if not isinstance(value, ast.Name):
        return False
    cached_name = value.id
    try:
        assigned = _single(local.get(cached_name), cached_name)
    except _Unsupported:
        return False
    if not (
        isinstance(assigned, ast.Call)
        and isinstance(assigned.func, ast.Attribute)
        and assigned.func.attr == "get"
        and isinstance(assigned.func.value, ast.Attribute)
        and assigned.func.value.attr == "modules"
        and isinstance(assigned.func.value.value, ast.Name)
        and assigned.func.value.value.id == "sys"
    ):
        return False
    parents = _parents(loader)
    guard: ast.If | None = None
    current: ast.AST | None = parents.get(return_node)
    while current is not None and not isinstance(current, ast.FunctionDef):
        if isinstance(current, ast.If) and return_node in current.body:
            guard = current
        current = parents.get(current)
    if guard is None:
        return False
    if not any(statement is guard for statement in loader.body):
        return False
    ancestor = parents.get(guard)
    while ancestor is not None and not isinstance(ancestor, ast.FunctionDef):
        if isinstance(ancestor, ast.If) and _const_truth(ancestor.test) is False:
            return False
        ancestor = parents.get(ancestor)
    if len(guard.body) != 1 or guard.body[0] is not return_node:
        return False
    if guard.lineno <= assigned.lineno:
        return False
    test = guard.test
    if not (
        isinstance(test, ast.Call)
        and isinstance(test.func, ast.Name)
        and len(test.args) == 1
        and isinstance(test.args[0], ast.Name)
        and test.args[0].id == cached_name
        and not test.keywords
    ):
        return False
    helper_name = test.func.id
    helper = functions.get(helper_name)
    if helper is None:
        return False
    if helper.decorator_list:
        return False
    scope_tree = _parse(switch_file)
    scope_allowed = {
        id(node)
        for node in ast.walk(scope_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.name in {helper_name, loader.name}
    }
    if _module_scope_conflict(
        scope_tree,
        {helper_name, loader.name},
        scope_allowed,
    ):
        return False
    if _binding_nodes(loader, helper_name):
        return False
    helper_params = _positional_params(helper)
    if len(helper_params) != 1:
        return False
    helper_body = [
        statement
        for statement in helper.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    if (
        len(helper_body) != 1
        or not isinstance(helper_body[0], ast.Return)
        or helper_body[0].value is None
    ):
        return False
    primitive_call = helper_body[0].value
    if not (
        isinstance(primitive_call, ast.Call)
        and isinstance(primitive_call.func, ast.Name)
        and len(primitive_call.args) == 1
        and isinstance(primitive_call.args[0], ast.Name)
        and primitive_call.args[0].id == helper_params[0]
    ):
        return False
    keywords = {
        keyword.arg: keyword.value for keyword in primitive_call.keywords if keyword.arg
    }
    if set(keywords) != {"source_path", "marker_attr"}:
        return False
    marker_value = keywords["marker_attr"]
    if not (
        isinstance(marker_value, ast.Constant) and isinstance(marker_value.value, str)
    ):
        return False
    try:
        source_value = _resolve_path(keywords["source_path"], switch_file, lookup)
    except _Unsupported:
        return False
    if not source_value.is_absolute() or source_value.resolve() != split_path.resolve():
        return False
    imported_name = primitive_call.func.id
    switch_tree = _parse(switch_file)
    import_nodes = [
        node
        for node in switch_tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module == "app.core.storage.module_identity"
        and any(alias.name == "cached_module_matches_source" for alias in node.names)
    ]
    if len(import_nodes) != 1:
        return False
    import_node = import_nodes[0]
    local_imports = [
        alias.asname or alias.name
        for alias in import_node.names
        if alias.name == "cached_module_matches_source"
    ]
    if local_imports != [imported_name]:
        return False
    if _module_scope_conflict(
        switch_tree, {imported_name}, {id(import_node)}
    ):
        return False
    for node in ast.walk(switch_tree):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == imported_name:
            return False
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if _target_contains(target, imported_name):
                    return False
        if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and _target_contains(
            node.target, imported_name
        ):
            return False
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node is not import_node:
            for alias in node.names:
                if (alias.asname or alias.name.split(".")[0]) == imported_name:
                    return False
    marker_attribute = marker_value.value
    marker_assignments = [
        node
        for node in ast.walk(loader)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == marker_attribute
    ]
    return len(marker_assignments) == 1


def _namespace_name(tree: ast.Module) -> str:
    candidates: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _NAMESPACE_ATTRS
            and isinstance(node.value, ast.Name)
        ):
            candidates.add(node.value.id)
    if len(candidates) != 1:
        raise _Unsupported(f"namespace_aliases_not_unique:{sorted(candidates)}")
    return candidates.pop()


def _resolve_namespace_in_function(
    function: ast.FunctionDef,
    namespace: str,
    switch_file: Path,
    module: dict[str, list[ast.expr]],
    functions: dict[str, ast.FunctionDef],
) -> tuple[Path, str]:
    local = _local_values(function)
    expr = _single(local.get(namespace), f"{function.name}.{namespace}")
    seen: set[str] = set()
    while isinstance(expr, ast.Name):
        if expr.id in seen:
            raise _Unsupported(f"namespace_alias_cycle:{function.name}")
        seen.add(expr.id)
        if expr.id in local:
            expr = _single(local[expr.id], expr.id)
        else:
            expr = _single(module.get(expr.id), expr.id)
    if (
        not isinstance(expr, ast.Call)
        or not isinstance(expr.func, ast.Name)
        or expr.args
        or expr.keywords
    ):
        raise _Unsupported(f"namespace_binding_not_loader_call:{function.name}")
    loader = functions.get(expr.func.id)
    if loader is None:
        raise _Unsupported(f"namespace_loader_not_local:{function.name}:{expr.func.id}")
    return _verify_loader(loader, switch_file, module, functions)


def _verify_namespace_bindings(
    tree: ast.Module,
    namespace: str,
    functions: dict[str, ast.FunctionDef],
    switch_file: Path,
    module: dict[str, list[ast.expr]],
) -> tuple[Path, str]:
    evidence: str | None = None
    resolved: set[str] = set()
    bindings = 0
    used = False
    for function in functions.values():
        references = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == namespace
        ]
        if not references:
            continue
        used = True
        function_path, function_evidence = _resolve_namespace_in_function(
            function, namespace, switch_file, module, functions
        )
        resolved.add(str(function_path))
        bindings += 1
        evidence = function_evidence
    if not used or evidence is None:
        raise _Unsupported("namespace_never_used")
    if len(resolved) != 1:
        raise _Unsupported(f"namespace_bindings_diverge:{sorted(resolved)}")
    canonical = Path(next(iter(resolved)))
    return canonical, evidence + f"; all {bindings} namespace-bindings resolve to the same file"


# --------------------------------------------------------------------------- #
# Sibling module (cold_archive_split.py) real definitions
# --------------------------------------------------------------------------- #
def _validate_suffix(value: str) -> None:
    if not value or not _SUFFIX_RE.match(value):
        raise _Unsupported(f"parked_suffix_not_identifier_suffix:{value!r}")


def _verify_states(assignments: dict[str, list[ast.expr]]) -> tuple[str, str, str]:
    switched = _module_constant(assignments, "SWITCH_SWITCHED")
    pending = _module_constant(assignments, "SWITCH_PENDING")
    if switched != "switched" or pending != "pending":
        raise _Unsupported("switch_state_constants_changed")
    states_expr = _single(assignments.get("_ALLOWED_SWITCH_STATES"), "_ALLOWED_SWITCH_STATES")
    if not (isinstance(states_expr, ast.Call) and isinstance(states_expr.func, ast.Name)):
        raise _Unsupported("switch_state_set_not_literal")
    if states_expr.func.id != "frozenset" or len(states_expr.args) != 1:
        raise _Unsupported("switch_state_set_not_frozenset")
    inner = states_expr.args[0]
    if not isinstance(inner, ast.Set):
        raise _Unsupported("switch_state_set_not_literal")
    members: set[str] = set()
    for item in inner.elts:
        if not isinstance(item, ast.Name):
            raise _Unsupported("switch_state_set_member_not_constant_name")
        members.add(_module_constant(assignments, item.id))
    if members != _STATES:
        raise _Unsupported("switch_state_set_does_not_match_contract")
    return (
        switched,
        pending,
        "SWITCH_SWITCHED=switched / SWITCH_PENDING=pending are the only "
        "physical_switch states",
    )


def _verify_config_table_guard(
    assignments: dict[str, list[ast.expr]], functions: dict[str, ast.FunctionDef]
) -> str:
    """Bind the identifier regex to the actual config-table validation site.

    Accepted only when the validated name is assigned from entry.get("table"),
    that name has exactly one binding, the regex receiver is the actual module
    re.compile literal used in a Not(...match(name)) rejection branch that
    raises, and the same name later becomes ColdTable(table=name). A second
    constant borrowing .match elsewhere is not evidence.
    """
    attacks = [
        "x; DROP TABLE stock_beta; --",
        "main.stock_beta",
        "stock beta",
        "stock-beta",
        "1stock",
        "stock_beta;",
    ]
    positives = ["stock_beta", "csmar_risk_factors"]
    for function in functions.values():
        name_binding = None
        for node in ast.walk(function):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            if not isinstance(node.targets[0], ast.Name):
                continue
            value = node.value
            if not (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and value.func.attr == "get"
                and len(value.args) == 1
                and isinstance(value.args[0], ast.Constant)
                and value.args[0].value == "table"
            ):
                continue
            name_binding = node
        if name_binding is None:
            continue
        table_name = name_binding.targets[0].id
        if _binding_nodes(function, table_name) != [name_binding]:
            raise _Unsupported(f"config_table_name_rebound:{function.name}")
        rejection: ast.If | None = None
        match_call: ast.Call | None = None
        regex_name = ""
        for node in ast.walk(function):
            if not isinstance(node, ast.If):
                continue
            for child in ast.walk(node.test):
                if not (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "match"
                    and len(child.args) == 1
                    and isinstance(child.args[0], ast.Name)
                    and child.args[0].id == table_name
                    and isinstance(child.func.value, ast.Name)
                ):
                    continue
                negated = any(
                    isinstance(up, ast.UnaryOp)
                    and isinstance(up.op, ast.Not)
                    and any(item is child for item in ast.walk(up.operand))
                    for up in ast.walk(node.test)
                )
                if not negated:
                    continue
                if not any(isinstance(item, ast.Raise) for item in ast.walk(node)):
                    continue
                rejection = node
                match_call = child
                regex_name = child.func.value.id
            if rejection is not None:
                break
        if rejection is None or match_call is None:
            continue
        downstream = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "ColdTable"
            and any(
                keyword.arg == "table"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == table_name
                for keyword in node.keywords
            )
            and node.lineno > rejection.lineno
        ]
        if not downstream:
            raise _Unsupported(f"config_table_name_not_bound_to_inventory:{table_name}")
        regex_expr = _single(assignments.get(regex_name), regex_name)
        if not (
            isinstance(regex_expr, ast.Call)
            and isinstance(regex_expr.func, ast.Attribute)
            and regex_expr.func.attr == "compile"
            and len(regex_expr.args) == 1
            and isinstance(regex_expr.args[0], ast.Constant)
            and isinstance(regex_expr.args[0].value, str)
        ):
            raise _Unsupported(f"config_table_regex_not_module_compile:{regex_name}")
        try:
            pattern = re.compile(regex_expr.args[0].value)
        except re.error as error:
            raise _Unsupported(f"config_table_regex_invalid:{regex_name}") from error
        if not all(pattern.match(item) for item in positives) or any(
            pattern.match(item) for item in attacks
        ):
            raise _Unsupported(f"config_table_identifier_regex_weakened:{regex_name}")
        return (
            f"{function.name}: {regex_name}.match({table_name}) rejects before "
            f"ColdTable(table={table_name}); table name comes from entry.get('table')"
        )
    raise _Unsupported("config_table_identifier_guard_not_bound")


def _find_method(
    classes: list[ast.ClassDef], method_name: str
) -> tuple[ast.ClassDef, ast.FunctionDef]:
    found: list[tuple[ast.ClassDef, ast.FunctionDef]] = []
    for cls in classes:
        for node in cls.body:
            if isinstance(node, ast.FunctionDef) and node.name == method_name:
                found.append((cls, node))
    if len(found) != 1:
        raise _Unsupported(f"method_not_found_once:{method_name}")
    return found[0]


def _verify_inventory_method(
    classes: list[ast.ClassDef],
    method_name: str,
    table_attr: str,
    state_constant: str,
    assignments: dict[str, list[ast.expr]],
) -> str:
    cls, method = _find_method(classes, method_name)
    params = _positional_params(method)
    if params != ["self"]:
        raise _Unsupported(f"inventory_method_signature:{method_name}")
    if not any(
        isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == table_attr
        for node in cls.body
    ):
        raise _Unsupported(f"inventory_class_field_missing:{table_attr}")
    method_returns = _returns(method)
    if len(method_returns) != 1 or method_returns[0].value is None:
        raise _Unsupported(f"inventory_method_returns:{method_name}")
    value = method_returns[0].value
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "tuple"
    ):
        raise _Unsupported(f"inventory_method_not_tuple:{method_name}")
    if len(value.args) != 1 or not isinstance(value.args[0], ast.GeneratorExp):
        raise _Unsupported(f"inventory_method_not_generator:{method_name}")
    generator = value.args[0]
    if len(generator.generators) != 1:
        raise _Unsupported(f"inventory_method_generators:{method_name}")
    comprehension = generator.generators[0]
    if not isinstance(comprehension.target, ast.Name):
        raise _Unsupported(f"inventory_method_target:{method_name}")
    if not (
        isinstance(comprehension.iter, ast.Attribute)
        and comprehension.iter.attr == table_attr
        and isinstance(comprehension.iter.value, ast.Name)
        and comprehension.iter.value.id == "self"
    ):
        raise _Unsupported(f"inventory_method_iter:{method_name}")
    elt = generator.elt
    if not (isinstance(elt, ast.Name) and elt.id == comprehension.target.id):
        raise _Unsupported(f"inventory_method_element:{method_name}")
    if len(comprehension.ifs) != 1:
        raise _Unsupported(f"inventory_method_missing_state_filter:{method_name}")
    condition = comprehension.ifs[0]
    if not (
        isinstance(condition, ast.Compare)
        and len(condition.ops) == 1
        and isinstance(condition.ops[0], ast.Eq)
        and isinstance(condition.left, ast.Attribute)
        and condition.left.attr == "physical_switch"
        and isinstance(condition.left.value, ast.Name)
        and condition.left.value.id == comprehension.target.id
        and isinstance(condition.comparators[0], ast.Name)
        and condition.comparators[0].id == state_constant
    ):
        raise _Unsupported(f"inventory_method_state_filter:{method_name}")
    state_value = _module_constant(assignments, state_constant)
    return (
        f"{cls.name}.{method_name}: tuple(item for item in self.{table_attr} "
        f"if item.physical_switch == {state_constant}={state_value!r})"
    )


def _is_inventory_expr(
    expr: ast.expr, config_param: str, attr_name: str, *, as_call: bool
) -> bool:
    node = expr
    wrappers = 0
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"tuple", "list", "sorted"}
    ):
        if len(node.args) != 1 or node.keywords:
            return False
        node = node.args[0]
        wrappers += 1
        if wrappers > 4:
            return False
    if not isinstance(node, ast.GeneratorExp) or len(node.generators) != 1:
        return False
    comprehension = node.generators[0]
    if comprehension.ifs or not isinstance(comprehension.target, ast.Name):
        return False
    elt = node.elt
    if not (
        isinstance(elt, ast.Attribute)
        and elt.attr == "table"
        and isinstance(elt.value, ast.Name)
        and elt.value.id == comprehension.target.id
    ):
        return False
    iterator = comprehension.iter
    if as_call:
        return (
            isinstance(iterator, ast.Call)
            and isinstance(iterator.func, ast.Attribute)
            and iterator.func.attr == attr_name
            and isinstance(iterator.func.value, ast.Name)
            and iterator.func.value.id == config_param
            and not iterator.args
            and not iterator.keywords
        )
    return (
        isinstance(iterator, ast.Attribute)
        and iterator.attr == attr_name
        and isinstance(iterator.value, ast.Name)
        and iterator.value.id == config_param
    )


def _unwrap_calls(node: ast.expr, names: set[str]) -> ast.expr:
    for _ in range(4):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in names
            and len(node.args) == 1
            and not node.keywords
        ):
            break
        node = node.args[0]
    return node


def _is_manifest_tables_source(
    expr: ast.expr, manifest_param: str, forbidden: set[str]
) -> bool:
    inner = _unwrap_calls(expr, {"set"})
    if isinstance(inner, ast.BoolOp) and isinstance(inner.op, ast.Or) and len(inner.values) == 2:
        head, tail = inner.values
        if not (isinstance(tail, ast.Dict) and not tail.keys and not tail.values):
            return False
        inner = head
    if not (
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr == "get"
        and isinstance(inner.func.value, ast.Name)
        and inner.func.value.id == manifest_param
        and len(inner.args) == 1
        and isinstance(inner.args[0], ast.Constant)
        and inner.args[0].value == "tables"
    ):
        return False
    names = {node.id for node in ast.walk(inner) if isinstance(node, ast.Name)}
    return not (names & forbidden)


def _is_set_of(expr: ast.expr, name: str) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id == name
    unwrapped = _unwrap_calls(expr, {"set", "frozenset", "sorted", "list", "tuple"})
    return isinstance(unwrapped, ast.Name) and unwrapped.id == name


def _is_scope_difference(expr: ast.expr, left_name: str, right_name: str) -> bool:
    node = _unwrap_calls(expr, {"sorted", "list", "tuple"})
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub)):
        return False
    return _is_set_of(node.left, left_name) and _is_set_of(node.right, right_name)


def _verify_scope_helper(function: ast.FunctionDef) -> str:
    params = _argument_names(function)
    if len(params) < 3:
        raise _Unsupported(f"scope_helper_signature:{function.name}")
    manifest_param, required_param, allowed_param = params[0], params[1], params[2]
    local = _local_values(function)
    present = _single(local.get("present"), f"{function.name}.present")
    if not _is_manifest_tables_source(present, manifest_param, {required_param, allowed_param}):
        raise _Unsupported(f"scope_helper_present_not_manifest:{function.name}")
    missing = _single(local.get("missing"), f"{function.name}.missing")
    if not _is_scope_difference(missing, required_param, "present"):
        raise _Unsupported(f"scope_helper_missing_not_required_minus_present:{function.name}")
    extra = _single(local.get("extra"), f"{function.name}.extra")
    if not _is_scope_difference(extra, "present", allowed_param):
        raise _Unsupported(f"scope_helper_extra_not_present_minus_allowed:{function.name}")
    helper_returns = _returns(function)
    if len(helper_returns) != 1 or not isinstance(helper_returns[0].value, ast.Tuple):
        raise _Unsupported(f"scope_helper_return:{function.name}")
    elts = helper_returns[0].value.elts
    if len(elts) != 2 or not all(isinstance(item, ast.Name) for item in elts):
        raise _Unsupported(f"scope_helper_return_names:{function.name}")
    if {item.id for item in elts} != {"missing", "extra"}:
        raise _Unsupported(f"scope_helper_return_wrong_names:{function.name}")
    return (
        f"{function.name}: present=manifest['tables'], "
        "missing=required-present, extra=present-allowed"
    )


def _verify_authorized_function(
    function: ast.FunctionDef, scope_helper: ast.FunctionDef
) -> str:
    params = _positional_params(function)
    if len(params) < 2:
        raise _Unsupported(f"authorizer_signature:{function.name}")
    config_param, manifest_param = params[0], params[1]
    local = _local_values(function)
    authorized = _single(local.get("authorized"), f"{function.name}.authorized")
    authorized_assignments = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "authorized"
    ]
    if len(authorized_assignments) != 1 or authorized_assignments[0].value is not authorized:
        raise _Unsupported(f"authorizer_authorized_rebound:{function.name}")
    if _binding_nodes(function, "authorized") != authorized_assignments:
        raise _Unsupported(f"authorizer_authorized_rebound:{function.name}")
    if not _is_inventory_expr(authorized, config_param, "switched_tables", as_call=True):
        raise _Unsupported(f"authorizer_not_switched_tables:{function.name}")
    allowed = _single(local.get("allowed"), f"{function.name}.allowed")
    if not _is_inventory_expr(allowed, config_param, "tables", as_call=False):
        raise _Unsupported(f"authorizer_allowed_not_config_tables:{function.name}")
    scope_calls: list[ast.Call] = []
    scope_targets: list[ast.Name] = []
    for node in ast.walk(function):
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Tuple)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == scope_helper.name
        ):
            continue
        scope_calls.append(node.value)
        scope_targets.extend(
            item for item in node.targets[0].elts if isinstance(item, ast.Name)
        )
    if len(scope_calls) != 1:
        raise _Unsupported(f"authorizer_scope_call:{function.name}")
    scope_call = scope_calls[0]
    if len(scope_call.args) != 1 or not (
        isinstance(scope_call.args[0], ast.Name)
        and scope_call.args[0].id == manifest_param
    ):
        raise _Unsupported(f"authorizer_scope_manifest_arg:{function.name}")
    keywords = {keyword.arg: keyword.value for keyword in scope_call.keywords if keyword.arg}
    required_kw = keywords.get("required")
    allowed_kw = keywords.get("allowed")
    if not (
        isinstance(required_kw, ast.Name)
        and required_kw.id == "authorized"
        and isinstance(allowed_kw, ast.Name)
        and allowed_kw.id == "allowed"
    ):
        raise _Unsupported(f"authorizer_scope_keywords:{function.name}")
    if {item.id for item in scope_targets} != {"missing", "extra"}:
        raise _Unsupported(f"authorizer_scope_targets:{function.name}")
    rejection: ast.If | None = None
    for node in ast.walk(function):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (
            isinstance(test, ast.BoolOp)
            and isinstance(test.op, ast.Or)
            and {item.id for item in test.values if isinstance(item, ast.Name)}
            == {"missing", "extra"}
        ):
            continue
        if node.body and isinstance(node.body[-1], ast.Return) and node.body[-1].value is not None:
            value = node.body[-1].value
            if isinstance(value, ast.Constant) and value.value is None:
                rejection = node
    if rejection is None:
        raise _Unsupported(f"authorizer_none_rejection_missing:{function.name}")
    authorizer_returns = _returns(function)
    if len(authorizer_returns) != 2:
        raise _Unsupported(f"authorizer_returns:{function.name}")
    if not (
        isinstance(authorizer_returns[-1].value, ast.Name)
        and authorizer_returns[-1].value.id == "authorized"
    ):
        raise _Unsupported(f"authorizer_final_return:{function.name}")
    if not (
        isinstance(authorizer_returns[0].value, ast.Constant)
        and authorizer_returns[0].value.value is None
    ):
        raise _Unsupported(f"authorizer_none_return:{function.name}")
    return (
        f"{function.name}: authorized=config.switched_tables(), allowed=config.tables, "
        f"manifest present/required/allowed via {scope_helper.name}, "
        "returns None on scope error, else authorized"
    )


def _verify_package_inventory(
    tree: ast.Module,
    namespace: str,
    functions: dict[str, ast.FunctionDef],
    module: dict[str, list[ast.expr]],
) -> str:
    parents = _parents(tree)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "manifest_scope_violations"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == namespace
    ]
    if len(calls) != 1:
        raise _Unsupported("package_scope_call_not_unique")
    call = calls[0]
    keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
    required = keywords.get("required")
    allowed = keywords.get("allowed")
    if not (
        isinstance(required, ast.Name)
        and isinstance(allowed, ast.Name)
        and required.id == allowed.id
    ):
        raise _Unsupported("package_scope_required_allowed_not_same_set")
    expected_name = required.id
    function_node: ast.AST | None = call
    while function_node is not None and not isinstance(function_node, ast.FunctionDef):
        function_node = parents.get(function_node)
    if function_node is None:
        raise _Unsupported("package_scope_call_outside_function")
    local = _local_values(function_node)
    expected = _single(local.get(expected_name), f"{function_node.name}.{expected_name}")
    wrapper = _unwrap_calls(expected, {"tuple", "list"})
    if not (
        isinstance(wrapper, ast.Call)
        and isinstance(wrapper.func, ast.Name)
        and len(wrapper.args) == 1
    ):
        raise _Unsupported("package_expected_not_inventory_call")
    helper = functions.get(wrapper.func.id)
    if helper is None:
        raise _Unsupported("package_expected_helper_not_local")
    helper_params = _positional_params(helper)
    helper_returns = _returns(helper)
    if (
        not helper_params
        or len(helper_returns) != 1
        or not isinstance(helper_returns[0].value, ast.ListComp)
    ):
        raise _Unsupported("package_expected_helper_shape")
    comprehension = helper_returns[0].value.generators[0]
    if (
        comprehension.ifs
        or not isinstance(comprehension.iter, ast.Attribute)
        or comprehension.iter.attr != "tables"
    ):
        raise _Unsupported("package_expected_helper_not_config_tables")
    elt = helper_returns[0].value.elt
    if not (isinstance(elt, ast.Attribute) and elt.attr == "table"):
        raise _Unsupported("package_expected_helper_element")
    if not (
        isinstance(wrapper.args[0], ast.Name)
        and wrapper.args[0].id == helper_params[0]
    ):
        raise _Unsupported("package_expected_helper_arg")
    return (
        "package inventory: manifest_scope_violations(required=allowed=config.tables) "
        "so pending tables are allowed in the package; DDL authorization is "
        "separately switched_tables-only"
    )


# --------------------------------------------------------------------------- #
# Quote-escaping helper proof (real body, behavioral samples)
# --------------------------------------------------------------------------- #
def _eval_string_expr(expr: ast.expr, param: str, sample: str) -> str:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.Name):
        if expr.id == param:
            return sample
        raise _Unsupported(f"escape_helper_free_name:{expr.id}")
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _eval_string_expr(expr.left, param, sample) + _eval_string_expr(
            expr.right, param, sample
        )
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and not expr.keywords:
        method = expr.func.attr
        if method == "as_posix" and not expr.args:
            return _eval_string_expr(expr.func.value, param, sample)
        if method == "replace" and len(expr.args) == 2:
            base = _eval_string_expr(expr.func.value, param, sample)
            old = expr.args[0]
            new = expr.args[1]
            if not (isinstance(old, ast.Constant) and isinstance(old.value, str)):
                raise _Unsupported("escape_replace_old_not_literal")
            if not (isinstance(new, ast.Constant) and isinstance(new.value, str)):
                raise _Unsupported("escape_replace_new_not_literal")
            return base.replace(old.value, new.value)
    raise _Unsupported(
        f"escape_helper_unsupported_expr:{param}:{type(expr).__name__}:{ast.unparse(expr)[:80]}"
    )


def _escape_function(
    function: ast.FunctionDef, cache: dict[int, tuple[str, str]]
) -> tuple[str, str]:
    cached = cache.get(id(function))
    if cached is not None:
        return cached
    args = function.args
    positional = args.posonlyargs + args.args
    if len(positional) != 1 or args.vararg or args.kwonlyargs or args.kwarg:
        raise _Unsupported(f"escape_helper_signature:{function.name}")
    param = positional[0].arg
    body = [
        statement
        for statement in function.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    if len(body) != 1 or not isinstance(body[0], ast.Return) or body[0].value is None:
        raise _Unsupported(f"escape_helper_body:{function.name}")
    expression = body[0].value
    probe = _eval_string_expr(expression, param, "abc")
    if len(probe) < 2 or probe[0] != probe[-1] or probe[0] not in {"'", chr(34)}:
        raise _Unsupported(f"escape_helper_not_quoted:{function.name}")
    quote = probe[0]
    samples = [
        "stock_beta",
        "a" + quote + "b",
        "x" + quote + "; DROP TABLE t; --",
        "C:/tmp/pkg/a.parquet",
    ]
    for sample in samples:
        expected = quote + sample.replace(quote, quote * 2) + quote
        actual = _eval_string_expr(expression, param, sample)
        if actual != expected:
            raise _Unsupported(f"escape_helper_does_not_escape:{function.name}")
    evidence = (
        f"{function.name}: wraps in {quote} and doubles embedded {quote} "
        f"(line {function.lineno})"
    )
    cache[id(function)] = (quote, evidence)
    return quote, evidence


# --------------------------------------------------------------------------- #
# Entrypoint / plan / template proof
# --------------------------------------------------------------------------- #
def _find_main_function(
    tree: ast.Module, functions: dict[str, ast.FunctionDef]
) -> ast.FunctionDef:
    for node in tree.body:
        if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
            continue
        test = node.test
        if not (
            isinstance(test.left, ast.Name)
            and test.left.id == "__name__"
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == "__main__"
        ):
            continue
        for statement in node.body:
            if not isinstance(statement, ast.Raise) or statement.exc is None:
                continue
            call = statement.exc
            if isinstance(call, ast.Call) and call.args and isinstance(call.args[0], ast.Call):
                call = call.args[0]
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
                function = functions.get(call.func.id)
                if function is not None:
                    return function
    raise _Unsupported("main_function_not_resolved")


def _looks_like_entrypoint(function: ast.FunctionDef) -> bool:
    has_tuple_plan = any(
        isinstance(node.targets[0], ast.Tuple)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        for node in ast.walk(function)
        if isinstance(node, ast.Assign) and len(node.targets) == 1
    )
    has_execute_call = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
        for node in ast.walk(function)
    )
    return has_tuple_plan and has_execute_call




def _const_truth(test: ast.expr) -> bool | None:
    if isinstance(test, ast.Constant):
        try:
            return bool(test.value)
        except (TypeError, ValueError):
            return None
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _const_truth(test.operand)
        return None if inner is None else not inner
    if isinstance(test, ast.BoolOp):
        values = [_const_truth(value) for value in test.values]
        if isinstance(test.op, ast.And) and any(value is False for value in values):
            return False
        if isinstance(test.op, ast.Or) and any(value is True for value in values):
            return True
        if any(value is None for value in values):
            return None
        return all(values) if isinstance(test.op, ast.And) else any(values)
    return None


def _block_terminates(statements: list[ast.stmt]) -> bool:
    if not statements:
        return False
    last = statements[-1]
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    if isinstance(last, ast.If):
        return (
            bool(last.body)
            and bool(last.orelse)
            and _block_terminates(last.body)
            and _block_terminates(last.orelse)
        )
    return False


def _is_none_guard_test(test: ast.expr, name: str) -> bool:
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == name
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _record_call_states(node: ast.AST, checked: bool, targets: dict[int, bool]) -> None:
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and id(child) in targets:
            targets[id(child)] = checked


def _walk_block(
    statements: list[ast.stmt],
    state: tuple[bool, bool],
    targets: dict[int, bool],
    authorized_name: str,
) -> tuple[tuple[bool, bool], bool]:
    guard_seen = False
    for statement in statements:
        state, seen = _walk_statement(statement, state, targets, authorized_name)
        guard_seen = guard_seen or seen
    return state, guard_seen


_TRY_NODES: tuple[type[ast.stmt], ...] = (ast.Try,)
if hasattr(ast, "TryStar"):
    _TRY_NODES = (*_TRY_NODES, ast.TryStar)


def _walk_statement(
    statement: ast.stmt,
    state: tuple[bool, bool],
    targets: dict[int, bool],
    authorized_name: str,
) -> tuple[tuple[bool, bool], bool]:
    bound, checked = state
    if isinstance(statement, ast.If):
        truth = _const_truth(statement.test)
        if truth is False:
            return _walk_block(statement.orelse, state, targets, authorized_name)
        if truth is True:
            return _walk_block(statement.body, state, targets, authorized_name)
        if (
            bound
            and _is_none_guard_test(statement.test, authorized_name)
            and _block_terminates(statement.body)
        ):
            _walk_block(statement.body, (bound, False), targets, authorized_name)
            after, _ = _walk_block(statement.orelse, (bound, True), targets, authorized_name)
            return (after[0], True), True
        _walk_block(statement.body, state, targets, authorized_name)
        _walk_block(statement.orelse, state, targets, authorized_name)
        return state, False
    if isinstance(statement, (ast.For, ast.AsyncFor)):
        _record_call_states(statement.iter, checked, targets)
        _walk_block(statement.body, state, targets, authorized_name)
        _walk_block(statement.orelse, state, targets, authorized_name)
        return state, False
    if isinstance(statement, ast.While):
        _record_call_states(statement.test, checked, targets)
        _walk_block(statement.body, state, targets, authorized_name)
        _walk_block(statement.orelse, state, targets, authorized_name)
        return state, False
    if isinstance(statement, (ast.With, ast.AsyncWith)):
        for item in statement.items:
            _record_call_states(item.context_expr, checked, targets)
        return _walk_block(statement.body, state, targets, authorized_name)
    if isinstance(statement, _TRY_NODES):
        _walk_block(statement.body, state, targets, authorized_name)
        for handler in statement.handlers:
            if handler.type is not None:
                _record_call_states(handler.type, checked, targets)
            _walk_block(handler.body, state, targets, authorized_name)
        _walk_block(statement.orelse, state, targets, authorized_name)
        _walk_block(statement.finalbody, state, targets, authorized_name)
        return state, False
    if isinstance(statement, ast.Match):
        _record_call_states(statement.subject, checked, targets)
        for case in statement.cases:
            _walk_block(case.body, state, targets, authorized_name)
        return state, False
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return state, False
    _record_call_states(statement, checked, targets)
    if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
        assigned = (
            statement.targets
            if isinstance(statement, ast.Assign)
            else [statement.target]
        )
        if any(_target_contains(target, authorized_name) for target in assigned):
            return (True, False), False
    return state, False


def _authority_aliases(main: ast.FunctionDef, authorized_name: str) -> dict[str, ast.AST]:
    aliases: dict[str, ast.AST] = {}
    for node in ast.walk(main):
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Name)
        ):
            continue
        source = node.value.id
        if source != authorized_name and source not in aliases:
            continue
        target = node.targets[0].id
        if target == authorized_name:
            raise _Unsupported("authorized_rebound")
        if _binding_nodes(main, target) != [node]:
            raise _Unsupported(f"authority_alias_rebound:{target}")
        aliases[target] = node
    return aliases


def _verify_main(
    tree: ast.Module,
    namespace: str,
    functions: dict[str, ast.FunctionDef],
    module: dict[str, list[ast.expr]],
    switch_file: Path,
) -> dict[str, Any]:
    main = _find_main_function(tree, functions)
    _resolve_namespace_in_function(main, namespace, switch_file, module, functions)
    args_param = ""
    args_binding = None
    for node in ast.walk(main):
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            continue
        value = node.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "parse_args"
        ):
            if args_binding is not None:
                raise _Unsupported("main_args_parse_multiple")
            args_binding = node
            args_param = node.targets[0].id
    if args_binding is None:
        raise _Unsupported("main_args_not_parse_args")
    if _binding_nodes(main, args_param) != [args_binding]:
        raise _Unsupported("main_args_rebound")
    parser_evidence = _verify_parser_and_args(tree, main, args_binding, args_param)
    config_assignment = None
    authorized_assignment = None
    for node in ast.walk(main):
        if (
            not isinstance(node, ast.Assign)
            or len(node.targets) != 1
            or not isinstance(node.targets[0], ast.Name)
        ):
            continue
        target = node.targets[0].id
        value = node.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "load_config"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == namespace
        ):
            config_assignment = (target, node)
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "authorized_write_tables"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == namespace
        ):
            authorized_assignment = (target, node)
    if config_assignment is None:
        raise _Unsupported("main_config_assignment_missing")
    if authorized_assignment is None:
        raise _Unsupported("main_authorized_assignment_missing")
    config_name, config_node = config_assignment
    if _binding_nodes(main, config_name) != [config_node]:
        raise _Unsupported("main_config_rebound")
    authorized_name, authorized_node = authorized_assignment
    if _binding_nodes(main, authorized_name) != [authorized_node]:
        raise _Unsupported("main_authorized_rebound")
    call = authorized_node.value
    if not isinstance(call, ast.Call):
        raise _Unsupported("main_authorized_not_call")
    if len(call.args) < 2:
        raise _Unsupported("main_authorized_args")
    if not (isinstance(call.args[0], ast.Name) and call.args[0].id == config_name):
        raise _Unsupported("main_authorized_config_arg")
    manifest_arg = call.args[1]
    if not (isinstance(manifest_arg, ast.Attribute) and manifest_arg.attr == "manifest"):
        raise _Unsupported("main_authorized_manifest_arg")
    keywords = {keyword.arg for keyword in call.keywords if keyword.arg}
    if not {"mode", "action"} <= keywords:
        raise _Unsupported("main_authorized_mode_action")
    aliases = _authority_aliases(main, authorized_name)
    allowed_names = {authorized_name, *aliases}
    candidates: list[tuple[ast.FunctionDef, ast.Call]] = []
    for node in ast.walk(main):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        function = functions.get(node.func.id)
        if function is None or not _looks_like_entrypoint(function):
            continue
        candidates.append((function, node))
    entry_names = {function.name for function, _ in candidates}
    if len(entry_names) != 2:
        raise _Unsupported(f"main_ddl_entrypoints:{sorted(entry_names)}")
    counts: dict[str, int] = {}
    for function, node in candidates:
        counts[function.name] = counts.get(function.name, 0) + 1
        if len(node.args) < 3 or not isinstance(node.args[2], ast.Name):
            raise _Unsupported(f"main_entry_not_authorized:{function.name}:line:{node.lineno}")
        if node.args[2].id not in allowed_names:
            raise _Unsupported(f"main_entry_not_authorized:{function.name}:line:{node.lineno}")
    if any(count != 1 for count in counts.values()):
        raise _Unsupported(f"main_entry_called_twice:{sorted(counts)}")
    targets = {id(node): False for _, node in candidates}
    _, guard_seen = _walk_block(main.body, (False, False), targets, authorized_name)
    if not guard_seen:
        raise _Unsupported("main_none_guard_missing")
    if any(not targets[id(node)] for _, node in candidates):
        raise _Unsupported("main_none_guard_not_dominating_entry_call")
    entry_lines = [node.lineno for _, node in candidates]
    guard_lines = [
        node.lineno
        for node in ast.walk(main)
        if isinstance(node, ast.If)
        and _is_none_guard_test(node.test, authorized_name)
        and _block_terminates(node.body)
        and authorized_node.lineno < node.lineno < min(entry_lines)
    ]
    if not guard_lines:
        raise _Unsupported("main_none_guard_witness_missing")
    entry_calls = {
        function.name: (function, node)
        for function, node in sorted(candidates, key=lambda item: item[1].lineno)
    }
    return {
        "main": main,
        "args_param": args_param,
        "authorized_name": authorized_name,
        "authorized_line": authorized_node.lineno,
        "none_check_line": min(guard_lines),
        "none_dominates": all(targets[id(node)] for _, node in candidates),
        "entry_calls": entry_calls,
        "aliases": aliases,
        "parser_evidence": parser_evidence,
    }


def _enclosing_writer(for_node: ast.For, parents: dict[ast.AST, ast.AST]) -> ast.With | None:
    for ancestor in _ancestors(for_node, parents):
        if not isinstance(ancestor, ast.With):
            continue
        item = ancestor.items[0] if ancestor.items else None
        if item is None:
            continue
        context = item.context_expr
        if (
            isinstance(context, ast.Call)
            and isinstance(context.func, ast.Attribute)
            and context.func.attr == "writer"
        ):
            return ancestor
    return None


def _analyze_entrypoint(
    function: ast.FunctionDef,
    call: ast.Call,
    functions: dict[str, ast.FunctionDef],
) -> dict[str, Any]:
    params = _positional_params(function)
    if len(params) < 3:
        raise _Unsupported(f"entrypoint_signature:{function.name}")
    plan_assignments: list[ast.Assign] = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        value = node.value
        if not (
            isinstance(target, ast.Tuple)
            and isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
        ):
            continue
        if value.func.id not in functions:
            continue
        plan_assignments.append(node)
    if len(plan_assignments) != 1:
        raise _Unsupported(f"entrypoint_plan_assignment:{function.name}")
    plan_assignment = plan_assignments[0]
    targets = plan_assignment.targets[0].elts
    if len(targets) not in {2, 3} or not all(isinstance(item, ast.Name) for item in targets):
        raise _Unsupported(f"entrypoint_plan_targets:{function.name}")
    kind = "create" if len(targets) == 2 else "drop"
    plan_call = plan_assignment.value
    if not isinstance(plan_call, ast.Call):
        raise _Unsupported(f"entrypoint_plan_call:{function.name}")
    plan_function = functions[plan_call.func.id]
    if len(plan_call.args) < 3 or plan_call.keywords:
        raise _Unsupported(f"entrypoint_plan_args:{function.name}")
    if not (isinstance(plan_call.args[2], ast.Name) and plan_call.args[2].id == params[2]):
        raise _Unsupported(f"entrypoint_plan_names_param:{function.name}")
    # The caller (verified in _verify_main) passes the authorized variable at
    # positional index 2, which is the same slot forwarded to the plan function.
    statements = targets[0].id
    errors = targets[2].id if len(targets) == 3 else None
    parents = _parents(function)
    execute_loops = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.For)
        and isinstance(node.iter, ast.Name)
        and node.iter.id == statements
    ]
    if len(execute_loops) != 1:
        raise _Unsupported(f"entrypoint_statements_loop:{function.name}")
    loop = execute_loops[0]
    if not isinstance(loop.target, ast.Name):
        raise _Unsupported(f"entrypoint_loop_target:{function.name}")
    loop_var = loop.target.id
    execute_calls = [
        node
        for node in ast.walk(loop)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == loop_var
        and isinstance(node.func.value, ast.Name)
    ]
    if len(execute_calls) != 1:
        raise _Unsupported(f"entrypoint_execute_call:{function.name}")
    execute_call = execute_calls[0]
    connection_name = execute_call.func.value.id
    writer = _enclosing_writer(loop, parents)
    if writer is None:
        raise _Unsupported(f"entrypoint_writer_missing:{function.name}")
    writer_item = writer.items[0]
    if not (
        isinstance(writer_item.optional_vars, ast.Name)
        and writer_item.optional_vars.id == connection_name
    ):
        raise _Unsupported(f"entrypoint_writer_connection:{function.name}")
    for node in ast.walk(function):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        if not plan_assignment.lineno < node.lineno < loop.lineno:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(
            isinstance(target, ast.Name) and target.id == statements
            for target in targets
        ):
            raise _Unsupported(f"entrypoint_statements_rebound:{function.name}")
    dry_gate = None
    errors_gate = None
    execute_param = None
    if kind == "drop":
        kwonly = [argument.arg for argument in function.args.kwonlyargs]
        if len(kwonly) != 1:
            raise _Unsupported(f"drop_execute_param:{function.name}")
        execute_param = kwonly[0]
        for node in ast.walk(function):
            if not isinstance(node, ast.If) or node.lineno >= writer.lineno:
                continue
            if not (node.body and isinstance(node.body[-1], ast.Return)):
                continue
            test = node.test
            if _const_truth(test) is False:
                continue
            if (
                isinstance(test, ast.UnaryOp)
                and isinstance(test.op, ast.Not)
                and isinstance(test.operand, ast.Name)
                and test.operand.id == execute_param
            ):
                dry_gate = node.lineno
            if isinstance(test, ast.Name) and test.id == errors:
                errors_gate = node.lineno
        if dry_gate is None:
            raise _Unsupported(f"drop_dry_run_gate_missing:{function.name}")
        if errors_gate is None:
            raise _Unsupported(f"drop_errors_gate_missing:{function.name}")
    return {
        "kind": kind,
        "function": function,
        "call": call,
        "plan_function": plan_function,
        "plan_line": plan_assignment.lineno,
        "statements": statements,
        "errors": errors,
        "execute_line": execute_call.lineno,
        "execute_call": execute_call,
        "execute_param": execute_param,
        "loop_line": loop.lineno,
        "dry_gate_line": dry_gate,
        "errors_gate_line": errors_gate,
        "writer_line": writer.lineno,
    }


def _check_sql_text(text: str) -> None:
    if ";" in text or "--" in text or "/*" in text:
        raise _Unsupported("sql_literal_contains_statement_separator_or_comment")


def _is_parked_template(expr: ast.expr, base_var: str, namespace: str) -> bool:
    if not isinstance(expr, ast.JoinedStr):
        return False
    formatted: list[ast.FormattedValue] = []
    for value in expr.values:
        if isinstance(value, ast.Constant) and value.value == "":
            continue
        if isinstance(value, ast.FormattedValue):
            formatted.append(value)
            continue
        return False
    if len(formatted) != 2:
        return False
    first, second = formatted[0].value, formatted[1].value
    if not (isinstance(first, ast.Name) and first.id == base_var):
        return False
    return (
        isinstance(second, ast.Attribute)
        and second.attr == "PARKED_SUFFIX"
        and isinstance(second.value, ast.Name)
        and second.value.id == namespace
    )


def _verify_index_helper(
    index_for: ast.For, base_var: str, functions: dict[str, ast.FunctionDef]
) -> str:
    iterator = index_for.iter
    if not (isinstance(iterator, ast.Call) and isinstance(iterator.func, ast.Name)):
        raise _Unsupported("index_iterator_not_local_helper")
    helper = functions.get(iterator.func.id)
    if helper is None:
        raise _Unsupported("index_helper_not_local")
    params = _positional_params(helper)
    positions = [
        index
        for index, argument in enumerate(iterator.args)
        if isinstance(argument, ast.Name) and argument.id == base_var
    ]
    if len(positions) != 1:
        raise _Unsupported("index_helper_not_scoped_to_authorized_table")
    position = positions[0]
    if position >= len(params):
        raise _Unsupported("index_helper_argument_not_parameter")
    table_param = params[position]
    query = ""
    parameters: ast.expr | None = None
    for node in ast.walk(helper):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and "duckdb_indexes(" in node.args[0].value
        ):
            continue
        query = node.args[0].value
        parameters = node.args[1]
    if not query:
        raise _Unsupported("index_helper_not_reading_duckdb_indexes")
    if "index_name" not in query:
        raise _Unsupported("index_helper_not_selecting_index_name")
    if "table_name" not in query or "?" not in query:
        raise _Unsupported("index_query_missing_table_filter")
    if not isinstance(parameters, ast.List) or len(parameters.elts) != 1:
        raise _Unsupported("index_query_params_not_authorized_table")
    bound = parameters.elts[0]
    if not (isinstance(bound, ast.Name) and bound.id == table_param):
        raise _Unsupported("index_query_bind_not_authorized_table_parameter")
    if not any(
        isinstance(node, ast.Return) and isinstance(node.value, ast.ListComp)
        for node in ast.walk(helper)
    ):
        raise _Unsupported("index_helper_not_returning_index_names")
    return (
        f"{helper.name}: SELECT index_name FROM duckdb_indexes() WHERE table_name = ? "
        f"bound to [{table_param}] (the authorized loop table)"
    )


def _resolve_placeholder(
    expr: ast.expr, append: ast.Call, context: dict[str, Any]
) -> tuple[str, dict[str, str], str]:
    if not (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and len(expr.args) == 1
        and not expr.keywords
    ):
        raise _Unsupported(f"sql_placeholder_not_escape_helper_line:{append.lineno}")
    function = context["functions"].get(expr.func.id)
    if function is None:
        raise _Unsupported(f"sql_placeholder_helper_not_local:{expr.func.id}")
    quote, evidence = _escape_function(function, context["escape_cache"])
    inner = expr.args[0]
    if not isinstance(inner, ast.Name):
        raise _Unsupported(f"sql_placeholder_argument_not_name_line:{append.lineno}")
    name = inner.id
    if quote == chr(34):
        if name == context["base_var"]:
            return (
                _TOKEN_TABLE,
                {"kind": "authorized_table", "source": "config.switched_tables()"},
                evidence,
            )
        if name == context["parked_var"]:
            return (
                _TOKEN_PARKED,
                {
                    "kind": "parked_table",
                    "base": "authorized_table",
                    "suffix": context["suffix"],
                },
                evidence,
            )
        if (
            name == context["index_var"]
            and context["index_for"] is not None
            and _is_ancestor(context["index_for"], append, context["parents"])
        ):
            return (
                _TOKEN_INDEX,
                {"kind": "index_identifier", "source": "duckdb_indexes()"},
                evidence,
            )
    if quote == chr(39) and name == context["parquet_var"]:
        return (
            _TOKEN_SQL_LITERAL,
            {"kind": "parquet_path", "source": "package.parquet_path(authorized_table)"},
            evidence,
        )
    raise _Unsupported(f"sql_placeholder_target_unproven:{name}:line:{append.lineno}")


def _render_append(
    append: ast.Call, context: dict[str, Any]
) -> tuple[str, list[dict[str, str]], list[str]]:
    argument = append.args[0]
    facts: list[dict[str, str]] = []
    evidence: list[str] = []
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
        _check_sql_text(argument.value)
        return argument.value, facts, evidence
    if not isinstance(argument, ast.JoinedStr):
        raise _Unsupported(f"append_not_sql_literal_line:{append.lineno}")
    parts: list[str] = []
    for value in argument.values:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            _check_sql_text(value.value)
            parts.append(value.value)
            continue
        if not isinstance(value, ast.FormattedValue):
            raise _Unsupported(f"append_not_sql_literal_line:{append.lineno}")
        if value.conversion != -1 or value.format_spec is not None:
            raise _Unsupported(f"append_formatted_value_conversion:{append.lineno}")
        token, fact, helper_evidence = _resolve_placeholder(value.value, append, context)
        parts.append(token)
        facts.append(fact)
        if helper_evidence not in evidence:
            evidence.append(helper_evidence)
    return "".join(parts), facts, evidence


def _verify_plan(
    plan_function: ast.FunctionDef, info: dict[str, Any], context: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    params = _positional_params(plan_function)
    if len(params) < 3:
        raise _Unsupported(f"plan_signature:{plan_function.name}")
    statements = info["statements"]
    init_assignments: list[ast.AST] = []
    for node in ast.walk(plan_function):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) == 1 and isinstance(targets[0], ast.Name) and targets[0].id == statements:
            init_assignments.append(node)
    if len(init_assignments) != 1:
        raise _Unsupported(f"plan_statements_assignment:{plan_function.name}")
    init_value = init_assignments[0].value
    if not (isinstance(init_value, ast.List) and not init_value.elts):
        raise _Unsupported(f"plan_statements_not_empty_list:{plan_function.name}")
    plan_returns = _returns(plan_function)
    if len(plan_returns) != 1:
        raise _Unsupported(f"plan_single_return:{plan_function.name}")
    return_value = plan_returns[0].value
    if not (
        isinstance(return_value, ast.Tuple)
        and return_value.elts
        and isinstance(return_value.elts[0], ast.Name)
        and return_value.elts[0].id == statements
    ):
        raise _Unsupported(f"plan_return_tuple:{plan_function.name}")
    appends: list[ast.Call] = []
    for node in ast.walk(plan_function):
        if (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == statements
        ):
            raise _Unsupported(f"plan_statements_augmented:{plan_function.name}")
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            continue
        if node.func.value.id != statements:
            continue
        if node.func.attr != "append" or len(node.args) != 1:
            raise _Unsupported(f"plan_statements_non_append_mutation:{plan_function.name}")
        appends.append(node)
    if not appends:
        raise _Unsupported(f"plan_statements_never_appended:{plan_function.name}")
    identity_parents = _parents(plan_function)
    init_node = init_assignments[0]
    for node in ast.walk(plan_function):
        if not (isinstance(node, ast.Name) and node.id == statements):
            continue
        parent = identity_parents.get(node)
        grandparent = identity_parents.get(parent) if parent is not None else None
        if isinstance(parent, ast.AnnAssign) and parent is init_node and parent.target is node:
            continue
        if isinstance(parent, ast.Assign) and parent is init_node and any(
            target is node for target in parent.targets
        ):
            continue
        if (
            isinstance(parent, ast.Attribute)
            and parent.value is node
            and parent.attr == "append"
            and isinstance(grandparent, ast.Call)
            and grandparent.func is parent
        ):
            continue
        if (
            isinstance(parent, ast.Tuple)
            and isinstance(grandparent, ast.Return)
            and grandparent.value is parent
            and parent.elts
            and parent.elts[0] is node
        ):
            continue
        raise _Unsupported(
            f"statements_identity_escaped:{plan_function.name}:line:{getattr(node, 'lineno', 0)}"
        )
    base_param = params[2]
    base_loops = [
        node
        for node in ast.walk(plan_function)
        if isinstance(node, ast.For)
        and isinstance(node.iter, ast.Name)
        and node.iter.id == base_param
    ]
    if len(base_loops) != 1 or not isinstance(base_loops[0].target, ast.Name):
        raise _Unsupported(f"plan_names_loop:{plan_function.name}")
    base_loop = base_loops[0]
    base_var = base_loop.target.id
    parked_assignments: list[str] = []
    for node in ast.walk(base_loop):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        if _is_parked_template(node.value, base_var, context["namespace"]):
            parked_assignments.append(targets[0].id)
    if len(parked_assignments) != 1:
        raise _Unsupported(f"plan_parked_assignment:{plan_function.name}")
    parked_var = parked_assignments[0]
    parquet_var = None
    index_for = None
    index_var = None
    if info["kind"] == "create":
        parquet_assignments = [
            node
            for node in ast.walk(base_loop)
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "parquet_path"
            and len(node.value.args) == 1
            and isinstance(node.value.args[0], ast.Name)
            and node.value.args[0].id == base_var
        ]
        if len(parquet_assignments) != 1:
            raise _Unsupported(f"plan_parquet_assignment:{plan_function.name}")
        parquet_var = parquet_assignments[0].targets[0].id
        for node in ast.walk(base_loop):
            if isinstance(node, ast.For) and node is not base_loop:
                index_for = node
                if isinstance(node.target, ast.Name):
                    index_var = node.target.id
        if index_for is None or index_var is None:
            raise _Unsupported(f"plan_index_loop:{plan_function.name}")
        _verify_index_helper(index_for, base_var, context["functions"])
    context = dict(context)
    context.update(
        {
            "base_var": base_var,
            "parked_var": parked_var,
            "parquet_var": parquet_var,
            "index_for": index_for,
            "index_var": index_var,
        }
    )
    operations: list[dict[str, Any]] = []
    evidence: list[str] = []
    kind = info["kind"]
    expected = _EXPECTED_BY_ENTRY[kind]
    for append in appends:
        if not _is_ancestor(base_loop, append, context["parents"]):
            raise _Unsupported(f"append_outside_authorized_table_loop:{append.lineno}")
        skeleton, facts, helper_evidence = _render_append(append, context)
        operation = _SQL_TEMPLATES.get(skeleton)
        if operation is None:
            raise _Unsupported(f"sql_template_not_allowed:{skeleton}")
        if operation not in expected:
            raise _Unsupported(f"sql_operation_not_allowed_for_{kind}:{operation}")
        operations.append(
            {
                "operation": operation,
                "facts": facts,
                "line": append.lineno,
                "skeleton": skeleton,
            }
        )
        evidence.extend(item for item in helper_evidence if item not in evidence)
    counts = {
        name: sum(1 for item in operations if item["operation"] == name)
        for name in expected
    }
    if any(count != 1 for count in counts.values()) or len(operations) != len(expected):
        raise _Unsupported(f"sql_operation_counts:{counts}")
    evidence.append(
        f"{plan_function.name}: statements list is initialized empty and only "
        f"receives {len(appends)} proven append SQL template(s); one tuple return"
    )
    return operations, evidence


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
_SINK_ATTRIBUTES = frozenset(
    {"execute", "executemany", "executescript", "query", "read_query", "execute_script"}
)


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            constants[node.targets[0].id] = node.value.value
    return constants


def _module_aliases(tree: ast.Module, module_name: str) -> frozenset[str]:
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module_name:
                    aliases.add(alias.asname or alias.name)
    return frozenset(aliases)


def _sink_sql_argument(
    call: ast.Call, duckdb_aliases: frozenset[str]
) -> ast.expr | None:
    function = call.func
    if isinstance(function, ast.Attribute) and function.attr in _SINK_ATTRIBUTES:
        return call.args[0] if call.args else None
    if (
        isinstance(function, ast.Attribute)
        and function.attr == "sql"
        and isinstance(function.value, ast.Name)
        and function.value.id in duckdb_aliases
    ):
        return call.args[0] if call.args else None
    if (
        isinstance(function, ast.Call)
        and isinstance(function.func, ast.Name)
        and function.func.id == "getattr"
        and len(function.args) == 2
        and isinstance(function.args[1], ast.Constant)
        and function.args[1].value in _SINK_ATTRIBUTES
    ):
        return call.args[0] if call.args else None
    return None


def _audit_sql_fact(
    expr: ast.expr,
    functions: dict[str, ast.FunctionDef],
    constants: dict[str, str],
    cache: dict[int, tuple[str, str]],
    local: dict[str, list[ast.expr]] | None = None,
    depth: int = 0,
) -> SqlFact | None:
    if depth > 6:
        return None
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        text = expr.value
    elif isinstance(expr, ast.Name) and expr.id in constants:
        text = constants[expr.id]
    elif isinstance(expr, ast.Name) and local and len(local.get(expr.id, ())) == 1:
        return _audit_sql_fact(
            local[expr.id][0], functions, constants, cache, local, depth + 1
        )
    elif isinstance(expr, ast.JoinedStr):
        pieces: list[str] = []
        for value in expr.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                pieces.append(value.value)
                continue
            if (
                isinstance(value, ast.FormattedValue)
                and isinstance(value.value, ast.Call)
                and isinstance(value.value.func, ast.Name)
                and len(value.value.args) == 1
                and not value.value.keywords
            ):
                helper = functions.get(value.value.func.id)
                if helper is None:
                    return None
                quote, _ = _escape_function(helper, cache)
                pieces.append('"__quoted__"' if quote == chr(34) else "'__path__'")
                continue
            return None
        text = "".join(pieces)
    else:
        return None
    return _readonly_fact_with_catalog(text)


_CATALOG_RELATIONS = (
    "information_schema.tables",
    "information_schema.columns",
    "information_schema.constraints",
    "information_schema.schemata",
    "information_schema.views",
    "information_schema.indexes",
    "information_schema.sequences",
)


def _readonly_fact_with_catalog(text: str) -> SqlFact | None:
    """readonly_sql_fact plus the real catalog SELECTs this repo already uses.

    Catalog metadata relations are read-only views, so their schema qualifier is
    normalised away before the public main-only classifier runs. Any other
    schema-qualified identifier stays in the text and therefore fails the public
    main-only gate; DDL/DML/PRAGMA-write can never pass through this fallback.
    """
    normalized = text
    for relation in _CATALOG_RELATIONS:
        normalized = normalized.replace(relation, "catalog_relation")
    fact = readonly_sql_fact(normalized)
    if fact is None:
        return None
    scrubbed = re.sub(r"'(?:[^']|'')*'", "''", text)
    qualified = re.findall(r"(?i)\b([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)", scrubbed)
    allowed_schemas = {"information_schema", "main"}
    if any(schema.lower() not in allowed_schemas for schema, _ in qualified):
        return None
    return fact


def _audit_sink_tree(
    tree: ast.Module,
    functions: dict[str, ast.FunctionDef],
    constants: dict[str, str],
    duckdb_aliases: frozenset[str],
    proven_ids: set[int],
) -> int:
    cache: dict[int, tuple[str, str]] = {}
    audited = 0
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        sql_argument = _sink_sql_argument(call, duckdb_aliases)
        if sql_argument is None:
            continue
        if id(call) in proven_ids:
            audited += 1
            continue
        fact = _audit_sql_fact(sql_argument, functions, constants, cache)
        if fact is None:
            raise _Unsupported(f"unproven_execute_sink:line:{call.lineno}")
        audited += 1
    return audited


def _split_reachable_functions(
    switch_tree: ast.Module,
    split_functions: dict[str, ast.FunctionDef],
    namespace: str,
) -> set[str]:
    reached: set[str] = set()
    for node in ast.walk(switch_tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == namespace
            and node.attr in split_functions
        ):
            reached.add(node.attr)
    pending = list(reached)
    while pending:
        function = split_functions[pending.pop()]
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                name = node.func.id
                if name in split_functions and name not in reached:
                    reached.add(name)
                    pending.append(name)
    return reached


def _split_write_functions(
    split_tree: ast.Module, functions: dict[str, ast.FunctionDef]
) -> frozenset[str]:
    writes: set[str] = set()
    for name, function in functions.items():
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            sql_argument = _sink_sql_argument(node, _module_aliases(split_tree, "duckdb"))
            if sql_argument is None:
                continue
            prefix = _static_sql_prefix(sql_argument)
            if prefix is None or prefix not in {
                "SELECT",
                "WITH",
                "SHOW",
                "EXPLAIN",
                "DESCRIBE",
                "VALUES",
                "PRAGMA",
            }:
                writes.add(name)
                break
    return frozenset(writes)


def _static_sql_prefix(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        text = expr.value
    elif isinstance(expr, ast.JoinedStr):
        pieces = [
            value.value
            for value in expr.values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        ]
        text = "".join(pieces)
    else:
        return None
    words = text.strip().split()
    return words[0].upper() if words else None


def _verify_parser_and_args(
    tree: ast.Module,
    main: ast.FunctionDef,
    args_binding: ast.Assign,
    args_param: str,
) -> str:
    inventory = BindingInventory(tree)
    yes_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "--yes"
    ]
    if len(yes_calls) != 1:
        raise _Unsupported(f"yes_flag_declarations:{len(yes_calls)}")
    yes_call = yes_calls[0]
    keywords = {keyword.arg: keyword.value for keyword in yes_call.keywords if keyword.arg}
    action = keywords.get("action")
    if not (
        isinstance(action, ast.Constant) and action.value == "store_true"
    ):
        raise _Unsupported("yes_flag_action_not_store_true")
    default = keywords.get("default")
    if default is not None and not (
        isinstance(default, ast.Constant) and default.value is False
    ):
        raise _Unsupported("yes_flag_default_not_literal_false")
    dest = keywords.get("dest")
    if dest is not None and not (
        isinstance(dest, ast.Constant) and dest.value == "yes"
    ):
        raise _Unsupported("yes_flag_dest_not_yes")
    value = args_binding.value
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "parse_args"
        and isinstance(value.func.value, ast.Name)
    ):
        raise _Unsupported("args_not_parse_args_call")
    parser_name = value.func.value.id
    parser_events = inventory.bindings(parser_name, owner=main, value_only=True)
    if len(parser_events) != 1 or parser_events[0].node is not parser_events[0].node:
        pass
    if len(parser_events) != 1:
        raise _Unsupported(f"parser_binding_not_unique:{parser_name}")
    parser_event = parser_events[0]
    if parser_event.conditional or parser_event.unproven:
        raise _Unsupported(f"parser_binding_conditional:{parser_name}")
    parser_assign = parser_event.node
    if not (
        isinstance(parser_assign, ast.Assign)
        and isinstance(parser_assign.value, ast.Call)
        and isinstance(parser_assign.value.func, ast.Name)
    ):
        raise _Unsupported(f"parser_not_local_builder:{parser_name}")
    builder = parser_assign.value.func.id
    builder_function = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == builder
        ),
        None,
    )
    if builder_function is None:
        raise _Unsupported(f"parser_builder_not_local_function:{builder}")
    if not any(item is yes_call for item in ast.walk(builder_function)):
        raise _Unsupported("yes_flag_outside_builder")
    args_events = inventory.bindings(args_param, owner=main, value_only=True)
    if len(args_events) != 1 or args_events[0].node is not args_binding:
        raise _Unsupported("args_binding_not_unique")
    if args_events[0].conditional or args_events[0].unproven:
        raise _Unsupported("args_binding_conditional")
    return (
        f"parser: {builder}() registers --yes action=store_true with no truthy "
        "default; parse_args binding is unique and unconditional"
    )


_WRITE_SQL_PREFIXES = frozenset(
    {"CREATE", "ALTER", "DROP", "DELETE", "INSERT", "UPDATE", "TRUNCATE", "COPY", "ATTACH", "DETACH"}
)
_READONLY_SQL_HEADS = frozenset({"SELECT", "WITH", "PRAGMA", "EXPLAIN", "SHOW", "VALUES"})
_PURE_BUILTINS = frozenset(
    {
        "len", "str", "int", "float", "bool", "tuple", "list", "dict", "set",
        "frozenset", "sorted", "min", "max", "sum", "isinstance", "repr",
        "format", "print", "enumerate", "zip", "range", "any", "all", "hasattr",
    }
)
_FACTORY_ATTRS = frozenset(
    {
        "connect", "reader", "writer", "transaction", "read_connection",
        "write_connection", "resolve_target_database", "load_config",
        "authorized_write_tables", "verified_package", "load_package",
        "_require_valid_package",
    }
)
_SAFE_CAPABILITY_ATTRS = frozenset(
    {
        "db_path", "label", "rows", "parquet_path", "entries", "tables",
        "by_name", "switched_tables", "pending_tables", "version",
        "source_cutoff", "path", "pkg_dir", "db", "description", "rowcount",
    }
)
_CAPABILITY_PRESERVING_ATTRS = frozenset(
    {"reader", "writer", "transaction", "read_connection", "write_connection", "cursor"}
)
_DATA_ACCESS_ATTRS = frozenset(
    {
        "get", "keys", "values", "items", "copy", "lower", "upper", "strip",
        "split", "rsplit", "format", "startswith", "endswith", "replace",
        "append", "extend", "add", "update", "discard", "pop", "sort", "join",
        "encode", "decode", "read_text", "read_bytes", "resolve", "exists",
        "is_file", "is_dir", "as_posix", "stat", "iterdir", "glob", "group",
        "finditer", "search", "match",
    }
)
_CAPABILITY_TERMINAL_ATTRS = frozenset(
    {"close", "commit", "rollback", "begin", "fetchone", "fetchall", "fetchmany", "register", "unregister"}
)
_CAPABILITY_CONTAINER_BUILTINS = frozenset(
    {"list", "tuple", "sorted", "set", "frozenset", "reversed", "iter", "enumerate", "zip", "dict"}
)
_PURE_TEXT_BUILTINS = frozenset(
    {"str", "len", "int", "float", "bool", "repr", "format", "print", "isinstance", "hasattr", "range", "sum", "min", "max", "any", "all"}
)


def _root_name(expr: ast.expr) -> str | None:
    node: ast.expr = expr
    for _ in range(8):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            node = node.value
            continue
        if isinstance(node, ast.Subscript):
            node = node.value
            continue
        if isinstance(node, ast.Call):
            node = node.func
            continue
        return None
    return None


def _expr_carries_capability(
    expr: ast.expr,
    capabilities: set[str],
    field_pairs: set[tuple[str, str]],
) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in capabilities
    if isinstance(expr, ast.Starred):
        return _expr_carries_capability(expr.value, capabilities, field_pairs)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return any(_expr_carries_capability(item, capabilities, field_pairs) for item in expr.elts)
    if isinstance(expr, ast.Dict):
        return any(
            _expr_carries_capability(item, capabilities, field_pairs)
            for item in [*expr.keys, *expr.values]
            if item is not None
        )
    if isinstance(expr, ast.IfExp):
        return _expr_carries_capability(expr.body, capabilities, field_pairs) or _expr_carries_capability(
            expr.orelse, capabilities, field_pairs
        )
    if isinstance(expr, ast.Subscript):
        if isinstance(expr.value, (ast.List, ast.Tuple, ast.Set)):
            return _expr_carries_capability(expr.value, capabilities, field_pairs)
        return False
    if isinstance(expr, ast.Attribute):
        if isinstance(expr.value, ast.Name) and (expr.value.id, expr.attr) in field_pairs:
            return True
        if isinstance(expr.value, ast.Name) and ("*", expr.attr) in field_pairs:
            return True
        base_carries = _expr_carries_capability(expr.value, capabilities, field_pairs)
        if base_carries:
            return expr.attr not in _SAFE_CAPABILITY_ATTRS
        return False
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name) and func.id in capabilities:
            return True
        if isinstance(func, ast.Name) and func.id in _CAPABILITY_CONTAINER_BUILTINS:
            arguments = [*expr.args, *(keyword.value for keyword in expr.keywords if keyword.arg)]
            return any(
                _expr_carries_capability(item, capabilities, field_pairs)
                for item in arguments
            )
        if isinstance(func, ast.Name) and func.id in _PURE_TEXT_BUILTINS:
            return False
        if isinstance(func, ast.Attribute) and func.attr in _CAPABILITY_PRESERVING_ATTRS:
            return _expr_carries_capability(func.value, capabilities, field_pairs)
        return False
    if isinstance(expr, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        if _expr_carries_capability(expr.elt, capabilities, field_pairs):
            return True
        return any(
            _expr_carries_capability(item.iter, capabilities, field_pairs)
            for item in expr.generators
        )
    if isinstance(expr, ast.DictComp):
        return _expr_carries_capability(
            expr.key, capabilities, field_pairs
        ) or _expr_carries_capability(expr.value, capabilities, field_pairs) or any(
            _expr_carries_capability(item.iter, capabilities, field_pairs)
            for item in expr.generators
        )
    return False


def _expr_weak_capability(
    expr: ast.expr,
    capabilities: set[str],
    field_pairs: set[tuple[str, str]],
) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in capabilities
    if isinstance(expr, ast.Subscript):
        return _expr_carries_capability(
            expr.value, capabilities, field_pairs
        ) or _expr_weak_capability(expr.value, capabilities, field_pairs)
    if isinstance(expr, ast.Attribute):
        base = _expr_carries_capability(
            expr.value, capabilities, field_pairs
        ) or _expr_weak_capability(expr.value, capabilities, field_pairs)
        return bool(base and expr.attr in (_SAFE_CAPABILITY_ATTRS | _DATA_ACCESS_ATTRS))
    if isinstance(expr, ast.Call):
        func = expr.func
        arguments = [*expr.args, *(keyword.value for keyword in expr.keywords if keyword.arg)]
        if isinstance(func, ast.Name) and func.id in _PURE_TEXT_BUILTINS:
            return any(
                _expr_carries_capability(item, capabilities, field_pairs)
                or _expr_weak_capability(item, capabilities, field_pairs)
                for item in arguments
            )
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "join"
            and isinstance(func.value, ast.Constant)
            and isinstance(func.value.value, str)
        ):
            return any(
                _expr_carries_capability(item, capabilities, field_pairs)
                or _expr_weak_capability(item, capabilities, field_pairs)
                for item in arguments
            )
        return False
    if isinstance(expr, (ast.BinOp, ast.JoinedStr, ast.FormattedValue)):
        return any(
            _expr_carries_capability(child, capabilities, field_pairs)
            or _expr_weak_capability(child, capabilities, field_pairs)
            for child in ast.iter_child_nodes(expr)
        )
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return any(
            _expr_weak_capability(item, capabilities, field_pairs) for item in expr.elts
        )
    if isinstance(expr, ast.Dict):
        return any(
            _expr_weak_capability(item, capabilities, field_pairs)
            for item in [*expr.keys, *expr.values]
            if item is not None
        )
    if isinstance(expr, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        return any(
            _expr_weak_capability(item.iter, capabilities, field_pairs)
            for item in expr.generators
        )
    return False


def _is_text_projection_call(call: ast.Call) -> bool:
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "join"
        and isinstance(call.func.value, ast.Constant)
        and isinstance(call.func.value.value, str)
    )


_SAFE_IMPORT_PREFIXES = (
    "logging",
    "json",
    "os",
    "sys",
    "pathlib",
    "time",
    "re",
    "math",
    "hashlib",
    "uuid",
    "stat",
    "types",
    "importlib",
    "collections",
    "dataclasses",
    "typing",
    "argparse",
    "shutil",
    "tempfile",
    "app.core.storage.path_policy",
    "app.core.storage.update_lock",
)


def _import_origins(tree: ast.Module) -> dict[str, str]:
    origins: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                origins[alias.asname or alias.name.split(".")[0]] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                origins[alias.asname or alias.name] = node.module
    return origins


def _import_is_safe(module: str) -> bool:
    return any(
        module == prefix or module.startswith(prefix + ".")
        for prefix in _SAFE_IMPORT_PREFIXES
    )


def _is_safe_data_consumer(call: ast.Call, imported: dict[str, str]) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id == "print":
        return True
    if isinstance(func, ast.Name) and _import_is_safe(imported.get(func.id, "")):
        return True
    if isinstance(func, ast.Attribute):
        root = _root_name(func.value)
        if root in {"logger", "logging"}:
            return True
        if root is not None and _import_is_safe(imported.get(root, "")):
            return True
    return False


def _field_capability_pairs(
    functions: dict[str, ast.FunctionDef], capabilities: set[str]
) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for function in functions.values():
        for node in ast.walk(function):
            if not isinstance(node, ast.Assign):
                continue
            if not _expr_carries_capability(node.value, capabilities, pairs):
                continue
            for target in node.targets:
                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                    pairs.add((target.value.id, target.attr))
                elif isinstance(target, ast.Subscript):
                    root = _root_name(target.value)
                    if root is not None:
                        pairs.add((root, "[]"))
    return pairs


def _name_tainted(name: str, tainted: set[str], local: dict[str, list[ast.expr]]) -> bool:
    if name in tainted:
        return True
    exprs = local.get(name)
    if exprs and len(exprs) == 1 and isinstance(exprs[0], ast.Name):
        return _name_tainted(exprs[0].id, tainted, local)
    return False


def _sql_head(prefix: str | None) -> bool:
    return prefix in (_WRITE_SQL_PREFIXES | _READONLY_SQL_HEADS)


def _sql_tainted_parameters(
    functions: dict[str, ast.FunctionDef],
    constants: dict[str, str],
    initial: dict[str, set[str]] | None = None,
) -> dict[str, set[str]]:
    taint = {name: set((initial or {}).get(name, ())) for name in functions}
    changed = True
    while changed:
        changed = False
        for caller_name, function in functions.items():
            local = _local_values(function)
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions):
                    continue
                callee = node.func.id
                params = _positional_params(functions[callee]) + [arg.arg for arg in functions[callee].args.kwonlyargs]
                for index, argument in enumerate(node.args):
                    if index >= len(params) or params[index] in taint[callee]:
                        continue
                    text = _static_sql_text(argument, local, constants)
                    words = text.strip().split() if text else []
                    sql_arg = len(words) >= 2 and _sql_head(words[0].upper())
                    tainted_arg = isinstance(argument, ast.Name) and _name_tainted(argument.id, taint[caller_name], local)
                    if sql_arg or tainted_arg:
                        taint[callee].add(params[index])
                        changed = True
                for keyword in node.keywords:
                    if not keyword.arg or keyword.arg not in params:
                        continue
                    if keyword.arg in taint[callee]:
                        continue
                    text = _static_sql_text(keyword.value, local, constants)
                    words = text.strip().split() if text else []
                    sql_arg = len(words) >= 2 and _sql_head(words[0].upper())
                    tainted_arg = isinstance(keyword.value, ast.Name) and _name_tainted(
                        keyword.value.id, taint[caller_name], local
                    )
                    if sql_arg or tainted_arg:
                        taint[callee].add(keyword.arg)
                        changed = True
    return taint


def _static_sql_text(
    expr: ast.expr,
    local: dict[str, list[ast.expr]],
    constants: dict[str, str],
    depth: int = 0,
) -> str | None:
    if depth > 6:
        return None
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.JoinedStr) and all(
        isinstance(value, ast.Constant) and isinstance(value.value, str)
        for value in expr.values
    ):
        return "".join(value.value for value in expr.values)
    if isinstance(expr, ast.Name):
        if expr.id in constants:
            return constants[expr.id]
        exprs = local.get(expr.id)
        if exprs and len(exprs) == 1:
            return _static_sql_text(exprs[0], local, constants, depth + 1)
    return None


def _capability_names(functions: dict[str, ast.FunctionDef], initial: set[str]) -> set[str]:
    capabilities = set(initial)
    changed = True
    while changed:
        changed = False
        field_pairs = _field_capability_pairs(functions, capabilities)
        for function in functions.values():
            for node in ast.walk(function):
                if isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        context = item.context_expr
                        if not isinstance(context, ast.Call) or not isinstance(item.optional_vars, ast.Name):
                            continue
                        name = (
                            context.func.attr
                            if isinstance(context.func, ast.Attribute)
                            else context.func.id
                            if isinstance(context.func, ast.Name)
                            else ""
                        )
                        if name in _FACTORY_ATTRS and item.optional_vars.id not in capabilities:
                            capabilities.add(item.optional_vars.id)
                            changed = True
                if not isinstance(node, ast.Assign):
                    continue
                carries = _expr_carries_capability(node.value, capabilities, field_pairs)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        name = target.id
                    elif isinstance(target, (ast.Attribute, ast.Subscript)):
                        name = _root_name(target)
                    else:
                        name = None
                    if name is not None and name not in capabilities and carries:
                        capabilities.add(name)
                        changed = True
                if isinstance(node.value, ast.Call):
                    func = node.value.func
                    factory = (
                        func.attr
                        if isinstance(func, ast.Attribute)
                        else func.id
                        if isinstance(func, ast.Name)
                        else ""
                    )
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Name)
                            and factory in _FACTORY_ATTRS
                            and target.id not in capabilities
                        ):
                            capabilities.add(target.id)
                            changed = True
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions):
                    continue
                callee = functions[node.func.id]
                params = _positional_params(callee) + [arg.arg for arg in callee.args.kwonlyargs]
                for index, argument in enumerate(node.args):
                    if index < len(params) and _expr_carries_capability(argument, capabilities, field_pairs) and params[index] not in capabilities:
                        capabilities.add(params[index])
                        changed = True
                for keyword in node.keywords:
                    if keyword.arg and _expr_carries_capability(keyword.value, capabilities, field_pairs) and keyword.arg not in capabilities:
                        capabilities.add(keyword.arg)
                        changed = True
    return capabilities


def _cross_capabilities(
    switch_tree: ast.Module,
    switch_functions: dict[str, ast.FunctionDef],
    split_functions: dict[str, ast.FunctionDef],
    namespace: str,
) -> set[str]:
    capabilities = _capability_names(switch_functions, set())
    field_pairs = _field_capability_pairs(switch_functions, capabilities)
    for node in ast.walk(switch_tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == namespace
            and node.func.attr in split_functions
        ):
            callee = split_functions[node.func.attr]
            params = _positional_params(callee) + [arg.arg for arg in callee.args.kwonlyargs]
            for index, argument in enumerate(node.args):
                if index < len(params) and _expr_carries_capability(argument, capabilities, field_pairs):
                    capabilities.add(params[index])
    return _capability_names(split_functions, capabilities)


def _audit_opaque_escapes(
    tree: ast.Module,
    functions: dict[str, ast.FunctionDef],
    sibling_functions: dict[str, ast.FunctionDef],
    namespace: str,
    capabilities: set[str],
    constants: dict[str, str],
    sql_taint: dict[str, set[str]] | None = None,
) -> int:
    field_pairs = _field_capability_pairs(functions, capabilities)
    local_classes = {
        node.name for node in tree.body if isinstance(node, ast.ClassDef)
    }
    imported = _import_origins(tree)
    audited = 0
    for function in functions.values():
        local = _local_values(function)
        tainted_params = (sql_taint or {}).get(function.name, set())
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id in functions:
                continue
            if isinstance(func, ast.Name) and func.id in local_classes:
                continue
            if isinstance(func, ast.Name) and func.id in _PURE_BUILTINS:
                continue
            if _is_text_projection_call(node):
                continue
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == namespace
                and func.attr in sibling_functions
            ):
                continue
            if _sink_sql_argument(node, frozenset()) is not None:
                continue
            if isinstance(func, ast.Name) and func.id in capabilities:
                raise _Unsupported(
                    f"opaque_capability_escape:callable:{func.id}:line:{node.lineno}"
                )
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in capabilities
                and func.attr
                not in (
                    _SAFE_CAPABILITY_ATTRS
                    | _CAPABILITY_PRESERVING_ATTRS
                    | _DATA_ACCESS_ATTRS
                    | _CAPABILITY_TERMINAL_ATTRS
                )
            ):
                raise _Unsupported(f"opaque_capability_escape:receiver:{func.attr}:line:{node.lineno}")
            arguments = [*node.args, *(keyword.value for keyword in node.keywords if keyword.arg)]
            safe_consumer = _is_safe_data_consumer(node, imported)
            for argument in arguments:
                if _expr_carries_capability(argument, capabilities, field_pairs):
                    raise _Unsupported(f"opaque_capability_escape:line:{node.lineno}")
                if _expr_weak_capability(argument, capabilities, field_pairs) and not safe_consumer:
                    raise _Unsupported(f"opaque_data_escape:line:{node.lineno}")
                if isinstance(argument, ast.Name) and _name_tainted(
                    argument.id, tainted_params, local
                ):
                    raise _Unsupported(f"opaque_sql_escape:line:{node.lineno}")
                text = _static_sql_text(argument, local, constants)
                if text:
                    words = text.strip().split()
                    if len(words) >= 2 and words[0].upper() in (_WRITE_SQL_PREFIXES | _READONLY_SQL_HEADS):
                        raise _Unsupported(f"opaque_sql_escape:line:{node.lineno}")
            audited += 1
    return audited


def _audit_alias_execute_sinks(
    tree: ast.Module,
    functions: dict[str, ast.FunctionDef],
    capabilities: set[str],
    constants: dict[str, str],
    duckdb_aliases: frozenset[str],
) -> int:
    audited = 0
    cache: dict[int, tuple[str, str]] = {}
    for function in functions.values():
        local = _local_values(function)
        aliases: dict[str, str] = {}
        containers: dict[str, str] = {}
        field_aliases: set[tuple[str, str]] = set()
        for node in ast.walk(function):
            if not isinstance(node, ast.Assign):
                continue
            value = node.value
            is_sink = (
                isinstance(value, ast.Attribute) and value.attr in _SINK_ATTRIBUTES
            ) or (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "getattr"
                and len(value.args) == 2
                and isinstance(value.args[1], ast.Constant)
                and value.args[1].value in _SINK_ATTRIBUTES
            )
            container_value = (
                isinstance(value, (ast.List, ast.Tuple, ast.Set))
                and any(
                    isinstance(item, ast.Attribute) and item.attr in _SINK_ATTRIBUTES
                    for item in value.elts
                )
            ) or (
                isinstance(value, ast.Dict)
                and any(
                    isinstance(item, ast.Attribute) and item.attr in _SINK_ATTRIBUTES
                    for item in value.values
                    if item is not None
                )
            )
            for target in node.targets:
                if isinstance(target, ast.Name):
                    if is_sink:
                        aliases[target.id] = "sink"
                    elif container_value:
                        containers[target.id] = "container"
                    elif isinstance(value, ast.Name) and value.id in aliases:
                        aliases[target.id] = aliases[value.id]
                    elif isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name) and value.value.id in containers:
                        aliases[target.id] = "sink"
                elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                    if is_sink:
                        field_aliases.add((target.value.id, target.attr))
                        field_aliases.add(("*", target.attr))
                elif isinstance(target, ast.Subscript):
                    root = _root_name(target.value)
                    if is_sink and root is not None:
                        containers.setdefault(root, "[]")
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_alias_sink = False
            if isinstance(func, ast.Name) and func.id in aliases:
                is_alias_sink = True
            elif isinstance(func, ast.Subscript):
                value = func.value
                is_alias_sink = (
                    isinstance(value, ast.Name) and value.id in containers
                ) or (
                    isinstance(value, ast.Attribute)
                    and (
                        ("*", value.attr) in field_aliases
                        or (
                            isinstance(value.value, ast.Name)
                            and (value.value.id, value.attr) in field_aliases
                        )
                    )
                )
            elif isinstance(func, ast.Attribute) and (
                ("*", func.attr) in field_aliases
                or (
                    isinstance(func.value, ast.Name)
                    and (func.value.id, func.attr) in field_aliases
                )
            ):
                is_alias_sink = True
            if not is_alias_sink:
                continue
            if not node.args:
                raise _Unsupported(f"alias_execute_sink_no_sql:line:{node.lineno}")
            fact = _audit_sql_fact(node.args[0], functions, constants, cache)
            if fact is None:
                fact = _audit_sql_fact(node.args[0], functions, constants, cache, local)
            if fact is None:
                raise _Unsupported(f"alias_execute_sink_unproven:line:{node.lineno}")
            audited += 1
    return audited


def _verify_execute_authority(
    tree: ast.Module,
    main: ast.FunctionDef,
    args_param: str,
    drop_info: dict[str, Any],
    drop_call: ast.Call,
) -> str:
    inventory = BindingInventory(tree)
    execute_assign = None
    for node in ast.walk(main):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "execute"
        ):
            execute_assign = node
    if execute_assign is None:
        raise _Unsupported("execute_assignment_missing")
    if _binding_nodes(main, "execute") != [execute_assign]:
        raise _Unsupported("execute_rebound")
    execute_events = inventory.bindings("execute", owner=main, value_only=True)
    if len(execute_events) != 1 or execute_events[0].node is not execute_assign:
        raise _Unsupported("execute_binding_not_unique")
    if execute_events[0].conditional or execute_events[0].unproven:
        raise _Unsupported("execute_binding_conditional")
    value = execute_assign.value
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "bool"
        and len(value.args) == 1
        and not value.keywords
    ):
        raise _Unsupported("execute_source_not_bool")
    bool_bindings = inventory.bindings("bool", owner=main)
    if bool_bindings:
        raise _Unsupported("bool_builtin_shadowed")
    module_bool = inventory.bindings("bool", owner=inventory.module_scope_id)
    if module_bool:
        raise _Unsupported("bool_builtin_shadowed_module")
    if any(mutation.name == "bool" for mutation in inventory.mutations()):
        raise _Unsupported("bool_namespace_mutated")
    inner = value.args[0]
    if not (
        isinstance(inner, ast.Attribute)
        and inner.attr == "yes"
        and isinstance(inner.value, ast.Name)
        and inner.value.id == args_param
    ):
        raise _Unsupported("execute_source_not_args_yes")
    args_events = inventory.bindings(args_param, owner=main, value_only=True, before=drop_call)
    if len(args_events) != 1:
        raise _Unsupported("args_binding_changed_before_drop")
    if args_events[0].conditional or args_events[0].unproven:
        raise _Unsupported("args_binding_conditional")
    keywords = {keyword.arg: keyword.value for keyword in drop_call.keywords if keyword.arg}
    supplied = keywords.get("execute")
    if not (isinstance(supplied, ast.Name) and supplied.id == "execute"):
        raise _Unsupported("drop_execute_argument_not_bool_args_yes")
    if drop_call.lineno <= execute_assign.lineno:
        raise _Unsupported("drop_execute_argument_before_assignment")
    drop_function = drop_info["function"]
    execute_param = drop_info["execute_param"]
    if not execute_param:
        raise _Unsupported("drop_execute_parameter_missing")
    if _binding_nodes(drop_function, execute_param):
        raise _Unsupported(f"drop_execute_parameter_rebound:{drop_function.name}")
    drop_events = [
        event
        for event in inventory.bindings(
            execute_param, owner=drop_function, value_only=True
        )
        if event.kind != "param"
    ]
    if drop_events:
        raise _Unsupported(f"drop_execute_parameter_inventory_rebound:{drop_function.name}")
    return (
        f"main: execute=bool({args_param}.yes) uses builtin bool (no shadow binding/"
        'namespace mutation), args is the unique parse_args result and passed as '
        f"drop_tables(execute=execute); {drop_function.name} never rebinds {execute_param}"
    )


def _target_for(operation: str, suffix: str) -> dict[str, Any]:
    if operation == "drop_index":
        return {
            "entity": "index",
            "name": "<index identifier from duckdb_indexes()>",
            "enclosing_table": "<authorized_table>",
            "identifier_escaped": True,
        }
    if operation == "alter_table_rename":
        return {
            "entity": "table",
            "from": "<authorized_table>",
            "to": "<authorized_table>" + suffix,
            "suffix": suffix,
            "identifier_escaped": True,
        }
    if operation == "create_view":
        return {
            "entity": "view",
            "name": "<authorized_table>",
            "source": (
                "read_parquet(<package.parquet_path(authorized_table) "
                "as escaped SQL literal>)"
            ),
            "identifier_escaped": True,
        }
    if operation == "drop_table":
        return {
            "entity": "table",
            "name": "<authorized_table>" + suffix,
            "authorized_table": "<authorized_table>",
            "suffix": suffix,
            "requires_parked_suffix": True,
            "identifier_escaped": True,
        }
    raise _Unsupported(f"target_operation_unknown:{operation}")


def _prove(switch_file: Path) -> tuple[list[dict[str, Any]], Path]:
    switch_tree = _parse(switch_file)
    module = _top_assignments(switch_tree)
    functions = _top_functions(switch_tree)
    namespace = _namespace_name(switch_tree)
    split_path, loader_evidence = _verify_namespace_bindings(
        switch_tree, namespace, functions, switch_file, module
    )
    split_tree = _parse(split_path)
    split_module = _top_assignments(split_tree)
    split_functions = _top_functions(split_tree)
    classes = _top_classes(split_tree)
    suffix = _module_constant(split_module, "PARKED_SUFFIX")
    _validate_suffix(suffix)
    _, _, states_evidence = _verify_states(split_module)
    regex_evidence = _verify_config_table_guard(split_module, split_functions)
    switched_evidence = _verify_inventory_method(
        classes, "switched_tables", "tables", "SWITCH_SWITCHED", split_module
    )
    pending_evidence = _verify_inventory_method(
        classes, "pending_tables", "tables", "SWITCH_PENDING", split_module
    )
    scope_helper = split_functions.get("manifest_scope_violations")
    if scope_helper is None:
        raise _Unsupported("scope_helper_missing")
    scope_evidence = _verify_scope_helper(scope_helper)
    authorizer = split_functions.get("authorized_write_tables")
    if authorizer is None:
        raise _Unsupported("authorizer_missing")
    authorizer_evidence = _verify_authorized_function(authorizer, scope_helper)
    inventory_evidence = _verify_package_inventory(
        switch_tree, namespace, functions, module
    )
    main_info = _verify_main(switch_tree, namespace, functions, module, switch_file)
    authorized_line = str(main_info["authorized_line"])
    none_line = str(main_info["none_check_line"])
    sibling_writes = _split_write_functions(split_tree, split_functions)
    for node in ast.walk(main_info["main"]):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == namespace
            and node.func.attr in sibling_writes
        ):
            raise _Unsupported(
                f"sibling_write_entry_called:{node.func.attr}:line:{node.lineno}"
            )
    analyses: list[dict[str, Any]] = []
    seen_kinds: set[str] = set()
    for entry_function, entry_call in main_info["entry_calls"].values():
        info = _analyze_entrypoint(entry_function, entry_call, functions)
        kind = info["kind"]
        if kind in seen_kinds:
            raise _Unsupported(f"duplicate_entrypoint_kind:{kind}")
        seen_kinds.add(kind)
        analyses.append(info)
    if seen_kinds != {"create", "drop"}:
        raise _Unsupported(f"cold_entrypoint_kinds:{sorted(seen_kinds)}")
    infos = {info["kind"]: info for info in analyses}
    create_info = infos["create"]
    create_call = main_info["entry_calls"][create_info["function"].name][1]
    if any(keyword.arg == "execute" for keyword in create_call.keywords):
        raise _Unsupported("create_entry_accepts_execute_keyword")
    proven_sinks = {id(info["execute_call"]) for info in analyses}
    switch_constants = _module_string_constants(switch_tree)
    split_constants = _module_string_constants(split_tree)
    switch_duckdb = _module_aliases(switch_tree, "duckdb")
    split_duckdb = _module_aliases(split_tree, "duckdb")
    audited = _audit_sink_tree(
        switch_tree, functions, switch_constants, switch_duckdb, proven_sinks
    )
    reachable_sibling = _split_reachable_functions(switch_tree, split_functions, namespace)
    for sibling_name in sorted(reachable_sibling):
        audited += _audit_sink_tree(
            split_functions[sibling_name],
            split_functions,
            split_constants,
            split_duckdb,
            set(),
        )
    sink_evidence = (
        f"all {audited} execute-like sink(s) audited through local and "
        f"main-reachable sibling ({len(reachable_sibling)} helper) definitions; only "
        "proven DDL loops or readonly_sql_fact SELECT/readonly PRAGMA"
    )
    reachable_sibling_functions = {
        name: split_functions[name] for name in reachable_sibling
    }
    switch_capabilities = _capability_names(functions, set())
    capabilities = _cross_capabilities(
        switch_tree, functions, reachable_sibling_functions, namespace
    )
    switch_taint = _sql_tainted_parameters(functions, switch_constants)
    split_taint = _sql_tainted_parameters(reachable_sibling_functions, split_constants)
    for node in ast.walk(switch_tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == namespace
            and node.func.attr in reachable_sibling_functions
        ):
            continue
        callee_params = _positional_params(reachable_sibling_functions[node.func.attr])
        local = _local_values(main_info["main"])
        for index, argument in enumerate(node.args):
            if index >= len(callee_params):
                continue
            text = _static_sql_text(argument, local, switch_constants)
            words = text.strip().split() if text else []
            if len(words) >= 2 and _sql_head(words[0].upper()):
                split_taint[node.func.attr].add(callee_params[index])
    escape_checks = _audit_opaque_escapes(
        switch_tree,
        functions,
        split_functions,
        namespace,
        switch_capabilities,
        switch_constants,
        switch_taint,
    )
    escape_checks += _audit_opaque_escapes(
        split_tree,
        reachable_sibling_functions,
        {},
        namespace,
        capabilities,
        split_constants,
        split_taint,
    )
    alias_checks = _audit_alias_execute_sinks(
        switch_tree, functions, switch_capabilities, switch_constants, switch_duckdb
    )
    alias_checks += _audit_alias_execute_sinks(
        split_tree, reachable_sibling_functions, capabilities, split_constants, split_duckdb
    )
    escape_evidence = (
        f"capability provenance: {len(capabilities)} connection/store/registry names; "
        f"{escape_checks} opaque callees checked for capability/SQL escape and "
        f"{alias_checks} aliased execute sinks audited"
    )
    drop_info = infos["drop"]
    drop_call = main_info["entry_calls"][drop_info["function"].name][1]
    execute_evidence = _verify_execute_authority(
        switch_tree, main_info["main"], main_info["args_param"], drop_info, drop_call
    )
    shared_evidence = [
        loader_evidence,
        f"PARKED_SUFFIX={suffix!r} is a module literal suffix in {split_path.name}",
        states_evidence,
        regex_evidence,
        switched_evidence,
        pending_evidence,
        scope_evidence,
        authorizer_evidence,
        inventory_evidence,
        main_info["parser_evidence"],
        "main: authorized at line " + authorized_line
        + "; structured None guard at line " + none_line
        + " dominates every entrypoint call",
        sink_evidence,
        escape_evidence,
        execute_evidence,
    ]
    descriptors: list[dict[str, Any]] = []
    for info in analyses:
        entry_function = info["function"]
        kind = info["kind"]
        context = {
            "functions": functions,
            "namespace": namespace,
            "suffix": suffix,
            "parents": _parents(info["plan_function"]),
            "escape_cache": {},
        }
        operations, plan_evidence = _verify_plan(info["plan_function"], info, context)
        dry_run_gate = None
        if kind == "drop":
            dry_run_gate = (
                "if not execute: return before writer (line "
                + str(info["dry_gate_line"])
                + "); --yes sets execute=True"
            )
        for item in operations:
            operation = item["operation"]
            descriptor_evidence = [
                *shared_evidence,
                f"{entry_function.name}: DDL executes connection.execute(statement) at "
                f"line {info['execute_line']} inside target.writer() "
                f"(line {info['writer_line']})",
                f"{info['plan_function'].name}: SQL template {item['skeleton']!r} "
                f"at line {item['line']}",
                *plan_evidence,
            ]
            descriptors.append(
                {
                    "operation": operation,
                    "target": _target_for(operation, suffix),
                    "authority": {
                        "table_set": "config.switched_tables()",
                        "inventory_set": "config.tables (manifest required == allowed)",
                        "manifest_required": "switched_tables",
                        "manifest_present": "manifest['tables']",
                        "manifest_allowed": "config.tables",
                        "none_rejection_dominates": main_info["none_dominates"],
                        "authorized_variable_line": main_info["authorized_line"],
                        "none_check_line": main_info["none_check_line"],
                        "entrypoint": entry_function.name,
                        "dry_run_gate": dry_run_gate,
                    },
                    "site": {
                        "plan_function": info["plan_function"].name,
                        "plan_line": info["plan_line"],
                        "append_line": item["line"],
                        "execute_line": info["execute_line"],
                        "writer_line": info["writer_line"],
                    },
                    "evidence": descriptor_evidence,
                }
            )
    operations_seen = {item["operation"] for item in descriptors}
    if operations_seen != set(EXPECTED_OPERATIONS):
        raise _Unsupported(
            f"cold_ddl_operations_not_fully_covered:{sorted(operations_seen)}"
        )
    return descriptors, split_path
