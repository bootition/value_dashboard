"""Static guards for destructive maintenance SQL and import-time execution.

Coverage is deliberately finite: DELETE/UPDATE/DROP/TRUNCATE against DuckDB main
tables, stock_beta, raw_response_archive_partitions and the listed SQLite
metadata tables, plus the CSMAR runtime DML in app/core/storage/csmar_atomic.py.
A small SQLite lexer handles quoted and schema-qualified names and splits
statements outside strings/comments. Literal/alias/subscript/items()/keys()
values and module constants are over-approximated; a visible destructive prefix
with an unknown table fails closed.

Authorization must dominate the dangerous call: an early unauthorized return or
raise on every incoming path, an executing-if branch, an enclosing
exclusive_update context, or a finite guard helper whose body rejects a guard
flag / write lock. Guards nested in optional branches/loops do not authorize a
later call. A function whose own SQL is unguarded is only accepted when every
call site in the file is itself guarded. Names, docstrings, comments and
post-write assertions do not count as guards. Module-level destructive calls
and store construction always fail closed. The exact __main__ branch is still
audited, and argparse set_defaults(func=...) dispatch is expanded; unknown
dispatch stays conservative.

Three proof-carrying exceptions are recognized structurally, never by name:
* fresh destination databases: a dest.exists() refusal precedes a connector
  call whose body passes that same path to duckdb.connect, so DELETE/DROP on
  the fresh connection cannot destroy pre-existing data;
* quoted runtime identifiers derived from an authorized manifest/config table:
  the helper must escape embedded quotes, the name must carry a literal parked
  suffix, and the caller must reject a None authorization before the DDL.
* engine-enforced read-only connections: a class field/property (or one local
  alias) must be bound to a literal duckdb.connect(..., read_only=True) or a
  literal sqlite3 "file:...?mode=ro" URI with uri=True, with no rebinding.
  DuckDB read_only is instance-wide (ATTACH is rejected too); SQLite mode=ro is
  per-database, so unknown or ATTACH/DETACH statements stay unknown/violation.
  The proof is recorded on the finding; it never fabricates a WHERE or guard.
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import (  # noqa: E402
    _cold_ddl_ast,
    _sql_ast_bindings,
    _sql_literal_ast,
    _sql_readonly_ast,
)

DEFAULT_SCRIPTS_ROOT = PROJECT_ROOT / "scripts"
EXCLUDED_DIR_NAMES = frozenset({"legacy_dangerous", "__pycache__"})
MAIN_TABLES = frozenset({
    "income_statement", "balance_sheet", "cash_flow",
    "price_daily_raw", "price_daily_qfq", "indicator_snapshot",
})
SQLITE_DANGEROUS_TABLES = frozenset({
    "manual_overrides", "watchlist", "stock_blacklist", "blacklist_rules",
    "blacklist_floating", "blacklist_floating_events", "screening_rules",
    "screening_results", "screening_drafts", "plans", "config",
})
#: Beyond the historical delete-only set: derived beta rows and the archive
#: registry were moved into checked maintenance SQL, so they stay covered.
COVERED_EXTRA_TABLES = frozenset(
    {"stock_meta", "stock_beta", "raw_response_archive_partitions", "dividends"}
)
PROTECTED_TABLES = MAIN_TABLES | SQLITE_DANGEROUS_TABLES
COVERED_TABLES = PROTECTED_TABLES | COVERED_EXTRA_TABLES
FULL_TABLE_RELOAD_ALLOWLIST = frozenset({
    "import_csmar.py:balance_sheet",
    "import_csmar.py:income_statement",
    "import_csmar.py:cash_flow",
    "import_csmar.py:stock_meta",
    "import_csmar.py:dividends",
})
_GUARD_NAMES = frozenset({"dry_run", "yes", "execute", "confirm", "confirmation", "confirm_destructive"})
_DANGEROUS_FACTORY_NAMES = frozenset({"SQLiteStore", "DuckDBStore"})
_LOCK_PROBES = frozenset({"any_write_lock_active", "is_write_lock_active", "write_lock_active", "exclusive_update"})
_CSMAR_CALLER_SCRIPTS = (
    "import_csmar_statement_items.py",
    "import_csmar_tables_full.py",
    "import_csmar_indicator_supplement.py",
)
_CSMAR_RUNTIME_RELATIVE = Path("app/core/storage/csmar_atomic.py")
_DERIVED_PREFIX = "__derived_identifier__"
_DYNAMIC_FRAGMENT_SENTINEL = "__DYNAMIC_FRAGMENT_SLOT__"
_UNKNOWN = object()
_DangerousOp = tuple[str, str, bool, str]
#: Deterministic work budget for the bounded legacy provenance resolver.
#: Exhaustion is conservative: later call sites stay unresolved (fail-closed),
#: never proven.  This prevents a large module's call graph from turning the
#: repository scan into an unbounded fixpoint (the old full scan was killed).
_PROVENANCE_BUDGET = 2500

#: SQL sink method names recognized on explicit receivers (`conn.execute`,
#: `store.query`, `duck.read_query`, `duck.execute_script`, `duck.write_query`).
#: The set is shared with the proof modules (cold DDL sink set) instead of
#: relying on a local short list.
_SQL_SINK_METHODS = frozenset(
    {"execute", "executemany", "executescript", "sql", "query", "read_query",
     "execute_script", "write_query"}
)
#: Keyword names accepted for the SQL payload of those sinks (``sql=`` and the
#: historical ``query=`` keyword). Unknown keywords never carry SQL implicitly.
_SQL_ARGUMENT_KEYWORDS = ("query", "sql")
#: Proofs that establish a non-destructive fact by themselves (not a guard,
#: not an allowlist): strict SELECT SQL shape, engine-enforced read-only
#: capability, fresh-destination schema init and authorized cold DDL.
_SAFE_PROOFS = frozenset(
    {"readonly_connection", "strict_select_cursor", "fresh_only_schema_init", "cold_archive_ddl", "fresh_external_fixture_target"}
)
#: Proofs that carry their own non-write authorization and therefore are not
#: subject to the generic CLI writer-lock contract.  Cold DDL, fresh targets,
#: engine-enforced read-only connections and the CSMAR runtime registry keep
#: their dedicated structural proofs (see ``_sql_readonly_ast``,
#: ``_cold_ddl_ast`` and ``_csmar_*`` in this module).
_LOCK_EXEMPT_PROOFS = frozenset({
    "readonly_connection", "strict_select_cursor", "fresh_only_schema_init",
    "fresh_destination", "fresh_external_fixture_target", "cold_archive_ddl",
    "quoted_identifier+authorized_registry", "finite_registry+identifier_rejection",
})
_LOCK_MODULE = "app.core.storage.update_lock"
_PATH_POLICY_MODULE = "app.core.storage.path_policy"
_STORE_MODULES = {
    "app.core.storage.sqlite_store": {"SQLiteStore"},
    "app.core.storage.duckdb_store": {"DuckDBStore"},
}
_CONTEXT_MODULES = {
    _PATH_POLICY_MODULE: {
        "require_formal_maintenance_paths", "resolve_and_validate_paths", "DatabasePathSet",
    },
    "app.core.storage.schema": {"init_duckdb_schema"},
    "scripts._maintenance_safety": {
        "backup_tables", "confirm_destructive", "require_update_backup_coverage",
    },
    "_maintenance_safety": {
        "backup_tables", "confirm_destructive", "require_update_backup_coverage",
    },
    **_STORE_MODULES,
}
_PROTECTED_DB_METHODS = frozenset({"transaction", "write_connection"})
_LOW_LEVEL_FLAGS = frozenset({"yes", "execute", "dry_run"})
_CONFIRM_FLAGS = frozenset({"confirm", "confirmation"})


@dataclass(frozen=True)
class DeleteFinding:
    """One covered SQL operation or an import-time destructive call."""

    path: Path
    line: int
    table: str
    function: str
    sql: str
    has_where: bool
    has_guard: bool
    allowlisted: bool
    schema: str = ""
    module_call: bool = False
    op: str = "delete"
    proof: str = ""
    evidence: str = ""
    proof_status: str = ""
    proof_owners: str = ""
    coverage_kind: str = ""
    rejections: str = ""
    has_lock: bool = False
    requires_lock: bool = False
    contract_problem: str = ""
    lock_evidence: str = ""

    @property
    def violation(self) -> bool:
        if self.module_call:
            return True
        # Real proof results are never inferred from a name or a guard claim.
        # Only the four proof kinds that establish a non-destructive fact on
        # their own may bypass the legacy WHERE/guard shape; every other
        # proof still has to satisfy the rule below.
        if self.proof in _SAFE_PROOFS:
            return False
        # Engine-enforced read-only connections cannot write the database; the
        # proof records the concrete connect() capability instead of pretending
        # a WHERE clause or guard exists.
        if self.proof == "readonly_connection":
            return False
        if self.op in {"insert", "replace"}:
            # INSERT/REPLACE has no WHERE by nature.  Module-level import-time
            # writes are rejected above via module_call; a function-scoped write
            # (static OR dynamic target) must satisfy the same guard/proof,
            # transaction/lock and backup contract (task-270 C7).
            if not (self.allowlisted or self.proof or self.has_guard):
                return True
            if self.contract_problem:
                return True
            return bool(self.requires_lock and not self.has_lock)
        if self.table == "<dynamic>":
            return True
        if not (self.has_where or self.allowlisted or self.proof):
            return True
        # A real CLI write command must satisfy its structural contract: literal
        # writer flag, real parser binding, dry-run/confirmation gates and a
        # writer lock that dominates every protected write/setup call.  The
        # contract text names the exact missing fact so a rejection is never a
        # generic exception or a name-based allowlist.
        if self.contract_problem:
            return True
        if self.requires_lock and not self.has_lock:
            return True
        return not self.has_guard

    def describe(self) -> str:
        extras = []
        if self.proof_status:
            extras.append(f"status={self.proof_status}")
        if self.coverage_kind:
            extras.append(f"coverage={self.coverage_kind}")
        if self.proof_owners:
            extras.append(f"owners={self.proof_owners}")
        if self.rejections:
            extras.append(f"rejections={self.rejections}")
        return (
            f"[{'VIOLATION' if self.violation else 'ok'}] {self.path.name}:{self.line} "
            f"op={self.op} table={self.table} function={self.function or '<module>'} "
            f"where={self.has_where} guard={self.has_guard} "
            f"lock={self.has_lock} requires_lock={self.requires_lock} "
            f"allowlisted={self.allowlisted} module={self.module_call}"
            + (f" schema={self.schema}" if self.schema else "")
            + (f" proof={self.proof}" if self.proof else "")
            + (" " + " ".join(extras) if extras else "")
            + (f" contract={self.contract_problem}" if self.contract_problem else "")
            + (f" evidence={self.evidence}" if self.evidence else "")
        )


# --------------------------------------------------------------------------- #
# bounded constant evaluation (no arbitrary Python execution)
# --------------------------------------------------------------------------- #
def _const_value(node: ast.AST, consts: dict[str, object], depth: int = 0) -> object:
    if depth > 12:
        return _UNKNOWN
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id, _UNKNOWN)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_value(node.left, consts, depth + 1)
        right = _const_value(node.right, consts, depth + 1)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool):
            return left + right
        return _UNKNOWN
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
                continue
            if isinstance(value, ast.FormattedValue):
                rendered = _const_value(value.value, consts, depth + 1)
                if isinstance(rendered, str):
                    parts.append(rendered)
                    continue
                if type(rendered) in {str, int, float, bool}:
                    # Bounded scalar interpolation: thresholds/counts embedded in an
                    # otherwise literal SELECT do not make it a dynamic query.
                    parts.append(str(rendered))
                    continue
            return _UNKNOWN
        return "".join(parts)
    if isinstance(node, ast.Subscript):
        base = _const_value(node.value, consts, depth + 1)
        key = _const_value(node.slice, consts, depth + 1)
        try:
            if key is not _UNKNOWN:
                return base[key]  # type: ignore[index]
        except (KeyError, IndexError, TypeError):
            return _UNKNOWN
        return _UNKNOWN
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values = [_const_value(item, consts, depth + 1) for item in node.elts]
        if any(value is _UNKNOWN for value in values):
            return _UNKNOWN
        return tuple(values) if isinstance(node, ast.Tuple) else list(values)
    if isinstance(node, ast.Dict):
        result: dict[object, object] = {}
        for key_node, value_node in zip(node.keys, node.values, strict=True):
            key = _const_value(key_node, consts, depth + 1) if key_node is not None else _UNKNOWN
            value = _const_value(value_node, consts, depth + 1)
            if key is _UNKNOWN or value is _UNKNOWN:
                return _UNKNOWN
            result[key] = value
        return result
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1 and not node.keywords:
        argument = _const_value(node.args[0], consts, depth + 1)
        if node.func.id in {"frozenset", "set"} and isinstance(argument, dict):
            return frozenset(argument)
        if node.func.id in {"frozenset", "set"} and isinstance(argument, (list, tuple, set, frozenset)):
            return frozenset(argument)
        if node.func.id == "tuple" and isinstance(argument, (list, tuple, set, frozenset)):
            return tuple(argument)
        if node.func.id == "str" and isinstance(argument, str):
            return argument
        return _UNKNOWN
    if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp)) and len(node.generators) == 1:
        generator = node.generators[0]
        iterable = _const_value(generator.iter, consts, depth + 1)
        if generator.ifs or not isinstance(generator.target, ast.Name):
            return _UNKNOWN
        if isinstance(iterable, dict):
            items: list[object] = list(iterable)
        elif isinstance(iterable, (list, tuple, set, frozenset)):
            items = list(iterable)
        else:
            return _UNKNOWN
        collected: list[object] = []
        for item in items:
            local = dict(consts)
            local[generator.target.id] = item
            value = _const_value(node.elt, local, depth + 1)
            if value is _UNKNOWN:
                return _UNKNOWN
            collected.append(value)
        return frozenset(collected) if isinstance(node, ast.SetComp) else collected
    return _UNKNOWN


def _module_constants(tree: ast.Module) -> dict[str, object]:
    consts: dict[str, object] = {}
    assignments: list[tuple[str, ast.expr]] = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
            assignments.append((statement.targets[0].id, statement.value))
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value is not None:
            assignments.append((statement.target.id, statement.value))
    for _ in range(6):
        changed = False
        for name, value in assignments:
            resolved = _const_value(value, consts)
            if resolved is not _UNKNOWN and consts.get(name) != resolved:
                consts[name] = resolved
                changed = True
        if not changed:
            break
    return {name: value for name, value in consts.items()}


def _is_simple_identifier(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name))


def _call_name(node: ast.Call | ast.expr, aliases: dict[str, str] | None = None) -> str:
    parts: list[str] = []
    current = node.func if isinstance(node, ast.Call) else node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    elif isinstance(current, ast.Call) and isinstance(current.func, ast.Name):
        parts.append(current.func.id)
    name = ".".join(reversed(parts))
    root, separator, remainder = name.partition(".")
    canonical = (aliases or {}).get(root, root)
    return canonical + separator + remainder if canonical is not None else ""


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Resolve import and direct-assignment aliases without executing source."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for item in node.names:
                aliases[item.asname or item.name] = item.name
        elif isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = item.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and isinstance(node.value, (ast.Name, ast.Attribute)):
                name = _call_name(node.value)
                root, separator, remainder = name.partition(".")
                aliases[target.id] = aliases.get(root, root) + separator + remainder
    return aliases


# --------------------------------------------------------------------------- #
# bounded SQL lexer (quoted identifiers, strings, comments)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _SqlToken:
    kind: str
    value: str


def _quoted_sql_token(sql: str, start: int, closer: str, kind: str) -> tuple[_SqlToken, int]:
    value: list[str] = []
    index = start + 1
    while index < len(sql):
        char = sql[index]
        if char != closer:
            value.append(char)
            index += 1
            continue
        if index + 1 < len(sql) and sql[index + 1] == closer:
            value.append(closer)
            index += 2
            continue
        return _SqlToken(kind, "".join(value).lower()), index + 1
    return _SqlToken(kind, "".join(value).lower()), len(sql)


def _sqlite_tokens(sql: str) -> list[_SqlToken]:
    """Tokenize only the SQLite lexical subset needed by the covered writes."""
    tokens: list[_SqlToken] = []
    index = 0
    while index < len(sql):
        char = sql[index]
        following = sql[index + 1] if index + 1 < len(sql) else ""
        if char.isspace():
            index += 1
            continue
        if char == "-" and following == "-":
            index += 2
            while index < len(sql) and sql[index] not in "\r\n":
                index += 1
            continue
        if char == "/" and following == "*":
            end = sql.find("*/", index + 2)
            index = len(sql) if end < 0 else end + 2
            continue
        if char == "'":
            token, index = _quoted_sql_token(sql, index, "'", "string")
            tokens.append(token)
            continue
        closers = {chr(34): chr(34), "`": "`", "[": "]"}
        if char in closers:
            token, index = _quoted_sql_token(sql, index, closers[char], "name")
            tokens.append(token)
            continue
        if char.isalnum() or char in {"_", "$"}:
            end = index + 1
            while end < len(sql) and (sql[end].isalnum() or sql[end] in {"_", "$"}):
                end += 1
            tokens.append(_SqlToken("word", sql[index:end].lower()))
            index = end
            continue
        tokens.append(_SqlToken("symbol", char))
        index += 1
    return tokens


def _sql_table(tokens: list[_SqlToken], index: int) -> tuple[str, str, int]:
    """Return ``(schema, table, next_index)``; ``schema`` is '' when unqualified.

    SQLite ``mode=ro`` protects only the primary database, so the schema is a
    safety-relevant identity: ``other.manual_overrides`` is a different file.
    A three-part or non-identifier target cannot be proven and stays dynamic.
    """
    if index >= len(tokens):
        return "", "<dynamic>", index
    if tokens[index].kind not in {"word", "name"}:
        return "", "<dynamic>", index + 1
    first = tokens[index].value
    index += 1
    if index < len(tokens) and tokens[index].value == ".":
        index += 1
        if index >= len(tokens) or tokens[index].kind not in {"word", "name"}:
            return first, "<dynamic>", index
        table = tokens[index].value
        index += 1
        if index < len(tokens) and tokens[index].value == ".":
            return "", "<dynamic>", index
        return first, table, index
    return "", first, index


_DYNAMIC_SAFE_PREV_SYMBOLS = frozenset({
    "=", "<", ">", "+", "-", "*", "/", "%", "|", "&", "^", "~", "!", ",", "(",
})
_DYNAMIC_SAFE_PREV_WORDS = frozenset({
    "between", "like", "in", "limit", "offset", "values", "set", "then", "else", "when",
    # table/source slots are handled by the dedicated DML/dynamic-target proofs;
    # read-only dynamic-table SELECT/COPY paths are not injection tails.
    "from", "into", "update", "table", "join", "to",
    # dynamic projection after SELECT (e.g. SELECT {expr} FROM {table}) stays a
    # read-only dynamic SELECT, like dynamic table names; only tails/operators
    # outside a value slot are treated as fail-closed dynamic DML.
    "select",
})
_DYNAMIC_UNSAFE_PREV_WORDS = frozenset({
    "insert", "replace", "delete", "update", "drop", "truncate", "where", "set",
    "on", "having", "order", "group", "by", "and", "or", "select", "union",
    "except", "intersect", "create", "alter", "copy", "attach", "detach", "pragma",
    "returning", "distinct", "null", "true", "false",
})


def _unsafe_dynamic_placeholder_statement(tokens: list[_SqlToken]) -> bool:
    """task-271 C7: a top-level dynamic fragment is trusted only in a value slot.

    SELECT 1; ? / SELECT 1 ? / WITH ... ? FROM covered place the runtime fragment
    where an operator/keyword can carry DML or a predicate; only a placeholder
    preceded by a real value-slot operator is accepted.
    """
    for index, token in enumerate(tokens):
        if not (token.kind == "symbol" and token.value == "?"):
            continue
        if index == 0:
            return True
        previous = tokens[index - 1]
        if previous.kind == "symbol" and previous.value in _DYNAMIC_SAFE_PREV_SYMBOLS:
            continue
        if previous.kind == "word" and previous.value in _DYNAMIC_SAFE_PREV_WORDS:
            continue
        if previous.kind == "word" and previous.value in {"and", "or"}:
            window = tokens[max(0, index - 6):index]
            if any(item.kind == "word" and item.value == "between" for item in window):
                continue
        if previous.kind == "word":
            if previous.value in _DYNAMIC_UNSAFE_PREV_WORDS:
                return True
            # Identifier/table prefix fragments (e.g. INSERT INTO _tmp_{name} ...)
            # are dynamic identifier/target positions handled by the dedicated
            # DML/dynamic-target proofs, not a dynamic tail. Numeric/literal words
            # stay unsafe.
            if previous.value and (previous.value[0].isalpha() or previous.value[0] == "_"):
                continue
        return True
    return False


_DYNAMIC_SELECT_SAFE_PREV_SYMBOLS = _DYNAMIC_SAFE_PREV_SYMBOLS
_DYNAMIC_SELECT_SAFE_PREV_WORDS = _DYNAMIC_SAFE_PREV_WORDS


def _select_dynamic_tail_unsafe(tokens: list[_SqlToken]) -> bool:
    """task-271 C7: SELECT/CTE dynamic tails fail closed without banning
    dynamic identifiers/table names in ordinary read-only projections."""
    for index, token in enumerate(tokens):
        if not (token.kind == "symbol" and token.value == "?"):
            continue
        if index == 0:
            return True
        previous = tokens[index - 1]
        if index == len(tokens) - 1:
            if previous.kind == "symbol" and previous.value in _DYNAMIC_SELECT_SAFE_PREV_SYMBOLS:
                continue
            if previous.kind == "word" and previous.value in _DYNAMIC_SELECT_SAFE_PREV_WORDS:
                continue
            if previous.kind == "word" and previous.value in {"and", "or"}:
                window = tokens[max(0, index - 6):index]
                if any(item.kind == "word" and item.value == "between" for item in window):
                    continue
            return True
        if index + 1 < len(tokens):
            following = tokens[index + 1]
            if (
                following.kind == "word"
                and following.value in {"from", "into", "update", "table", "delete", "insert", "replace", "drop", "truncate"}
                and not (
                    previous.kind == "symbol" and previous.value in _DYNAMIC_SELECT_SAFE_PREV_SYMBOLS
                )
                and not (
                    previous.kind == "word" and previous.value in _DYNAMIC_SELECT_SAFE_PREV_WORDS
                )
            ):
                return True
            # CTE + dynamic operation + table name + SET (task-32 round-3:
            # WITH x AS (SELECT 1) <op> manual_overrides SET ...).  The dynamic
            # token follows the CTE ")" and is followed by the target and SET.
            if (
                following.kind in {"word", "name"}
                and not (previous.kind == "symbol" and previous.value in _DYNAMIC_SELECT_SAFE_PREV_SYMBOLS)
                and not (previous.kind == "word" and previous.value in _DYNAMIC_SELECT_SAFE_PREV_WORDS)
            ):
                window = tokens[index + 1:index + 8]
                if any(item.kind == "word" and item.value == "set" for item in window):
                    return True
    return False


def _dynamic_cte_prefix_unsafe(marked_sql: str) -> bool:
    """task-272: dynamic CTE prefix is fail-closed at any call depth."""
    sentinel = _DYNAMIC_FRAGMENT_SENTINEL.lower()
    tokens = _sqlite_tokens(marked_sql)
    if not tokens:
        return False
    depth = 0
    depths: list[int] = []
    for token in tokens:
        if token.kind == "symbol" and token.value == ")":
            depth = max(0, depth - 1)
        depths.append(depth)
        if token.kind == "symbol" and token.value == "(":
            depth += 1
    words = [(i, tok.value) for i, tok in enumerate(tokens) if depths[i] == 0 and tok.kind == "word"]
    if not words or words[0][1] != "with":
        return False
    main_index = next((i for i, value in words if value in {"select", "insert", "replace", "update", "delete"}), None)
    if main_index is None:
        return True
    return any(
        depths[i] == 0 and tok.kind == "word" and tok.value == sentinel and i < main_index
        for i, tok in enumerate(tokens)
    )

def _sentinel_only_quoted(marked_sql: str) -> bool:
    sentinel = _DYNAMIC_FRAGMENT_SENTINEL.lower()
    found = False
    for token in _sqlite_tokens(marked_sql):
        if sentinel in token.value.lower():
            found = True
            if token.kind not in {"name", "string"}:
                return False
    return found


def _tainted_sql_call_ids(tree: ast.Module) -> set[int]:
    """task-274: external-input taint with aliases, containers, closures, returns."""
    imported_modules: dict[str, str] = {}
    imported_names: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                local = item.asname or item.name.split(".")[0]
                imported_modules[local] = item.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            for item in node.names:
                imported_names[item.asname or item.name] = (node.module.split(".")[0], item.name)

    functions = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    by_name: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for function in functions:
        by_name.setdefault(function.name, []).append(function)

    def enclosing_chain(node: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
        line = getattr(node, "lineno", 0)
        found = []
        for function in functions:
            end_line = getattr(function, "end_lineno", None) or function.lineno
            if function.lineno <= line <= end_line:
                found.append(function)
        found.sort(key=lambda item: item.lineno)
        return found

    def is_external(node: ast.AST) -> bool:
        for item in ast.walk(node):
            if isinstance(item, ast.Attribute) and item.attr == "argv":
                base = item.value
                if isinstance(base, ast.Name) and imported_modules.get(base.id) == "sys":
                    return True
            if isinstance(item, ast.Attribute) and item.attr == "environ":
                base = item.value
                if isinstance(base, ast.Name) and imported_modules.get(base.id) == "os":
                    return True
            if isinstance(item, ast.Attribute) and item.attr == "input":
                base = item.value
                if isinstance(base, ast.Name) and imported_modules.get(base.id) == "builtins":
                    return True
            if isinstance(item, ast.Name) and item.id in imported_names:
                module, name = imported_names[item.id]
                if (module == "sys" and name == "argv") or (module == "os" and name == "environ"):
                    return True
                if module == "builtins" and name == "input":
                    return True
            if isinstance(item, ast.Call):
                func = item.func
                if isinstance(func, ast.Name) and func.id == "input":
                    return True
                if isinstance(func, ast.Name) and func.id in imported_names:
                    module, name = imported_names[func.id]
                    if module == "os" and name == "getenv":
                        return True
                    if module == "builtins" and name == "input":
                        return True
                if isinstance(func, ast.Attribute) and func.attr == "getenv":
                    return True
                if isinstance(func, ast.Name) and func.id == "getattr" and len(item.args) >= 2:
                    base = item.args[0]
                    attr = item.args[1]
                    if isinstance(base, ast.Name) and isinstance(attr, ast.Constant):
                        module = imported_modules.get(base.id)
                        if (
                            (module == "sys" and attr.value == "argv")
                            or (module == "os" and attr.value in {"environ", "getenv"})
                            or (module == "builtins" and attr.value == "input")
                        ):
                            return True
        return False

    module_tainted: set[str] = set()
    function_tainted: dict[int, set[str]] = {id(function): set() for function in functions}
    globals_in_function: dict[int, set[str]] = {}
    nonlocals_in_function: dict[int, set[str]] = {}
    for function in functions:
        for item in ast.walk(function):
            if isinstance(item, ast.Global):
                globals_in_function.setdefault(id(function), set()).update(item.names)
            if isinstance(item, ast.Nonlocal):
                nonlocals_in_function.setdefault(id(function), set()).update(item.names)
    returns_tainted: set[int] = set()
    lambdas = [node for node in ast.walk(tree) if isinstance(node, ast.Lambda)]
    lambda_tainted: dict[int, set[str]] = {id(lam): set() for lam in lambdas}

    def context_tainted(
        chain: list[ast.FunctionDef | ast.AsyncFunctionDef], node: ast.AST | None = None,
    ) -> set[str]:
        result = set(module_tainted)
        for function in chain:
            result |= function_tainted[id(function)]
        if node is not None:
            line = getattr(node, "lineno", 0)
            for lam in lambdas:
                end_line = getattr(lam, "end_lineno", None) or lam.lineno
                if lam.lineno <= line <= end_line:
                    result |= lambda_tainted[id(lam)]
        return result

    def expr_tainted(node: ast.AST, tainted: set[str]) -> bool:
        if is_external(node):
            return True
        for item in ast.walk(node):
            if isinstance(item, ast.Name) and item.id in tainted:
                return True
            if (
                isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
                and item.func.id in by_name
                and any(id(f) in returns_tainted for f in by_name[item.func.id])
            ):
                return True
        return False

    def add_names(target: ast.AST, destination: set[str]) -> bool:
        changed = False
        for item in ast.walk(target):
            if isinstance(item, ast.Name) and item.id not in destination:
                destination.add(item.id)
                changed = True
        return changed

    for _ in range(24):
        changed = False
        # default argument values are external when they read argv/env/files/etc.
        for function in functions:
            args = function.args
            defaults = list(args.defaults)
            positional = list(args.posonlyargs) + list(args.args)
            for parameter, default in zip(positional[-len(defaults):] if defaults else [], defaults, strict=True):
                if (
                    expr_tainted(default, module_tainted)
                    and parameter.arg not in function_tainted[id(function)]
                ):
                    function_tainted[id(function)].add(parameter.arg)
                    changed = True
            for parameter, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
                if (
                    default is not None and expr_tainted(default, module_tainted)
                    and parameter.arg not in function_tainted[id(function)]
                ):
                    function_tainted[id(function)].add(parameter.arg)
                    changed = True
        # task-278: lambda defaults use the same external-default rule as defs.
        for lam in lambdas:
            lam_args = lam.args
            lam_defaults = list(lam_args.defaults)
            lam_positional = list(lam_args.posonlyargs) + list(lam_args.args)
            lam_context = context_tainted(enclosing_chain(lam), lam)
            lam_pairs = zip(
                lam_positional[-len(lam_defaults):] if lam_defaults else [], lam_defaults, strict=True,
            )
            for parameter, default in lam_pairs:
                if expr_tainted(default, lam_context) and parameter.arg not in lambda_tainted[id(lam)]:
                    lambda_tainted[id(lam)].add(parameter.arg)
                    changed = True
            for parameter, default in zip(lam_args.kwonlyargs, lam_args.kw_defaults, strict=True):
                if (
                    default is not None and expr_tainted(default, lam_context)
                    and parameter.arg not in lambda_tainted[id(lam)]
                ):
                    lambda_tainted[id(lam)].add(parameter.arg)
                    changed = True
        # return-value propagation: only direct external values (argv/env/input)
        # propagate out of a function; object constructors carrying env config
        # (e.g. duckdb.connect(config={"memory_limit": os.environ...})) are not
        # themselves an external string source.
        for function in functions:
            for item in ast.walk(function):
                if not (
                    isinstance(item, ast.Return) and item.value is not None
                    and enclosing_chain(item)[-1:] == [function]
                    and id(function) not in returns_tainted
                ):
                    continue
                value = item.value
                direct_external = False
                if isinstance(value, ast.Call):
                    func = value.func
                    if isinstance(func, ast.Name):
                        if func.id == "input" or (
                            func.id in imported_names
                            and imported_names[func.id] == ("os", "getenv")
                        ):
                            direct_external = True
                    elif isinstance(func, ast.Attribute) and func.attr == "getenv":
                        direct_external = True
                else:
                    direct_external = is_external(value)
                if direct_external:
                    returns_tainted.add(id(function))
                    changed = True
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                targets = node.targets
                value = node.value
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
                value = node.value
            elif isinstance(node, ast.For):
                targets = [node.target]
                value = node.iter
            else:
                continue
            if value is None:
                continue
            chain = enclosing_chain(node)
            context = context_tainted(chain, node)
            if not expr_tainted(value, context):
                continue
            owner = chain[-1] if chain else None
            for target in targets:
                target_names = {item.id for item in ast.walk(target) if isinstance(item, ast.Name)}
                if owner is not None and target_names & globals_in_function.get(id(owner), set()):
                    changed = add_names(target, module_tainted) or changed
                elif owner is not None and target_names & nonlocals_in_function.get(id(owner), set()):
                    for outer in chain:
                        changed = add_names(target, function_tainted[id(outer)]) or changed
                destination = module_tainted if owner is None else function_tainted[id(owner)]
                changed = add_names(target, destination) or changed
        # task-277: with/async-with optional_vars inherit taint from the context
        # expression, so handle methods (f.read().strip(), read_text, json.load)
        # remain tainted through their base name.
        for node in ast.walk(tree):
            if not isinstance(node, (ast.With, ast.AsyncWith)):
                continue
            chain = enclosing_chain(node)
            context = context_tainted(chain, node)
            owner = chain[-1] if chain else None
            for item in node.items:
                if item.optional_vars is None or not expr_tainted(item.context_expr, context):
                    continue
                target_names = {
                    child.id for child in ast.walk(item.optional_vars) if isinstance(child, ast.Name)
                }
                if owner is not None and target_names & globals_in_function.get(id(owner), set()):
                    changed = add_names(item.optional_vars, module_tainted) or changed
                elif owner is not None and target_names & nonlocals_in_function.get(id(owner), set()):
                    for outer in chain:
                        changed = add_names(item.optional_vars, function_tainted[id(outer)]) or changed
                destination = module_tainted if owner is None else function_tainted[id(owner)]
                changed = add_names(item.optional_vars, destination) or changed
        # task-278: match statement captures inherit subject taint.
        for node in ast.walk(tree):
            if not isinstance(node, ast.Match):
                continue
            chain = enclosing_chain(node)
            context = context_tainted(chain, node)
            if not expr_tainted(node.subject, context):
                continue
            owner = chain[-1] if chain else None
            for case in node.cases:
                capture_names: list[str] = []
                for pattern in ast.walk(case.pattern):
                    if isinstance(pattern, (ast.MatchAs, ast.MatchStar)) and pattern.name:
                        capture_names.append(pattern.name)
                    elif isinstance(pattern, ast.MatchMapping) and pattern.rest:
                        capture_names.append(pattern.rest)
                for capture_name in capture_names:
                    if owner is not None and capture_name in globals_in_function.get(id(owner), set()):
                        destination = module_tainted
                    else:
                        destination = module_tainted if owner is None else function_tainted[id(owner)]
                    if capture_name not in destination:
                        destination.add(capture_name)
                        changed = True
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            chain = enclosing_chain(node)
            context = context_tainted(chain, node)
            owner = chain[-1] if chain else None
            # container/attribute mutations
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {
                    "append", "extend", "insert", "update", "setdefault", "add",
                    "discard", "remove", "pop", "clear", "setattr",
                }
                and (
                    any(expr_tainted(argument, context) for argument in node.args)
                    or any(expr_tainted(keyword.value, context) for keyword in node.keywords)
                )
            ):
                destination = module_tainted if owner is None else function_tainted[id(owner)]
                changed = add_names(node.func.value, destination) or changed
            # direct function calls: propagate arguments to parameters
            if isinstance(node.func, ast.Name) and node.func.id in by_name:
                for callee in by_name[node.func.id]:
                    params = [
                        arg.arg for arg in (
                            list(callee.args.posonlyargs) + list(callee.args.args)
                            + list(callee.args.kwonlyargs)
                        )
                    ]
                    destination = function_tainted[id(callee)]
                    kwarg_name = callee.args.kwarg.arg if callee.args.kwarg is not None else None
                    vararg_name = callee.args.vararg.arg if callee.args.vararg is not None else None
                    for index, argument in enumerate(node.args):
                        is_starred = isinstance(argument, ast.Starred)
                        if is_starred and expr_tainted(argument, context):
                            for name in params:
                                if name not in destination:
                                    destination.add(name)
                                    changed = True
                            if vararg_name and vararg_name not in destination:
                                destination.add(vararg_name)
                                changed = True
                        elif index < len(params):
                            if params[index] not in destination and expr_tainted(argument, context):
                                destination.add(params[index])
                                changed = True
                        elif (
                            vararg_name and vararg_name not in destination
                            and expr_tainted(argument, context)
                        ):
                            destination.add(vararg_name)
                            changed = True
                    for keyword in node.keywords:
                        if not expr_tainted(keyword.value, context):
                            continue
                        if keyword.arg is None:
                            for name in params:
                                if name not in destination:
                                    destination.add(name)
                                    changed = True
                            if kwarg_name and kwarg_name not in destination:
                                destination.add(kwarg_name)
                                changed = True
                        elif keyword.arg in params:
                            if keyword.arg not in destination:
                                destination.add(keyword.arg)
                                changed = True
                        elif kwarg_name and kwarg_name not in destination:
                            destination.add(kwarg_name)
                            changed = True
        if not changed:
            break
    tainted_calls: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        context = context_tainted(enclosing_chain(node), node)
        if node.args:
            sql_argument = node.args[0]
        else:
            sql_argument = next(
                (keyword.value for keyword in node.keywords if keyword.arg in {"sql", "query", "statement", "script"}),
                None,
            )
        if sql_argument is not None and expr_tainted(sql_argument, context):
            tainted_calls.add(id(node))
    return tainted_calls


def _dynamic_structural_operation(marked_sql: str) -> tuple[str, str] | None:
    """task-272: fail closed on unresolved dynamic SQL *structure*.

    ``marked_sql`` keeps literal ``?`` bindings as '?' and unresolved f-string /
    concatenation / unknown-name fragments as a sentinel.  A dynamic operation,
    CTE prefix, projection, or target-table slot is never treated as a read-only
    value slot.  Returns (table, operation) when a structural slot is dynamic.
    """
    sentinel = _DYNAMIC_FRAGMENT_SENTINEL.lower()
    tokens = _sqlite_tokens(marked_sql)
    if not tokens:
        return None
    depth = 0
    depths: list[int] = []
    for token in tokens:
        if token.kind == "symbol" and token.value == ")":
            depth = max(0, depth - 1)
        depths.append(depth)
        if token.kind == "symbol" and token.value == "(":
            depth += 1
    def is_sentinel(index: int) -> bool:
        token = tokens[index]
        return depths[index] == 0 and token.kind == "word" and token.value == sentinel
    sentinel_indices = [index for index in range(len(tokens)) if is_sentinel(index)]
    if not sentinel_indices:
        return None
    def depth_zero_words() -> list[tuple[int, str]]:
        return [
            (index, token.value) for index, token in enumerate(tokens)
            if depths[index] == 0 and token.kind == "word"
        ]
    words = depth_zero_words()
    first_word = words[0][1] if words else ""
    main_verbs = {"select", "insert", "replace", "update", "delete"}
    if first_word == "with":
        main_index = next((index for index, value in words if value in main_verbs), None)
        if main_index is None or any(index < main_index for index in sentinel_indices):
            # A dynamic CTE prefix (WITH {cte} SELECT 1) or dynamic CTE operator.
            return ("<dynamic>", "execute")
    select_index = next((index for index, value in words if value == "select"), None)
    if select_index is not None:
        boundary = next(
            (
                index for index, value in words
                if index > select_index and value in {
                    "from", "where", "group", "order", "limit", "having", "union",
                    "intersect", "except", "returning",
                }
            ),
            len(tokens),
        )
        if any(select_index < index < boundary for index in sentinel_indices):
            return ("<dynamic>", "execute")
    table_words = {"from", "join", "into", "update", "delete", "table", "using"}
    clause_end = {"where", "group", "order", "limit", "having", "union", "set", "values", "on", "returning"}
    index = 0
    while index < len(words):
        if words[index][1] in table_words:
            end = index + 1
            while end < len(words) and words[end][1] not in clause_end:
                end += 1
            start_pos = words[index][0]
            end_pos = words[end][0] if end < len(words) else len(tokens)
            if any(start_pos < item < end_pos for item in sentinel_indices):
                return ("<dynamic>", "execute")
            index = end
            continue
        index += 1
    # Any remaining depth-0 dynamic token is an unresolved structural operator.
    return ("<dynamic>", "execute")

def _partial_dynamic_statement(tokens: list[_SqlToken]) -> bool:
    """task-270 C7: partially dynamic DML aimed at a covered table fails closed."""
    if not tokens or not any(token.kind == "symbol" and token.value == "?" for token in tokens):
        return False
    first_word = next((token.value for token in tokens if token.kind == "word"), "")
    if first_word in {"insert", "replace", "update", "delete"} and (
        _unsafe_dynamic_placeholder_statement(tokens)
    ):
        return True
    if first_word in {"select", "with"} and _select_dynamic_tail_unsafe(tokens):
        return True

    def covered_target(index: int) -> bool:
        if index >= len(tokens):
            return False
        if tokens[index].kind == "symbol" and tokens[index].value == "?":
            return True
        _schema, table, _next = _sql_table(tokens, index)
        return (
            table in COVERED_TABLES
            or table == "<dynamic>"
            or table.startswith(_DERIVED_PREFIX)
        )

    def has_placeholder(start: int, end: int) -> bool:
        return any(
            token.kind == "symbol" and token.value == "?"
            for token in tokens[start:end]
        )

    def insert_header_dynamic(op_index: int, prefix_start: int) -> bool:
        segment_end = op_index + 1
        while segment_end < len(tokens):
            token = tokens[segment_end]
            if token.kind == "symbol" and token.value == "(":
                break
            if token.kind == "word" and token.value in {"values", "select", "returning"}:
                break
            segment_end += 1
        start = op_index + 1
        for index in range(start, segment_end):
            token = tokens[index]
            if token.kind == "word" and token.value == "into":
                target = index + 1
                if covered_target(target) and has_placeholder(prefix_start, target):
                    return True
                break
        else:
            for index in range(start, segment_end):
                token = tokens[index]
                if token.kind == "symbol" and token.value == "?":
                    continue
                if covered_target(index):
                    return has_placeholder(prefix_start, index)
        return False

    first = tokens[0]
    if first.kind == "symbol" and first.value == "?":
        if len(tokens) < 2:
            return False
        second = tokens[1]
        if second.kind == "word":
            if second.value in {"into", "from"}:
                return covered_target(2)
            if second.value in {"insert", "replace"}:
                return insert_header_dynamic(1, 0)
            if second.value in {"update", "table"}:
                return covered_target(2)
            if second.value in {"delete", "drop", "truncate"}:
                for index in range(2, min(len(tokens), 10)):
                    token = tokens[index]
                    if token.kind == "word" and token.value in {"where", "values", "set", "select"}:
                        break
                    if token.kind == "symbol" and token.value == "?":
                        continue
                    if token.kind == "word" and token.value in {"from", "table"}:
                        if covered_target(index + 1) and has_placeholder(0, index + 1):
                            return True
                        break
                    if covered_target(index) and has_placeholder(0, index):
                        return True
                return False
            return False
        return covered_target(1)

    for index, token in enumerate(tokens):
        if (
            token.kind == "word"
            and token.value in {"insert", "replace"}
            and insert_header_dynamic(index, index + 1)
        ):
            return True

    for index, token in enumerate(tokens):
        if token.kind != "word" or token.value not in {"delete", "drop", "truncate"}:
            continue
        for cursor in range(index + 1, min(len(tokens), index + 10)):
            item = tokens[cursor]
            if item.kind == "word" and item.value in {"where", "values", "set", "select"}:
                break
            if item.kind == "symbol" and item.value == "?":
                continue
            if item.kind == "word" and item.value in {"from", "table"}:
                if covered_target(cursor + 1) and has_placeholder(0, cursor + 1):
                    return True
                break
            if covered_target(cursor) and has_placeholder(0, cursor):
                return True
    return False


def _dangerous_operations(sql: str) -> list[_DangerousOp]:
    statements: list[list[_SqlToken]] = [[]]
    for token in _sqlite_tokens(sql):
        if token.value == ";":
            statements.append([])
        else:
            statements[-1].append(token)
    result: list[_DangerousOp] = []
    for statement in statements:
        depth = 0
        for index, token in enumerate(statement):
            if token.value == "(":
                depth += 1
                continue
            if token.value == ")":
                depth = max(0, depth - 1)
                continue
            # Only a statement-level keyword is a covered write. A CTE body is
            # parenthesized, so WITH ... DELETE must still be seen at depth 0;
            # a SELECT column named update_cycle (single word token) is not.
            if token.kind != "word" or depth != 0:
                continue
            table_index: int | None = None
            operation = token.value
            if token.value == "delete" and index + 1 < len(statement):
                if statement[index + 1].value == "from":
                    table_index = index + 2
            elif token.value == "update":
                table_index = index + 1
                if statement[table_index:table_index + 1] and statement[table_index].value == "or":
                    table_index += 2
            elif token.value == "drop" and index + 1 < len(statement):
                if statement[index + 1].value == "table":
                    table_index = index + 2
                    if [item.value for item in statement[table_index:table_index + 2]] == ["if", "exists"]:
                        table_index += 2
            elif token.value == "truncate":
                table_index = index + 1
                if statement[table_index:table_index + 1] and statement[table_index].value == "table":
                    table_index += 1
            elif token.value == "insert":
                after = index + 1
                if statement[after:after + 1] and statement[after].value == "or":
                    after += 2
                if statement[after:after + 1] and statement[after].value == "into":
                    table_index = after + 1
            elif token.value == "replace" and index + 1 < len(statement):
                inserted_conflict = (
                    index >= 2
                    and statement[index - 1].value == "or"
                    and statement[index - 2].value == "insert"
                )
                if statement[index + 1].value == "into" and not inserted_conflict:
                    table_index = index + 2
            if table_index is None:
                continue
            schema, table, remainder = _sql_table(statement, table_index)
            if table == _DERIVED_PREFIX:
                has_where = any(item.kind == "word" and item.value == "where" for item in statement[remainder:])
                result.append((table, schema, has_where, operation))
                continue
            if table != "<dynamic>" and table not in COVERED_TABLES:
                continue
            if table in MAIN_TABLES and operation not in {"delete", "update"}:
                continue
            if table in COVERED_EXTRA_TABLES and operation not in {"delete", "update", "drop", "truncate"}:
                continue
            has_where = any(item.kind == "word" and item.value == "where" for item in statement[remainder:])
            result.append((table, schema, has_where, operation))
    if not result:
        for index, statement in enumerate(statements):
            if not statement:
                continue
            if (
                index > 0
                and statement[0].kind == "symbol"
                and statement[0].value == "?"
            ):
                # A later statement that begins with a runtime fragment can carry
                # arbitrary DML (e.g. SELECT 1; <rest>).
                return [("<dynamic>", "", False, "execute")]
            if _partial_dynamic_statement(statement):
                return [("<dynamic>", "", False, "execute")]
    return result


_READONLY_BANNED_WORDS = frozenset({
    "insert", "update", "delete", "drop", "create", "alter", "truncate",
    "attach", "detach", "replace", "merge", "copy", "call", "load", "install",
})
_READONLY_SQLITE_MULTI_DB_WORDS = frozenset({"attach", "detach"})


def _readonly_query_sql(value: str) -> bool:
    """A single read-only statement; a SELECT/WITH prefix alone is not enough.

    CTE-DML (WITH ... DELETE) and multi-statement payloads start with a
    harmless word, so any banned keyword anywhere fails closed.
    """
    words = [token.value for token in _sqlite_tokens(value) if token.kind == "word"]
    if not words or words[0] not in {"select", "with", "show", "explain", "pragma"}:
        return False
    if words[0] == "pragma":
        return not any(word in _READONLY_BANNED_WORDS for word in words[1:])
    return not any(word in _READONLY_BANNED_WORDS for word in words)


def _sqlite_attach_sql(value: str) -> bool:
    """ATTACH/DETACH can write another file even when main is mode=ro."""
    return any(
        token.kind == "word" and token.value in _READONLY_SQLITE_MULTI_DB_WORDS
        for token in _sqlite_tokens(value)
    )


_COHORT_SQL_KEY_COLUMNS = frozenset({"stock_code", "code", "symbol"})
_COHORT_SQL_CLAUSE_END = frozenset({"where", "group", "order", "limit", "having"})
_COHORT_SQL_FROM_END = frozenset({"where", "group", "order", "limit", "having"})


def _cohort_sql_tokens(sql: str) -> list[_SqlToken] | None:
    """Tokenize write SQL with bounded `?` / `{N}` placeholder slots.

    Strings/comments are stripped by the shared SQL lexer; placeholder count must
    match the runtime payload convention used by _payload_param_exprs.
    """
    raw = _sqlite_tokens(sql)
    tokens: list[_SqlToken] = []
    index = 0
    while index < len(raw):
        token = raw[index]
        if token.kind == "symbol" and token.value == "{":
            if (
                index + 2 < len(raw)
                and raw[index + 1].kind == "word"
                and raw[index + 1].value.isdigit()
                and raw[index + 2].kind == "symbol"
                and raw[index + 2].value == "}"
            ):
                tokens.append(_SqlToken("placeholder", "{" + raw[index + 1].value + "}"))
                index += 3
                continue
            return None
        if token.kind == "symbol" and token.value in {"?", "}"}:
            if token.value == "}":
                return None
            tokens.append(_SqlToken("placeholder", "?"))
            index += 1
            continue
        tokens.append(token)
        index += 1
    expected = len(re.findall(r"\?|\{\d+\}", sql))
    if sum(1 for token in tokens if token.kind == "placeholder") != expected:
        return None
    return tokens


def _cohort_sql_paren_end(tokens: list[_SqlToken], start: int) -> int | None:
    if start >= len(tokens) or tokens[start].value != "(":
        return None
    depth = 0
    for index in range(start, len(tokens)):
        value = tokens[index].value
        if value == "(":
            depth += 1
        elif value == ")":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _cohort_sql_strip_parens(tokens: list[_SqlToken]) -> list[_SqlToken]:
    while len(tokens) >= 2 and tokens[0].value == "(":
        end = _cohort_sql_paren_end(tokens, 0)
        if end != len(tokens):
            break
        tokens = tokens[1:-1]
    return tokens


def _cohort_sql_not_misuse(tokens: list[_SqlToken]) -> bool:
    """Only ``IS NOT NULL`` may contain NOT; inverted predicates fail closed."""
    for index, token in enumerate(tokens):
        if token.kind != "word" or token.value != "not":
            continue
        previous = tokens[index - 1].value if index > 0 else ""
        following = tokens[index + 1].value if index + 1 < len(tokens) else ""
        if previous == "is" and following == "null":
            continue
        return True
    return False


def _cohort_sql_split_and(tokens: list[_SqlToken]) -> list[list[_SqlToken]] | None:
    """Top-level AND conjuncts; any OR (at any depth) returns None."""
    conjuncts: list[list[_SqlToken]] = []
    current: list[_SqlToken] = []
    depth = 0
    for token in tokens:
        value = token.value
        if value == "(":
            depth += 1
        elif value == ")":
            depth -= 1
            if depth < 0:
                return None
        if depth == 0 and token.kind == "word" and value == "or":
            return None
        if depth == 0 and token.kind == "word" and value == "and":
            conjuncts.append(current)
            current = []
            continue
        current.append(token)
    if current:
        conjuncts.append(current)
    if any(not item for item in conjuncts):
        return None
    return conjuncts


def _cohort_sql_constant_truth(conjunct: list[_SqlToken]) -> bool:
    tokens = _cohort_sql_strip_parens(conjunct)
    if not tokens:
        return True
    if any(token.kind == "word" and token.value == "true" for token in tokens):
        return True
    identifiers = [
        token for token in tokens
        if token.kind in {"word", "name"}
        and token.value not in {"true", "false", "null"}
        and not token.value.isdigit()
    ]
    return not identifiers


def _cohort_sql_key(
    tokens: list[_SqlToken], start: int, aliases: set[str],
) -> tuple[str | None, int]:
    if start >= len(tokens) or tokens[start].kind not in {"word", "name"}:
        return None, start
    if (
        start + 2 < len(tokens)
        and tokens[start + 1].value == "."
        and tokens[start + 2].kind in {"word", "name"}
    ):
        if tokens[start].value not in aliases:
            return None, start
        return tokens[start + 2].value, start + 3
    return tokens[start].value, start + 1


def _cohort_sql_finite_indices(
    conjuncts: list[list[_SqlToken]], placeholder_ord: dict[int, int],
    aliases: set[str],
) -> set[int] | None:
    selected: set[int] = set()
    for conjunct in conjuncts:
        tokens = _cohort_sql_strip_parens(conjunct)
        if not tokens:
            continue
        if (
            tokens[0].kind == "placeholder"
            and len(tokens) >= 3
            and tokens[1].value == "="
        ):
            key_col, after = _cohort_sql_key(tokens, 2, aliases)
            # Only a protected identity column (stock_code/code/symbol) defines
            # the finite cohort; ``? = avg_volume`` / ``? = volume`` is a value
            # comparison, not a code-cohort predicate.
            if key_col in _COHORT_SQL_KEY_COLUMNS and after == len(tokens):
                ordinal = placeholder_ord.get(id(tokens[0]))
                if ordinal is None:
                    return None
                selected.add(ordinal)
            continue
        key_col, after = _cohort_sql_key(tokens, 0, aliases)
        if key_col is None or key_col not in _COHORT_SQL_KEY_COLUMNS:
            continue
        if after < len(tokens) and tokens[after].value == "=":
            rhs = _cohort_sql_strip_parens(tokens[after + 1:])
            if len(rhs) == 1 and rhs[0].kind == "placeholder":
                ordinal = placeholder_ord.get(id(rhs[0]))
                if ordinal is None:
                    return None
                selected.add(ordinal)
            continue
        if after + 1 < len(tokens) and tokens[after].value == "in" and tokens[after + 1].value == "(":
            end = _cohort_sql_paren_end(tokens, after + 1)
            if end != len(tokens):
                continue
            inner = tokens[after + 2:end - 1]
            if not inner:
                continue
            expect_placeholder = True
            valid = True
            for item in inner:
                if expect_placeholder:
                    if item.kind != "placeholder":
                        valid = False
                        break
                    ordinal = placeholder_ord.get(id(item))
                    if ordinal is None:
                        return None
                    selected.add(ordinal)
                elif item.value != ",":
                    valid = False
                    break
                expect_placeholder = not expect_placeholder
            if not valid or expect_placeholder:
                continue
    return selected or None


def _cohort_tokens_text(tokens: list[_SqlToken]) -> str:
    return " ".join(token.value for token in tokens)


def _cohort_sql_avg_not_null(
    conjunct: list[_SqlToken], aliases: set[str],
) -> bool:
    """True only for the exact ``[alias.]avg_volume IS NOT NULL`` conjunct."""
    items = _cohort_sql_strip_parens(conjunct)
    if len(items) >= 3 and items[1].value == ".":
        if items[0].value not in aliases:
            return False
        items = items[2:]
    return (
        len(items) == 4
        and items[0].kind in {"word", "name"}
        and items[0].value == "avg_volume"
        and items[1].value == "is"
        and items[2].value == "not"
        and items[3].value == "null"
    )


def _cohort_sql_has_avg_not_null(sql: str) -> bool:
    """Whether the write statement's row predicate includes avg_volume IS NOT NULL."""
    tokens = _cohort_sql_tokens(sql)
    if tokens is None:
        return False
    for index, token in enumerate(tokens):
        if token.kind in {"word", "name"} and token.value == "avg_volume":
            following = [item.value for item in tokens[index + 1:index + 4]]
            if following == ["is", "not", "null"]:
                return True
    return False


def _cohort_sql_literal_code_set(
    conjunct: list[_SqlToken], aliases: set[str],
) -> set[str] | None:
    """Constant 6-digit stock_code equality/IN set from a COPY predicate conjunct."""
    tokens = _cohort_sql_strip_parens(conjunct)
    key_col, after = _cohort_sql_key(tokens, 0, aliases)
    if key_col not in _COHORT_SQL_KEY_COLUMNS or after >= len(tokens):
        return None
    if tokens[after].value == "=":
        rhs = _cohort_sql_strip_parens(tokens[after + 1:])
        if (
            len(rhs) == 1
            and rhs[0].kind == "string"
            and re.fullmatch(r"[0-9]{6}", rhs[0].value)
        ):
            return {rhs[0].value}
        return None
    if tokens[after].value != "in" or after + 1 >= len(tokens) or tokens[after + 1].value != "(":
        return None
    end = _cohort_sql_paren_end(tokens, after + 1)
    if end != len(tokens):
        return None
    inner = tokens[after + 2:end - 1]
    if not inner:
        return None
    codes: set[str] = set()
    expect_value = True
    for item in inner:
        if expect_value:
            if item.kind != "string" or not re.fullmatch(r"[0-9]{6}", item.value):
                return None
            codes.add(item.value)
        elif item.value != ",":
            return None
        expect_value = not expect_value
    if expect_value or not codes:
        return None
    return codes


def _copy_select_predicate_facts(
    text: str,
) -> tuple[dict[str, object] | None, str | None]:
    """Prove the COPY source predicate is a bounded indicator row predicate.

    Accepted row filters only: ``[alias.]stock_code [= ? | IN (?,...)]`` with
    the placeholder(s) consumed exactly by that finite predicate, optionally
    one literal 6-digit code equality/IN (checked against the writer's literal
    set separately), and optional ``[alias.]avg_volume IS NOT NULL``.  Any OR,
    UNION/JOIN, constant-truth (e.g. ``WHERE 0`` or ``WHERE FALSE``), unknown
    conjunct, extra tail narrowing, or placeholder not consumed by the code
    predicate is Unsupported — never stripped/normalized into a bounded proof.
    """
    tokens = _cohort_sql_tokens(text)
    if tokens is None:
        return None, "unsupported: COPY predicate is not a bounded tokenizable SELECT"
    if any(token.value == ";" for token in tokens):
        return None, "unsupported: COPY source has multiple statements"
    if tokens and tokens[0].value == "(":
        end = _cohort_sql_paren_end(tokens, 0)
        if end != len(tokens):
            return None, "unsupported: COPY source parentheses are not one bounded query"
        tokens = tokens[1:-1]
    if not tokens or tokens[0].kind != "word" or tokens[0].value != "select":
        return None, "unsupported: COPY source is not a bounded SELECT"
    if _cohort_sql_not_misuse(tokens):
        return None, "unsupported: COPY source uses a non-null NOT predicate"
    for forbidden in ("or", "union", "intersect", "except", "join", "recursive"):
        if any(token.kind == "word" and token.value == forbidden for token in tokens):
            return None, f"unsupported: COPY source contains {forbidden.upper()}"
    depth = 0
    from_index: int | None = None
    for index, token in enumerate(tokens):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif depth == 0 and token.kind == "word" and token.value == "from":
            from_index = index
            break
    if from_index is None:
        return None, "unsupported: COPY source has no FROM table"
    projection = _cohort_sql_strip_parens(tokens[1:from_index])
    projection_text = "".join(token.value for token in projection)
    if projection_text not in {"*", "stock_code"} and not re.fullmatch(
        r"[a-z_][a-z0-9_]*\.\*", projection_text,
    ):
        return None, (
            f"unsupported: COPY SELECT projection {projection_text!r} is not a "
            "row snapshot of the table"
        )
    cursor = from_index + 1
    if cursor >= len(tokens) or tokens[cursor].kind not in {"word", "name"}:
        return None, "unsupported: COPY FROM table is not an identifier"
    table = tokens[cursor].value
    cursor += 1
    if table != "indicator_snapshot":
        return None, f"unsupported: COPY predicate table {table!r} is not indicator_snapshot"
    if cursor < len(tokens) and tokens[cursor].value == ".":
        return None, "unsupported: COPY source uses an unexpected extra table part"
    alias = table
    if cursor < len(tokens) and tokens[cursor].value == "as":
        cursor += 1
        if cursor >= len(tokens) or tokens[cursor].kind not in {"word", "name"}:
            return None, "unsupported: COPY source alias missing"
        alias = tokens[cursor].value
        cursor += 1
    elif (
        cursor < len(tokens)
        and tokens[cursor].kind in {"word", "name"}
        and tokens[cursor].value not in _COHORT_SQL_FROM_END
    ):
        alias = tokens[cursor].value
        cursor += 1
    if cursor >= len(tokens) or tokens[cursor].value != "where":
        return None, "unsupported: COPY source has no WHERE row predicate"
    where_index = cursor
    where_end = len(tokens)
    tail_index: int | None = None
    scan_depth = 0
    for index in range(where_index + 1, len(tokens)):
        token = tokens[index]
        if token.value == "(":
            scan_depth += 1
        elif token.value == ")":
            scan_depth -= 1
        elif scan_depth == 0 and token.kind == "word" and token.value in {
            "order", "limit", "group", "having",
        }:
            where_end = index
            tail_index = index
            break
    if tail_index is not None:
        tail = tokens[tail_index:]
        if tail[0].value != "order" or len(tail) < 3 or tail[1].value != "by":
            return None, (
                f"unsupported: COPY source tail {tail[0].value.upper()} is not a "
                "pure ORDER BY (it can narrow rows)"
            )
        if any(token.kind == "word" and token.value in {"limit", "group", "having"} for token in tail):
            return None, "unsupported: COPY source ORDER tail contains a row-narrowing clause"
    conjuncts = _cohort_sql_split_and(tokens[where_index + 1:where_end])
    if conjuncts is None:
        return None, "unsupported: COPY WHERE is not top-level AND-only"
    if any(_cohort_sql_constant_truth(item) for item in conjuncts):
        return None, "unsupported: COPY WHERE contains a constant-truth predicate (e.g. WHERE 0/FALSE)"
    placeholder_ord = {
        id(token): index
        for index, token in enumerate(item for item in tokens if item.kind == "placeholder")
    }
    aliases = {alias, table}
    finite: set[int] = set()
    literal_codes: set[str] | None = None
    avg_not_null = False
    for conjunct in conjuncts:
        if _cohort_sql_avg_not_null(conjunct, aliases):
            if avg_not_null:
                return None, "unsupported: COPY WHERE repeats avg_volume IS NOT NULL"
            avg_not_null = True
            continue
        literal = _cohort_sql_literal_code_set(conjunct, aliases)
        if literal is not None:
            if literal_codes is not None or finite:
                return None, "unsupported: COPY predicate mixes constant and parameter code predicates"
            literal_codes = literal
            continue
        selected = _cohort_sql_finite_indices([conjunct], placeholder_ord, aliases)
        if selected:
            if literal_codes is not None:
                return None, "unsupported: COPY predicate mixes constant and parameter code predicates"
            finite |= selected
            continue
        return None, (
            "unsupported: COPY WHERE conjunct "
            f"{_cohort_tokens_text(conjunct)!r} is not a proven stock_code equality/IN "
            "or avg_volume IS NOT NULL row filter"
        )
    if not finite and literal_codes is None:
        return None, "unsupported: COPY WHERE has no finite stock_code equality/IN predicate"
    all_placeholders = set(placeholder_ord.values())
    if finite != all_placeholders:
        return None, (
            "unsupported: COPY predicate has placeholder(s) not consumed by the finite "
            "stock_code equality/IN predicate"
        )
    return {
        "finite": finite,
        "literal_codes": literal_codes,
        "avg_not_null": avg_not_null,
    }, None


def _cohort_sql_projection_stock_code(
    select_tokens: list[_SqlToken], source_alias: str | None,
    source_table: str | None, source_is_subquery: bool,
) -> bool:
    items: list[list[_SqlToken]] = [[]]
    depth = 0
    for token in select_tokens:
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        if depth == 0 and token.value == ",":
            items.append([])
        else:
            items[-1].append(token)
    for item in items:
        item = _cohort_sql_strip_parens(item)
        if not item:
            continue
        if (
            len(item) >= 2
            and item[-2].kind == "word"
            and item[-2].value == "as"
            and item[-1].kind in {"word", "name"}
            and item[-1].value == "stock_code"
        ):
            item = item[:-2]
        if (
            len(item) == 1
            and item[0].kind in {"word", "name"}
            and item[0].value == "stock_code"
            and not source_is_subquery
        ):
            return True
        if (
            len(item) == 3
            and item[0].kind in {"word", "name"}
            and item[1].value == "."
            and item[2].kind in {"word", "name"}
            and item[2].value == "stock_code"
        ):
            if source_alias is not None and item[0].value == source_alias:
                return True
            if source_alias is None and not source_is_subquery and item[0].value == source_table:
                return True
    return False


def _cohort_sql_select_finite(
    tokens: list[_SqlToken], placeholder_ord: dict[int, int],
    cte_names: set[str], depth: int = 0,
) -> tuple[str | None, set[int] | None]:
    """Bounded SELECT proof: single FROM source + top-level AND-only finite predicate."""
    if depth > 4 or not tokens:
        return "unsupported: CTE SELECT depth exceeded or empty", None
    if tokens[0].kind != "word" or tokens[0].value != "select":
        return "unsupported: CTE body is not a bounded SELECT", None
    if _cohort_sql_not_misuse(tokens):
        return "unsupported: CTE body uses a non-null NOT predicate", None
    for forbidden in ("or", "union", "intersect", "except", "join", "recursive"):
        if any(token.kind == "word" and token.value == forbidden for token in tokens):
            return f"unsupported: CTE body contains {forbidden.upper()}", None
    depth_now = 0
    from_index: int | None = None
    for index, token in enumerate(tokens):
        if token.value == "(":
            depth_now += 1
        elif token.value == ")":
            depth_now -= 1
        elif depth_now == 0 and token.kind == "word" and token.value == "from":
            from_index = index
            break
    if from_index is None:
        return "unsupported: CTE body has no FROM source", None
    select_start = 2 if len(tokens) > 1 and tokens[1].value == "distinct" else 1
    select_tokens = tokens[select_start:from_index]
    cursor = from_index + 1
    if cursor >= len(tokens):
        return "unsupported: CTE body FROM is empty", None
    source_is_subquery = tokens[cursor].value == "("
    source_table: str | None = None
    sub_tokens: list[_SqlToken] = []
    if source_is_subquery:
        end = _cohort_sql_paren_end(tokens, cursor)
        if end is None:
            return "unsupported: unbounded CTE subquery parentheses", None
        sub_tokens = tokens[cursor + 1:end - 1]
        cursor = end
    else:
        if tokens[cursor].kind not in {"word", "name"}:
            return "unsupported: CTE FROM source is not an identifier", None
        source_table = tokens[cursor].value
        cursor += 1
        if cursor + 1 < len(tokens) and tokens[cursor].value == "." and tokens[cursor + 1].kind in {"word", "name"}:
            source_table = tokens[cursor + 1].value
            cursor += 2
    source_alias: str | None = None
    if cursor < len(tokens) and tokens[cursor].value == "as":
        cursor += 1
        if cursor >= len(tokens) or tokens[cursor].kind not in {"word", "name"}:
            return "unsupported: CTE FROM alias missing", None
        source_alias = tokens[cursor].value
        cursor += 1
    elif (
        cursor < len(tokens)
        and tokens[cursor].kind in {"word", "name"}
        and tokens[cursor].value not in _COHORT_SQL_FROM_END
    ):
        source_alias = tokens[cursor].value
        cursor += 1
    if cursor < len(tokens) and tokens[cursor].value not in _COHORT_SQL_FROM_END:
        return "unsupported: CTE FROM joins/multiple sources are not proven", None
    if source_is_subquery and source_alias is None:
        return "unsupported: CTE subquery source has no alias to bind projection", None
    if not source_is_subquery and source_table in cte_names:
        return "unsupported: nested CTE-to-CTE source is not proven", None
    where_index: int | None = None
    scan_depth = 0
    for index in range(cursor, len(tokens)):
        token = tokens[index]
        if token.value == "(":
            scan_depth += 1
        elif token.value == ")":
            scan_depth -= 1
        elif scan_depth == 0 and token.kind == "word" and token.value == "where":
            if where_index is not None:
                return "unsupported: CTE body has multiple top-level WHERE clauses", None
            where_index = index
    finite: set[int] | None = None
    if where_index is not None:
        where_end = len(tokens)
        scan_depth = 0
        for index in range(where_index + 1, len(tokens)):
            token = tokens[index]
            if token.value == "(":
                scan_depth += 1
            elif token.value == ")":
                scan_depth -= 1
            elif scan_depth == 0 and token.kind == "word" and token.value in {"group", "order", "limit", "having"}:
                where_end = index
                break
        conjuncts = _cohort_sql_split_and(tokens[where_index + 1:where_end])
        if conjuncts is None:
            return "unsupported: CTE WHERE is not top-level AND-only", None
        if any(_cohort_sql_constant_truth(item) for item in conjuncts):
            return "unsupported: CTE WHERE contains a constant-truth predicate", None
        aliases = {source_alias} if source_alias else set()
        finite = _cohort_sql_finite_indices(conjuncts, placeholder_ord, aliases)
    if not _cohort_sql_projection_stock_code(select_tokens, source_alias, source_table, source_is_subquery):
        return "unsupported: CTE projection does not expose source stock_code", None
    sub_finite: set[int] | None = None
    if source_is_subquery:
        problem, sub_finite = _cohort_sql_select_finite(sub_tokens, placeholder_ord, cte_names, depth + 1)
        if problem is not None:
            return problem, None
    selected = set(finite or set()) | set(sub_finite or set())
    if not selected:
        return "unsupported: CTE source has no finite stock_code parameter predicate", None
    return None, selected


def _cohort_sql_update_header(
    tokens: list[_SqlToken],
) -> tuple[str | None, str | None, int]:
    """Parse ``UPDATE [target] [AS alias] SET``; return (table, alias, set_index)."""
    if len(tokens) < 4 or tokens[0].kind != "word" or tokens[0].value != "update":
        return None, None, 0
    cursor = 1
    if tokens[cursor].kind not in {"word", "name"}:
        return None, None, 0
    table = tokens[cursor].value
    cursor += 1
    if cursor < len(tokens) and tokens[cursor].value == "or":
        return None, None, 0
    alias = table
    if cursor < len(tokens) and tokens[cursor].value == "as":
        cursor += 1
        if cursor >= len(tokens) or tokens[cursor].kind not in {"word", "name"}:
            return None, None, 0
        alias = tokens[cursor].value
        cursor += 1
    elif (
        cursor < len(tokens)
        and tokens[cursor].kind in {"word", "name"}
        and tokens[cursor].value != "set"
    ):
        alias = tokens[cursor].value
        cursor += 1
    if cursor >= len(tokens) or tokens[cursor].kind != "word" or tokens[cursor].value != "set":
        return None, None, 0
    return table, alias, cursor + 1


def _bounded_cohort_write_sql(sql: str) -> tuple[str | None, set[int] | None, bool]:
    """Prove a write SQL touches only a finite stock_code parameter cohort.

    Returns (problem, selected_parameter_indices, is_cte). CTE updates are only
    accepted for the real ``indicator_snapshot`` target with one exact CTE source,
    a top-level AND join on target.source ``stock_code``, and the finite predicate
    inside that same CTE source projection. Everything else is unsupported.
    """
    tokens = _cohort_sql_tokens(sql)
    if not tokens:
        return "unsupported: write SQL is not a bounded tokenizable statement", None, False
    if any(token.value == ";" for token in tokens):
        return "unsupported: write SQL has multiple statements", None, False
    if _cohort_sql_not_misuse(tokens):
        return "unsupported: write SQL uses a non-null NOT predicate", None, False
    for forbidden in ("or", "union", "intersect", "except", "join", "recursive"):
        if any(token.kind == "word" and token.value == forbidden for token in tokens):
            return f"unsupported: write SQL contains {forbidden.upper()}", None, False
    placeholder_ord = {
        id(token): index
        for index, token in enumerate(item for item in tokens if item.kind == "placeholder")
    }
    if tokens[0].kind != "word" or tokens[0].value not in {"with", "update"}:
        return "unsupported: write SQL is not an UPDATE statement", None, False
    is_cte = tokens[0].value == "with"
    if is_cte:
        if len(tokens) < 2 or tokens[1].kind not in {"word", "name"}:
            return "unsupported: WITH statement has no CTE name", None, True
        cursor = 1
        ctes: dict[str, list[_SqlToken]] = {}
        while True:
            if cursor >= len(tokens) or tokens[cursor].kind not in {"word", "name"}:
                return "unsupported: malformed CTE definition", None, True
            name = tokens[cursor].value
            cursor += 1
            if cursor < len(tokens) and tokens[cursor].value == "(":
                end = _cohort_sql_paren_end(tokens, cursor)
                if end is None:
                    return "unsupported: malformed CTE column list", None, True
                cursor = end
            if cursor >= len(tokens) or tokens[cursor].kind != "word" or tokens[cursor].value != "as":
                return "unsupported: CTE definition lacks AS", None, True
            cursor += 1
            if cursor >= len(tokens) or tokens[cursor].value != "(":
                return "unsupported: CTE definition lacks bounded body", None, True
            end = _cohort_sql_paren_end(tokens, cursor)
            if end is None or end - cursor <= 2:
                return "unsupported: CTE definition body is empty/unbalanced", None, True
            if name in ctes:
                return "unsupported: duplicate CTE name", None, True
            ctes[name] = tokens[cursor + 1:end - 1]
            cursor = end
            if cursor < len(tokens) and tokens[cursor].value == ",":
                cursor += 1
                if len(ctes) >= 16:
                    return "unsupported: too many CTEs", None, True
                continue
            break
        main = tokens[cursor:]
        if not main or main[0].kind != "word" or main[0].value != "update":
            return "unsupported: WITH statement has no bounded UPDATE tail", None, True
    else:
        ctes = {}
        main = tokens
    table, target_alias, set_start = _cohort_sql_update_header(main)
    if table is None or target_alias is None:
        return "unsupported: write SQL UPDATE header is not bounded", None, is_cte
    if table != "indicator_snapshot":
        return f"unsupported: cohort write target {table} is not indicator_snapshot", None, is_cte
    if not is_cte:
        if any(token.kind == "word" and token.value == "from" for token in main):
            return "unsupported: non-CTE UPDATE with FROM/JOIN is not a finite cohort", None, False
        where_index: int | None = None
        scan_depth = 0
        for index in range(set_start, len(main)):
            token = main[index]
            if token.value == "(":
                scan_depth += 1
            elif token.value == ")":
                scan_depth -= 1
            elif scan_depth == 0 and token.kind == "word" and token.value == "where":
                if where_index is not None:
                    return "unsupported: UPDATE has multiple top-level WHERE clauses", None, False
                where_index = index
        if where_index is None:
            return "unsupported: UPDATE has no stock_code WHERE predicate", None, False
        conjuncts = _cohort_sql_split_and(main[where_index + 1:])
        if conjuncts is None:
            return "unsupported: UPDATE WHERE is not top-level AND-only", None, False
        if any(_cohort_sql_constant_truth(item) for item in conjuncts):
            return "unsupported: UPDATE WHERE contains a constant-truth predicate", None, False
        selected = _cohort_sql_finite_indices(
            conjuncts, placeholder_ord, {target_alias, table},
        )
        if not selected:
            return "unsupported: UPDATE has no finite stock_code parameter predicate", None, False
        return None, selected, False
    # CTE UPDATE: exactly one FROM source, which must be one of the CTEs.
    from_indices: list[int] = []
    scan_depth = 0
    for index in range(set_start, len(main)):
        token = main[index]
        if token.value == "(":
            scan_depth += 1
        elif token.value == ")":
            scan_depth -= 1
        elif scan_depth == 0 and token.kind == "word" and token.value == "from":
            from_indices.append(index)
    if len(from_indices) != 1:
        return "unsupported: CTE UPDATE needs exactly one top-level FROM source", None, True
    from_index = from_indices[0]
    source_cursor = from_index + 1
    if source_cursor >= len(main) or main[source_cursor].kind not in {"word", "name"}:
        return "unsupported: CTE UPDATE FROM source is not an identifier", None, True
    source_name = main[source_cursor].value
    source_cursor += 1
    source_alias = source_name
    if source_cursor < len(main) and main[source_cursor].value == "as":
        source_cursor += 1
        if source_cursor >= len(main) or main[source_cursor].kind not in {"word", "name"}:
            return "unsupported: CTE UPDATE source alias missing", None, True
        source_alias = main[source_cursor].value
        source_cursor += 1
    elif (
        source_cursor < len(main)
        and main[source_cursor].kind in {"word", "name"}
        and main[source_cursor].value != "where"
    ):
        source_alias = main[source_cursor].value
        source_cursor += 1
    if source_cursor >= len(main) or main[source_cursor].value != "where":
        return "unsupported: CTE UPDATE outer WHERE is missing or joined to multiple sources", None, True
    if source_name not in ctes:
        return "unsupported: CTE UPDATE source is not a defined CTE projection", None, True
    where_tokens = main[source_cursor + 1:]
    if any(token.kind == "word" and token.value == "where" for token in where_tokens):
        return "unsupported: CTE UPDATE has nested/extra outer WHERE", None, True
    outer_conjuncts = _cohort_sql_split_and(where_tokens)
    if outer_conjuncts is None:
        return "unsupported: CTE UPDATE outer WHERE is not top-level AND-only", None, True
    if any(_cohort_sql_constant_truth(item) for item in outer_conjuncts):
        return "unsupported: CTE UPDATE outer WHERE contains a constant-truth predicate", None, True
    def _is_join_conjunct(conjunct: list[_SqlToken]) -> bool:
        items = _cohort_sql_strip_parens(conjunct)
        if len(items) != 7 or items[1].value != "." or items[3].value != "=" or items[5].value != ".":
            return False
        if items[2].value != "stock_code" or items[6].value != "stock_code":
            return False
        pair = (items[0].value, items[4].value)
        return pair in {
            (target_alias, source_alias),
            (source_alias, target_alias),
        }
    if not any(_is_join_conjunct(item) for item in outer_conjuncts):
        return (
            f"unsupported: CTE UPDATE outer join does not tie {target_alias}.stock_code "
            f"to {source_alias}.stock_code (incomplete join / different cohort)"
        ), None, True
    problem, cte_indices = _cohort_sql_select_finite(
        ctes[source_name], placeholder_ord, set(ctes), 0,
    )
    if problem is not None:
        return f"unsupported: CTE source {source_name} is not finite: {problem}", None, True
    outer_indices = _cohort_sql_finite_indices(
        outer_conjuncts, placeholder_ord, {target_alias, table, source_alias},
    )
    selected = set(cte_indices or set()) | set(outer_indices or set())
    if not selected:
        return "unsupported: CTE UPDATE has no finite stock_code parameter predicate", None, True
    return None, selected, True


def _static_string_skeleton(node: ast.expr) -> str | None:
    """Literal parts of a string expression; unknown inserts become '?'."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                parts.append("?")
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _static_string_skeleton(node.left)
        right = _static_string_skeleton(node.right)
        if left is None or right is None:
            return None
        return left + right
    return None


def _readonly_connect_kind(node: ast.expr, aliases: dict[str, str]) -> str:
    """Prove a literal engine-enforced read-only connection, never by a name."""
    if not isinstance(node, ast.Call) or not node.args:
        return ""
    call_name = _call_name(node.func, aliases)
    if call_name == "duckdb.connect":
        read_only = next((keyword for keyword in node.keywords if keyword.arg == "read_only"), None)
        if (
            read_only is not None
            and isinstance(read_only.value, ast.Constant)
            and read_only.value.value is True
            and not any(keyword.arg is None for keyword in node.keywords)
        ):
            return "duckdb.connect(read_only=True)"
        return ""
    if call_name == "sqlite3.connect":
        uri = next((keyword for keyword in node.keywords if keyword.arg == "uri"), None)
        if uri is None or not (isinstance(uri.value, ast.Constant) and uri.value.value is True):
            return ""
        skeleton = _static_string_skeleton(node.args[0])
        if skeleton is None or not skeleton.startswith("file:"):
            return ""
        modes = re.findall(r"[?&]mode=(rwc|rw|ro|memory)(?=&|$|#)", skeleton)
        if modes != ["ro"]:
            return ""
        return "sqlite3.connect(mode=ro, uri=True)"
    return ""


# --------------------------------------------------------------------------- #
# guard helpers recognized from their bodies, not their names
# --------------------------------------------------------------------------- #
def _literal_returns(function: ast.FunctionDef, consts: dict[str, object]) -> list[int] | None:
    values: list[int] = []
    for node in ast.walk(function):
        if isinstance(node, ast.Return):
            value = _const_value(node.value, consts) if node.value is not None else _UNKNOWN
            if not isinstance(value, int) or isinstance(value, bool):
                return None
            values.append(value)
    return values


def _permission_flag(node: ast.AST, parameters: frozenset[str]) -> tuple[str, bool] | None:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _permission_flag(node.operand, parameters)
        return (inner[0], not inner[1]) if inner else None
    if isinstance(node, ast.Call) and _call_name(node).rsplit(".", 1)[-1] in _LOCK_PROBES:
        return "locked", True
    if (
        isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
        and node.value.id in parameters and node.attr.lower() in _GUARD_NAMES
    ):
        return f"{node.value.id}.{node.attr.lower()}", True
    if isinstance(node, ast.Name) and node.id in parameters and node.id in _GUARD_NAMES:
        return node.id, True
    return None


def _permission_outcome(
    statements: list[ast.stmt], consts: dict[str, object],
    parameters: frozenset[str], flag: str, enabled: bool,
) -> int | None:
    if not statements:
        return None
    for index, statement in enumerate(statements):
        if isinstance(statement, ast.Raise):
            return 1
        if isinstance(statement, ast.Return):
            if statement.value is None:
                return None
            value = _const_value(statement.value, consts)
            return value if type(value) is int else None
        if not isinstance(statement, ast.If):
            continue
        rest = statements[index + 1:]
        test = _permission_flag(statement.test, parameters)
        if test is not None and test[0] == flag:
            selected = statement.body if test[1] == enabled else statement.orelse
            return _permission_outcome([*selected, *rest], consts, parameters, flag, enabled)
        left = _permission_outcome([*statement.body, *rest], consts, parameters, flag, enabled)
        right = _permission_outcome([*statement.orelse, *rest], consts, parameters, flag, enabled)
        if left is None or right is None or left != right:
            return None
        return left
    return None


def _guard_helper_functions(tree: ast.Module, consts: dict[str, object]) -> frozenset[str]:
    helpers: set[str] = set()
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        parameters = frozenset(argument.arg for argument in function.args.args)
        flags = {
            match[0]
            for node in ast.walk(function)
            if isinstance(node, (ast.If, ast.While))
            for match in [_permission_flag(node.test, parameters)]
            if match is not None
        }
        for flag in flags:
            enabled = flag != "dry_run" and not flag.endswith(".dry_run")
            allowed = _permission_outcome(function.body, consts, parameters, flag, enabled)
            refused = _permission_outcome(function.body, consts, parameters, flag, not enabled)
            if allowed == 0 and refused is not None and refused != 0:
                helpers.add(function.name)
                break
    return frozenset(helpers)


def _none_rejecting_functions(tree: ast.Module) -> frozenset[str]:
    result: set[str] = set()
    for function in [node for node in tree.body if isinstance(node, ast.FunctionDef)]:
        has_none = False
        has_other = False
        for node in ast.walk(function):
            if isinstance(node, ast.Return):
                if node.value is None or (isinstance(node.value, ast.Constant) and node.value.value is None):
                    has_none = True
                else:
                    has_other = True
        if has_none and has_other:
            result.add(function.name)
    return frozenset(result)


#: Content identity of the independent-reviewed scripts/_maintenance_safety.py.
#: This is NOT a filename/function allowlist: any byte deviation from the reviewed
#: helper code invalidates its coverage-guard / backup / lock proofs fail closed.
#: A legitimate helper change must update this digest in the same reviewed change.
_TRUSTED_HELPER_SHA256 = "3EFE593BB474E455FFD9E9337C0F389D7416CA82D9769EC06BAAAF059E81462E"
_HELPER_MARKER_FUNCTIONS = frozenset({
    "require_update_backup_coverage", "_coverage_query",
    "_coverage_parse_bounded_update", "_validate_coverage_backup_schema",
})


def _helper_content_digest(data: bytes) -> str:
    # A text copy made through read_text/write_text on Windows gains CRLF; normalize
    # line endings before hashing so only real content changes alter identity.
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(normalized).hexdigest().upper()


def _helper_like_tree(tree: ast.Module, path: Path | None = None) -> bool:
    names = {
        node.name for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    return bool(names & _HELPER_MARKER_FUNCTIONS) or (
        path is not None
        and (
            path.name == "_maintenance_safety.py"
            or (path.name == "__init__.py" and path.parent.name == "_maintenance_safety")
        )
    )


# Every file name that Python could import as ``_maintenance_safety`` or
# ``scripts._maintenance_safety`` from the scanned root/import ancestry.
_HELPER_RELATIVE_CANDIDATES = (
    ("_maintenance_safety.py",),
    ("_maintenance_safety", "__init__.py"),
    ("scripts", "_maintenance_safety.py"),
    ("scripts", "_maintenance_safety", "__init__.py"),
    ("scripts", "scripts", "_maintenance_safety.py"),
    ("scripts", "scripts", "_maintenance_safety", "__init__.py"),
)
# A nested ``scripts/scripts`` package makes ``scripts`` resolve to that package
# instead of the reviewed namespace helper siblings (round-4 shadow package).
_HELPER_SHADOW_PACKAGE_MARKERS = (
    ("scripts", "scripts", "__init__.py"),
)


def _helper_importing_tree(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module in {"_maintenance_safety", "scripts._maintenance_safety"}:
                return True
            if node.module == "scripts" and any(item.name == "_maintenance_safety" for item in node.names):
                return True
        elif isinstance(node, ast.Import):
            if any(item.name in {"_maintenance_safety", "scripts._maintenance_safety"} for item in node.names):
                return True
    return False


def _eval_path_expr(
    node: ast.expr, path: Path, tree: ast.Module, seen: frozenset[str] = frozenset(),
) -> Path | None:
    """Resolve a bounded path expression against this script's real __file__."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return Path(node.value)
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return path
        if node.id in seen:
            return None
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                if any(isinstance(target, ast.Name) and target.id == node.id for target in statement.targets):
                    resolved = _eval_path_expr(statement.value, path, tree, seen | {node.id})
                    if resolved is not None:
                        return resolved
            elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.target.id == node.id and statement.value is not None:
                resolved = _eval_path_expr(statement.value, path, tree, seen | {node.id})
                if resolved is not None:
                    return resolved
        return None
    if isinstance(node, ast.Attribute):
        if node.attr == "parent":
            base = _eval_path_expr(node.value, path, tree, seen)
            return base.parent if base is not None else None
        if node.attr in {"resolve", "absolute"}:
            return _eval_path_expr(node.value, path, tree, seen)
        return None
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
        base = _eval_path_expr(node.value.value, path, tree, seen)
        index = node.slice
        if base is not None and isinstance(index, ast.Constant) and isinstance(index.value, int) and 0 <= index.value < len(base.parents):
            return base.parents[index.value]
        return None
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in {"str", "Path"} and len(node.args) == 1:
            return _eval_path_expr(node.args[0], path, tree, seen)
        if isinstance(func, ast.Attribute) and func.attr in {"resolve", "absolute"}:
            return _eval_path_expr(func.value, path, tree, seen)
        if isinstance(func, ast.Attribute) and func.attr == "as_posix":
            return _eval_path_expr(func.value, path, tree, seen)
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
        left = _eval_path_expr(node.left, path, tree, seen)
        if left is not None:
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
                return left / node.right.value
            right_value = _eval_path_expr(node.right, path, tree, seen)
            if right_value is not None:
                return left / str(right_value)
        return None
    return None


def _sys_import_aliases(tree: ast.Module) -> tuple[set[str], set[str], set[str]]:
    """Resolve import aliases for sys.path / sys.modules (task-275)."""
    sys_aliases = {"sys"}
    path_names: set[str] = set()
    modules_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name == "sys":
                    sys_aliases.add(item.asname or item.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "sys":
            for item in node.names:
                local = item.asname or item.name
                if item.name == "path":
                    path_names.add(local)
                elif item.name == "modules":
                    modules_names.add(local)
    return sys_aliases, path_names, modules_names


def _is_sys_attr_expr(expr: ast.expr, attr: str, sys_aliases: set[str], local_names: set[str]) -> bool:
    if isinstance(expr, ast.Name) and expr.id in local_names:
        return True
    if isinstance(expr, ast.Attribute) and expr.attr == attr:
        value = expr.value
        if isinstance(value, ast.Name) and value.id in sys_aliases:
            return True
    # getattr(sys, "path") / getattr(s, "modules") — fail-closed is also
    # reported separately for helper importers; this keeps sys.path evaluation
    # consistent.
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "getattr"
        and len(expr.args) >= 2
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in sys_aliases
        and isinstance(expr.args[1], ast.Constant)
        and expr.args[1].value == attr
    )


def _sys_path_bases(tree: ast.Module, path: Path) -> tuple[list[Path], list[str]]:
    """Statically evaluate sys.path.insert/append/extend/slice/index targets (task-275)."""
    sys_aliases, path_names, _modules_names = _sys_import_aliases(tree)
    path_names = set(path_names)

    def _is_path_expr(expr: ast.AST) -> bool:
        if _is_sys_attr_expr(expr, "path", sys_aliases, path_names):
            return True
        if isinstance(expr, ast.Subscript):
            return _is_path_expr(expr.value)
        if isinstance(expr, ast.IfExp):
            return _is_path_expr(expr.body) or _is_path_expr(expr.orelse)
        if isinstance(expr, ast.BoolOp):
            return any(_is_path_expr(value) for value in expr.values)
        if isinstance(expr, ast.NamedExpr):
            return _is_path_expr(expr.value)
        return False

    def _path_contains(expr: ast.AST) -> bool:
        if _is_path_expr(expr):
            return True
        if isinstance(expr, ast.Name):
            return expr.id in path_names
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return any(_path_contains(element) for element in expr.elts)
        if isinstance(expr, ast.Dict):
            return any(value is not None and _path_contains(value) for value in expr.values)
        if isinstance(expr, ast.Subscript):
            return _path_contains(expr.value)
        if isinstance(expr, ast.IfExp):
            return _path_contains(expr.body) or _path_contains(expr.orelse)
        if isinstance(expr, ast.BoolOp):
            return any(_path_contains(value) for value in expr.values)
        if isinstance(expr, ast.NamedExpr):
            return _path_contains(expr.value)
        return False

    # task-276/278: follow assignment aliases, tuple/list unpack, dict/list
    # container membership and simple iteration aliases of sys.path.
    changed_alias = True
    while changed_alias:
        changed_alias = False
        for alias_node in ast.walk(tree):
            if isinstance(alias_node, ast.Assign):
                alias_targets = list(alias_node.targets)
                alias_value = alias_node.value
            elif isinstance(alias_node, ast.AnnAssign) and alias_node.value is not None:
                alias_targets = [alias_node.target]
                alias_value = alias_node.value
            elif isinstance(alias_node, ast.For) and isinstance(alias_node.target, ast.Name):
                if _path_contains(alias_node.iter) and alias_node.target.id not in path_names:
                    path_names.add(alias_node.target.id)
                    changed_alias = True
                continue
            elif isinstance(alias_node, ast.NamedExpr) and isinstance(alias_node.target, ast.Name):
                if _path_contains(alias_node.value) and alias_node.target.id not in path_names:
                    path_names.add(alias_node.target.id)
                    changed_alias = True
                continue
            else:
                continue
            if not _path_contains(alias_value):
                continue
            for alias_target in alias_targets:
                if isinstance(alias_target, ast.Name):
                    if alias_target.id not in path_names:
                        path_names.add(alias_target.id)
                        changed_alias = True
                elif isinstance(alias_target, (ast.Tuple, ast.List)):
                    values = (
                        alias_value.elts
                        if isinstance(alias_value, (ast.Tuple, ast.List))
                        else None
                    )
                    if values is not None and len(values) == len(alias_target.elts):
                        for tgt, val in zip(alias_target.elts, values, strict=True):
                            if (
                                isinstance(tgt, ast.Name)
                                and _path_contains(val) and tgt.id not in path_names
                            ):
                                path_names.add(tgt.id)
                                changed_alias = True
                            elif (
                                isinstance(tgt, ast.Starred)
                                and isinstance(tgt.value, ast.Name)
                                and _path_contains(val) and tgt.value.id not in path_names
                            ):
                                path_names.add(tgt.value.id)
                                changed_alias = True
                    else:
                        for sub_target in ast.walk(alias_target):
                            if isinstance(sub_target, ast.Name) and sub_target.id not in path_names:
                                path_names.add(sub_target.id)
                                changed_alias = True
                elif (
                    isinstance(alias_target, ast.Subscript)
                    and isinstance(alias_target.value, ast.Name)
                    and alias_target.value.id not in path_names
                ):
                    path_names.add(alias_target.value.id)
                    changed_alias = True
    bases: list[Path] = []
    problems: list[str] = []
    for_bindings: dict[str, list[ast.expr]] = {}
    for for_node in ast.walk(tree):
        if (
            isinstance(for_node, ast.For)
            and isinstance(for_node.target, ast.Name)
            and isinstance(for_node.iter, (ast.List, ast.Tuple))
        ):
            for_bindings[for_node.target.id] = list(for_node.iter.elts)
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            if _is_path_expr(func.value):
                if func.attr == "insert" and len(node.args) >= 2:
                    targets.append(node.args[1])
                elif func.attr in {"append", "extend"} and node.args:
                    targets.append(node.args[0])
                else:
                    problems.append(f"dynamic sys.path mutation at line {node.lineno}")
                    continue
        elif isinstance(node, ast.AugAssign):
            target = node.target
            if _is_path_expr(target):
                targets.append(node.value)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute) and _is_path_expr(target)
                ) or (
                    isinstance(target, ast.Subscript) and _is_path_expr(target.value)
                ):
                    targets.append(node.value)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_path_expr(target.value):
                    problems.append(f"del sys.path mutation at line {node.lineno}")
            continue
        if not targets:
            continue
        for target in targets:
            items = target.elts if isinstance(target, (ast.List, ast.Tuple)) else [target]
            for item in items:
                candidates_eval = [item]
                resolved = _eval_path_expr(item, path, tree)
                if resolved is None and isinstance(item, ast.Name) and item.id in for_bindings:
                    candidates_eval = for_bindings[item.id]
                    resolved = []
                if resolved is None:
                    problems.append(f"dynamic sys.path target at line {node.lineno}")
                elif isinstance(resolved, Path):
                    if not resolved.is_absolute():
                        resolved = (path.parent / resolved).resolve()
                    bases.append(resolved)
                else:
                    for bound in candidates_eval:
                        bound_value = _eval_path_expr(bound, path, tree)
                        if bound_value is None:
                            problems.append(f"dynamic sys.path target at line {node.lineno}")
                        else:
                            if not bound_value.is_absolute():
                                bound_value = (path.parent / bound_value).resolve()
                            bases.append(bound_value)
    return bases, problems


def _unsafe_dynamic_helper_import(tree: ast.Module) -> str:
    """task-274/275/276: helper-importing scripts may not manipulate import machinery."""
    sys_aliases, _path_names, modules_names = _sys_import_aliases(tree)
    builtins_aliases = {"builtins", "__builtins__"}
    builtins_import_names: set[str] = set()
    runpy_imported = False
    for scan_node in ast.walk(tree):
        if isinstance(scan_node, ast.Import):
            for item in scan_node.names:
                if item.name == "builtins":
                    builtins_aliases.add(item.asname or item.name)
                if item.name == "runpy" or item.name.startswith("runpy."):
                    runpy_imported = True
        elif isinstance(scan_node, ast.ImportFrom):
            if scan_node.module == "builtins":
                for item in scan_node.names:
                    if item.name == "__import__":
                        builtins_import_names.add(item.asname or item.name)
            if scan_node.module == "runpy" or (scan_node.module or "").startswith("runpy."):
                runpy_imported = True
    if runpy_imported:
        return "runpy dynamic import at line 0"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "modules":
            value = node.value
            if isinstance(value, ast.Name) and value.id in sys_aliases:
                return f"sys.modules reference at line {getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Name) and node.id in modules_names:
            return f"sys.modules reference at line {getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Name) and node.id == "__builtins__":
            return f"__builtins__ reference at line {getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Attribute) and node.attr == "__import__":
            value = node.value
            if isinstance(value, ast.Name) and value.id in builtins_aliases:
                return f"builtins.__import__ reference at line {getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Attribute) and node.attr == "__dict__":
            value = node.value
            if isinstance(value, ast.Name) and (value.id in sys_aliases or value.id in builtins_aliases):
                return f"reflection __dict__ reference at line {getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Name) and node.id in builtins_import_names:
            return f"builtins.__import__ name {node.id!r} at line {getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name == "importlib" or item.name.startswith("importlib."):
                    return f"importlib import at line {node.lineno}"
        if isinstance(node, ast.ImportFrom):
            if node.module == "importlib" or (node.module or "").startswith("importlib."):
                return f"importlib import at line {node.lineno}"
            if any(item.name == "importlib" for item in node.names):
                return f"importlib import at line {node.lineno}"
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "__import__":
                return f"__import__ call at line {node.lineno}"
            if isinstance(func, ast.Name) and func.id in {"exec", "eval"}:
                return f"dynamic {func.id} call at line {node.lineno}"
            if (
                isinstance(func, ast.Name) and func.id == "vars" and node.args
                and isinstance(node.args[0], ast.Name)
                and (node.args[0].id in sys_aliases or node.args[0].id in builtins_aliases)
            ):
                return f"vars(sys/builtins) reference at line {node.lineno}"
            if isinstance(func, ast.Name) and func.id == "getattr" and len(node.args) >= 2:
                base = node.args[0]
                attr = node.args[1]
                if isinstance(base, ast.Name) and isinstance(attr, ast.Constant):
                    if base.id in sys_aliases and attr.value in {"path", "modules", "__dict__"}:
                        return f"getattr(sys, {attr.value!r}) at line {node.lineno}"
                    if base.id in builtins_aliases and attr.value in {"__import__", "__dict__"}:
                        return f"getattr(builtins, {attr.value!r}) at line {node.lineno}"
            if isinstance(func, ast.Name) and func.id in {
                "import_module", "spec_from_file_location", "module_from_spec",
                "exec_module", "load_module", "find_spec", "SourceFileLoader",
                "run_path", "run_module",
            }:
                return f"dynamic import call {func.id} at line {node.lineno}"
            if isinstance(func, ast.Attribute) and func.attr in {
                "import_module", "spec_from_file_location", "module_from_spec",
                "exec_module", "load_module", "find_spec", "SourceFileLoader",
                "run_path", "run_module",
            }:
                return f"dynamic import call {func.attr} at line {node.lineno}"
    return ""


def _helper_identity_status(path: Path, root: Path, tree: ast.Module) -> tuple[bool, str]:
    """Return (trusted, note) for the complete runtime-importable helper set."""
    helper_like = _helper_like_tree(tree, path)
    path = path.resolve()
    root = root.resolve()
    local_project = (root.parent if root.name == "scripts" else root).resolve()
    helper_importing = _helper_importing_tree(tree)
    extra_bases, path_problems = _sys_path_bases(tree, path)
    allowed_roots = [root, local_project, PROJECT_ROOT.resolve(), *list(path.parents)[:3]]
    def _within_allowed(base: Path) -> bool:
        for allowed in allowed_roots:
            try:
                base.resolve().relative_to(allowed.resolve())
                return True
            except ValueError:
                continue
        return False
    if helper_importing:
        outside = [str(base) for base in extra_bases if not _within_allowed(base)]
        if outside:
            path_problems.append("sys.path target outside canonical project: " + ", ".join(outside))
        dynamic_import = _unsafe_dynamic_helper_import(tree)
        if dynamic_import:
            path_problems.append(dynamic_import)
    else:
        extra_bases = [base for base in extra_bases if _within_allowed(base)]
    if helper_importing and path_problems:
        return False, (
            "helper import ancestry unresolved: " + "; ".join(path_problems)
            + "; coverage guard/backup/lock proofs fail closed"
        )
    raw_bases: list[Path] = []
    for base in [path.parent, *extra_bases, root, local_project]:
        if all(base.resolve() != known.resolve() for known in raw_bases):
            raw_bases.append(base)
    stoppers = {root, local_project}
    for ancestor in [path.parent, *path.parent.parents]:
        if all(ancestor.resolve() != known.resolve() for known in raw_bases):
            raw_bases.append(ancestor)
        if ancestor.resolve() in stoppers:
            break
    bases = raw_bases
    found: dict[Path, Path] = {}
    for base in bases:
        for parts in _HELPER_RELATIVE_CANDIDATES:
            candidate = base.joinpath(*parts)
            if candidate.is_file():
                found.setdefault(candidate.resolve(), candidate)
    if helper_like and path.is_file():
        found.setdefault(path.resolve(), path)
    ambiguity: list[str] = []
    for base in bases:
        for parts in (("scripts", "__init__.py"), ("scripts", "scripts", "__init__.py")):
            candidate = base.joinpath(*parts)
            if candidate.is_file():
                ambiguity.append(str(candidate))
    if not found and not helper_like:
        for parts in _HELPER_RELATIVE_CANDIDATES:
            candidate = PROJECT_ROOT.joinpath(*parts)
            if candidate.is_file():
                found.setdefault(candidate.resolve(), candidate)
        for parts in (("scripts", "__init__.py"), ("scripts", "scripts", "__init__.py")):
            candidate = PROJECT_ROOT.joinpath(*parts)
            if candidate.is_file():
                ambiguity.append(str(candidate))
    if ambiguity:
        return False, (
            "helper import ambiguity: package/script shadow layout at "
            f"{', '.join(sorted(set(ambiguity)))}; coverage guard/backup/lock proofs fail closed"
        )
    if len(found) > 1:
        return False, (
            f"helper import ambiguity: {len(found)} runtime-importable helper candidates "
            f"{', '.join(str(item) for item in sorted(found.values()))}; "
            "multiple candidates fail closed"
        )
    if not found:
        return False, (
            "helper integrity unavailable: canonical _maintenance_safety.py not found at "
            f"{root} or project scripts/; coverage guard/backup/lock proofs fail closed"
        )
    candidate = next(iter(found.values()))
    digest = _helper_content_digest(candidate.read_bytes())
    if digest == _TRUSTED_HELPER_SHA256:
        return True, f"reviewed helper identity sha256={digest[:16]}… candidates={len(found)}"
    return False, (
        "helper integrity mismatch: canonical _maintenance_safety.py must match the "
        f"reviewed sha256 {_TRUSTED_HELPER_SHA256}; actual {digest} at "
        f"{candidate}; coverage guard/backup/lock proofs fail closed"
    )


def _imported_guard_functions_ex(tree: ast.Module) -> tuple[frozenset[str], str]:
    """task-246：声明了 canonical guard helper 却证明不了其契约时，给出显式 Unsupported。

    部署 / 复制后的 scanner 旁边没有 canonical ``_maintenance_safety.py`` 时，
    旧行为静默返回空集，于是脚本里 ``args.yes`` 这类字面 token 会顶替被声明的
    helper 语义（少一个 guard 事实却仍然放行）。这里把它变成显式契约缺口：
    只认 scanner 所在目录的 canonical 接口路径，不去别处假装找到同一实现。
    """
    declared = any(
        isinstance(node, ast.ImportFrom)
        and node.module in {"_maintenance_safety", "scripts._maintenance_safety"}
        and any(item.name == "confirm_destructive" for item in node.names)
        for node in ast.walk(tree)
    )
    names = _imported_guard_functions(tree)
    if not declared or names:
        return names, ""
    helper_path = Path(__file__).resolve().parent / "_maintenance_safety.py"
    if not helper_path.is_file():
        return names, (
            "unsupported: canonical guard helper _maintenance_safety.py is not "
            "resolvable next to the scanner; the declared confirm_destructive "
            "contract is unproven and the literal args.yes token does not substitute "
            "for it (dependency hint: ship scripts/_maintenance_safety.py alongside "
            "the scanner)"
        )
    return names, (
        "unsupported: the canonical confirm_destructive body next to the scanner is "
        "not the proven contract shape; the declared guard is unproven and the "
        "literal args.yes token does not substitute for it (dependency hint: restore "
        "the canonical scripts/_maintenance_safety.py)"
    )


def _imported_guard_functions(tree: ast.Module) -> frozenset[str]:
    """Prove the real ``_maintenance_safety.confirm_destructive`` contract.

    Only a literal import from that module is accepted, and only while the
    helper body still has the exact shape: ``if yes: return True``; every other
    return is ``False`` except the final True after the explicit interactive
    ``yes`` check.  A same-named local/other-module function gets no proof.
    """
    local_names: set[str] = set()
    imported = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {
            "_maintenance_safety", "scripts._maintenance_safety",
        }:
            for item in node.names:
                if item.name == "confirm_destructive":
                    imported = True
                    local_names.add(item.asname or item.name)
    if not imported:
        return frozenset()
    helper_path = Path(__file__).resolve().parent / "_maintenance_safety.py"
    try:
        helper_tree = ast.parse(helper_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return frozenset()
    definitions = [
        node for node in helper_tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "confirm_destructive"
    ]
    if len(definitions) != 1 or definitions[0].decorator_list:
        return frozenset()
    function = definitions[0]
    parameters = [argument.arg for argument in function.args.args]
    if (
        parameters != ["yes"]
        or function.args.vararg or function.args.kwarg
        or function.args.kwonlyargs or function.args.defaults
    ):
        return frozenset()
    body = [
        statement for statement in function.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    if not body or not isinstance(body[0], ast.If):
        return frozenset()
    first = body[0]
    if not (
        isinstance(first.test, ast.Name) and first.test.id == "yes"
        and len(first.body) == 1
        and isinstance(first.body[0], ast.Return)
        and isinstance(first.body[0].value, ast.Constant)
        and first.body[0].value.value is True
        and not first.orelse
    ):
        return frozenset()
    last = body[-1]
    if not (
        isinstance(last, ast.Return)
        and isinstance(last.value, ast.Constant)
        and last.value.value is True
    ):
        return frozenset()
    returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
    if len(returns) != 2 + sum(
        1 for node in returns
        if isinstance(node.value, ast.Constant) and node.value.value is False
    ):
        return frozenset()
    for node in returns:
        if node is first.body[0] or node is last:
            continue
        if not (
            isinstance(node.value, ast.Constant) and node.value.value is False
        ):
            return frozenset()
    if not any(
        isinstance(statement, ast.If)
        and any(isinstance(item, ast.Return) for item in statement.body)
        and isinstance(statement.test, ast.Compare)
        and isinstance(statement.test.comparators[0], ast.Constant)
        and statement.test.comparators[0].value == "yes"
        for statement in body
    ):
        return frozenset()
    return frozenset(local_names)


def _quoted_wrapper_helpers(tree: ast.Module) -> dict[str, str]:
    """task-274: verify pure SQL quoting helpers; return name -> kind."""
    functions = {
        node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
    }

    def flatten(node: ast.expr) -> list[ast.expr]:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return flatten(node.left) + flatten(node.right)
        return [node]

    def replaces(node: ast.AST, quote: str) -> bool:
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            return False
        if node.func.attr != "replace" or len(node.args) < 2:
            return False
        first, second = node.args[0], node.args[1]
        return (
            isinstance(first, ast.Constant) and first.value == quote
            and isinstance(second, ast.Constant) and second.value == quote * 2
        )

    def kind(node: ast.expr, stack: frozenset[str]) -> str | None:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name in functions and name not in stack and len(node.args) == 1:
                return function_kind(functions[name], stack | {name})
        terms = flatten(node)
        if len(terms) >= 3:
            for quote, label in (('"', "identifier"), ("'", "literal")):
                if (
                    isinstance(terms[0], ast.Constant) and terms[0].value == quote
                    and isinstance(terms[-1], ast.Constant) and terms[-1].value == quote
                    and any(replaces(term, quote) for term in terms[1:-1])
                ):
                    return label
        return None

    def function_kind(function: ast.FunctionDef, stack: frozenset[str]) -> str | None:
        returns = [
            item.value for item in ast.walk(function)
            if isinstance(item, ast.Return) and item.value is not None
        ]
        if not returns:
            return None
        kinds = {kind(value, stack) for value in returns}
        if len(kinds) == 1:
            return next(iter(kinds))
        return None

    result: dict[str, str] = {}
    for name, function in functions.items():
        found = function_kind(function, frozenset({name}))
        if found in {"identifier", "literal"}:
            result[name] = found
    return result


def _finite_literal_functions(tree: ast.Module) -> dict[str, list[str]]:
    """Functions whose every return is a string literal -> finite expansion."""
    result: dict[str, list[str]] = {}
    for function in tree.body:
        if not isinstance(function, ast.FunctionDef):
            continue
        returns = [
            item.value for item in ast.walk(function)
            if isinstance(item, ast.Return) and item.value is not None
        ]
        if not returns:
            continue
        if all(isinstance(value, ast.Constant) and isinstance(value.value, str) for value in returns):
            values = sorted({value.value for value in returns})
            if values:
                result[function.name] = values
    return result


def _quoted_identifier_helpers(tree: ast.Module) -> frozenset[str]:
    helpers: set[str] = set()
    for function in [node for node in tree.body if isinstance(node, ast.FunctionDef)]:
        body = [item for item in function.body if not isinstance(item, ast.Expr)]
        if len(body) != 1 or not isinstance(body[0], ast.Return) or body[0].value is None:
            continue
        parts: list[ast.AST] = []
        stack = [body[0].value]
        while stack:
            current = stack.pop()
            if isinstance(current, ast.BinOp) and isinstance(current.op, ast.Add):
                stack.extend([current.left, current.right])
            else:
                parts.append(current)
        has_quote_literal = any(isinstance(part, ast.Constant) and part.value == chr(34) for part in parts)
        escapes_quotes = any(
            isinstance(part, ast.Call)
            and isinstance(part.func, ast.Attribute) and part.func.attr == "replace"
            and [arg.value for arg in part.args if isinstance(arg, ast.Constant)] == [chr(34), chr(34) * 2]
            for part in parts
        )
        if has_quote_literal and escapes_quotes:
            helpers.add(function.name)
    return frozenset(helpers)


def _path_key(node: ast.AST, aliases: dict[str, str | None]) -> str | None:
    """A bounded path identity; no filename/name or non-identity transform is trusted."""
    if isinstance(node, ast.Name):
        key = aliases.get(node.id, node.id)
        return _path_key(key, aliases) if isinstance(key, ast.AST) else key
    if isinstance(node, ast.Attribute):
        base = _path_key(node.value, aliases)
        return f"{base}.{node.attr}" if base else None
    if not isinstance(node, ast.Call):
        return None
    if len(node.args) == 1 and not node.keywords and _call_name(node.func, aliases) in {"str", "os.fspath"}:
        return _path_key(node.args[0], aliases)
    if (
        len(node.args) == 1 and not node.keywords
        and _call_name(node.func, aliases) in {"Path", "pathlib.Path", "PosixPath", "WindowsPath"}
    ):
        # A Path wrapper preserves the identity of the underlying path; the
        # wrapper is kept visible so it cannot collide with the raw argument.
        inner = _path_key(node.args[0], aliases)
        return f"Path({inner})" if inner is not None else None
    if isinstance(node.func, ast.Attribute) and node.func.attr == "as_posix" and not node.args and not node.keywords:
        return _path_key(node.func.value, aliases)
    return None


def _connector_spec(
    function: ast.FunctionDef,
    aliases: dict[str, str],
    known: dict[str, str],
) -> str | None:
    returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
    if len(returns) != 1 or not isinstance(returns[0].value, ast.Call):
        return None
    call = returns[0].value
    parameters = {argument.arg for argument in function.args.args}
    if not parameters:
        return None
    # Rebinding a parameter changes its provenance. A wrapper helper is bounded
    # to its one return; arbitrary pre-connect side effects are not a summary.
    for node in ast.walk(function):
        targets = []
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if any(isinstance(part, ast.Name) and part.id in parameters for part in ast.walk(target)):
                return None
    if _call_name(call.func, aliases) == "duckdb.connect":
        if len(call.args) != 1:
            return None
        # Connection *options* are not path identity: read_only/config cannot
        # retarget which database file is opened, so they are allowed while the
        # single positional argument must still be the wrapper parameter itself.
        if any(keyword.arg not in {"read_only", "config"} for keyword in call.keywords):
            return None
        path = call.args[0]
    else:
        if not isinstance(call.func, ast.Name) or call.func.id not in known:
            return None
        spec = known[call.func.id]
        if len(call.args) != 1 or any(
            keyword.arg not in {"read_only", "config"} for keyword in call.keywords
        ):
            return None
        path = ast.Call(
            func=ast.Name(id="str", ctx=ast.Load()),
            args=[call.args[0]], keywords=[],
        )
        child = _path_key(path, {spec: spec})
        if child != spec:
            return None
        return spec if _path_key(call.args[0], {}) == child else None
    key = _path_key(path, {})
    return key if key in parameters else None


def _connector_summaries(tree: ast.Module, aliases: dict[str, str]) -> dict[str, str]:
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    known: dict[str, str] = {}
    # Include one actual duckdb.connect in each finite helper chain. Names alone
    # never connect a helper to a fresh database.
    for _ in range(min(4, len(functions) + 1)):
        before = len(known)
        for function in functions:
            spec = _connector_spec(function, aliases, known)
            if spec is not None:
                known[function.name] = spec
        if len(known) == before:
            break
    return known


def _fresh_destinations(tree: ast.Module, connectors: dict[str, str], aliases: dict[str, str]) -> set[str]:
    """Return function-local connection names with a *dominating* fresh-path proof."""
    fresh: set[str] = set()
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        origins: dict[str, str | None] = {}

        def block(statements: list[ast.stmt], live: set[str], *, function=function, origins=origins) -> set[str]:
            live = set(live)
            for statement in statements:
                if isinstance(statement, ast.If):
                    test = statement.test
                    reference = _path_key(test.func.value, origins) if (
                        isinstance(test, ast.Call)
                        and isinstance(test.func, ast.Attribute)
                        and test.func.attr == "exists"
                        and not test.args and not test.keywords
                    ) else None
                    if reference is not None and statement.body and isinstance(statement.body[-1], (ast.Raise, ast.Return)):
                        live.add(reference)
                    left = block(statement.body, live)
                    right = block(statement.orelse, live)
                    live &= left | right
                    continue
                if isinstance(statement, (ast.For, ast.AsyncFor, ast.While)):
                    # A loop containing the refusal may execute zero times.
                    block(statement.body, live)
                    block(statement.orelse, live)
                    live.clear()
                    continue
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    # Nested definitions do not rebind outer locals unless they
                    # declare global/nonlocal names; only then is the proof lost.
                    declared = {
                        name
                        for node in ast.walk(statement)
                        if isinstance(node, (ast.Global, ast.Nonlocal))
                        for name in node.names
                        if isinstance(name, str)
                    }
                    if declared & live:
                        live.clear()
                    continue
                if isinstance(statement, (ast.With, ast.AsyncWith, ast.Try, ast.TryStar)):
                    live.clear()
                    continue
                if isinstance(statement, ast.Assign):
                    value = statement.value
                    connection_path = None
                    if isinstance(value, ast.Call):
                        if _call_name(value.func, aliases) == "duckdb.connect" and len(value.args) == 1:
                            connection_path = _path_key(value.args[0], {**aliases, **origins})
                        elif isinstance(value.func, ast.Name) and value.func.id in connectors:
                            spec = connectors[value.func.id]
                            path_expr = next(
                                (keyword.value for keyword in value.keywords if keyword.arg == spec),
                                None,
                            )
                            if path_expr is None and len(value.args) == 1:
                                path_expr = value.args[0]
                            # Extra keyword connection options (read_only/config)
                            # do not change the path identity; an extra positional
                            # argument could, so it is not accepted.
                            if path_expr is not None:
                                connection_path = _path_key(path_expr, {**aliases, **origins})
                    for target in statement.targets:
                        if not isinstance(target, ast.Name):
                            live.clear()
                            continue
                        name = target.id
                        fresh.discard(f"{function.name}.{name}")
                        if (
                            connection_path is not None and connection_path in live
                            or isinstance(value, ast.Name) and f"{function.name}.{value.id}" in fresh
                        ):
                            fresh.add(f"{function.name}.{name}")
                        # Any re-creation of a path-receiver invalidates the old
                        # provenance; do not carry it along a same variable name.
                        origins[name] = connection_path if connection_path is not None else _path_key(value, {**aliases, **origins})
                        live = {key for key in live if origins.get(key, key) == key}
            return live

        block(function.body, set())
    return fresh


def _dispatch_targets(tree: ast.Module) -> frozenset[str]:
    targets: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "set_defaults":
            continue
        for keyword in node.keywords:
            if keyword.arg == "func" and isinstance(keyword.value, ast.Name):
                targets.add(keyword.value.id)
    return frozenset(targets)


# --------------------------------------------------------------------------- #
# guard-dominance analysis
def _record_rows_annotation(node: ast.AST | None) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name) and node.value.id == "list"
        and isinstance(node.slice, ast.Subscript)
        and isinstance(node.slice.value, ast.Name) and node.slice.value.id == "dict"
        and isinstance(node.slice.slice, ast.Tuple)
        and [item.id for item in node.slice.slice.elts if isinstance(item, ast.Name)] == ["str", "Any"]
    )


def _read_query_aliases(tree: ast.Module) -> frozenset[str]:
    result: set[str] = set()
    for statement in tree.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name):
            continue
        value = statement.value
        if not isinstance(value, ast.Subscript) or not isinstance(value.slice, ast.Tuple) or len(value.slice.elts) != 2:
            continue
        head, result_type = value.slice.elts
        if not (
            isinstance(value.value, (ast.Name, ast.Attribute))
            and _call_name(value.value).rsplit(".", 1)[-1] == "Callable"
            and isinstance(head, ast.List) and len(head.elts) == 2
            and isinstance(head.elts[0], ast.Name) and head.elts[0].id == "str"
            and isinstance(head.elts[1], ast.Subscript)
            and isinstance(head.elts[1].value, ast.Name) and head.elts[1].value.id == "list"
            and isinstance(head.elts[1].slice, ast.Name) and head.elts[1].slice.id == "Any"
            and _record_rows_annotation(result_type)
        ):
            continue
        result.add(statement.targets[0].id)
    return frozenset(result)


def _readonly_sql_parameters(tree: ast.Module) -> dict[int, set[str]]:
    """Bound SQL inputs to the declared Query signature, not a function/text name."""
    aliases = _read_query_aliases(tree)
    result: dict[int, set[str]] = {}
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
        arguments = function.args.args
        if function.returns is not None and isinstance(function.returns, ast.Name) and function.returns.id in aliases:
            for child in function.body:
                if not isinstance(child, ast.FunctionDef) or not _record_rows_annotation(child.returns):
                    continue
                args = child.args.args
                if (
                    len(args) == 2 and isinstance(args[0].annotation, ast.Name)
                    and args[0].annotation.id == "str"
                    and isinstance(args[1].annotation, ast.Subscript)
                    and isinstance(args[1].annotation.value, ast.Name)
                    and args[1].annotation.value.id == "list"
                ):
                    result[id(child)] = {args[0].arg}
        for argument in arguments:
            if (
                isinstance(argument.annotation, ast.Name) and argument.annotation.id in aliases
                and _record_rows_annotation(function.returns)
            ):
                for sql_argument in arguments:
                    if isinstance(sql_argument.annotation, ast.Name) and sql_argument.annotation.id == "str":
                        result.setdefault(id(function), set()).add(sql_argument.arg)
    return result


def _coverage_target_names(target: ast.expr | None) -> set[str]:
    if target is None:
        return set()
    return {node.id for node in ast.walk(target) if isinstance(node, ast.Name)}


def _coverage_binding_events(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[str, ast.expr | None, ast.expr]]:
    """Every binding/mutation event in the function (nested scopes included, fail closed)."""
    events: list[tuple[str, ast.expr | None, ast.expr]] = []
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                events.append(("assign", node.value, target))
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            events.append(("assign", node.value, node.target))
        elif isinstance(node, ast.AugAssign):
            events.append(("aug", node.value, node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            events.append(("other", None, node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    events.append(("other", None, item.optional_vars))
        elif isinstance(node, ast.ExceptHandler) and node.name:
            events.append(("other", None, ast.Name(id=node.name)))
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                events.append(("other", None, target))
    return events


def _coverage_assignments(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, list[ast.expr]]:
    """Local assignments (incl. tuple-unpack) plus taint sentinels for any other binding.

    AugAssign / loop / with / delete / subscript mutation is never ignored: it
    records a non-string sentinel so SQL-argument proofs fail closed instead of
    seeing only the initial assignment (task-261 C2/C3).
    """
    result: dict[str, list[ast.expr]] = {}
    sentinel = ast.Constant(value=None)

    def record(target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, ast.Name):
            result.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
                for item, expression in zip(target.elts, value.elts, strict=True):
                    record(item, expression)
            else:
                # Tuple-unpacked call result (e.g. target_select, params = parse(...)).
                for item in target.elts:
                    if isinstance(item, ast.Name):
                        result.setdefault(item.id, []).append(value)
                    else:
                        for name in _coverage_target_names(item):
                            result.setdefault(name, []).append(sentinel)
        else:
            for name in _coverage_target_names(target):
                result.setdefault(name, []).append(sentinel)

    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                record(target, node.value)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                record(node.target, node.value)
            else:
                for name in _coverage_target_names(node.target):
                    result.setdefault(name, []).append(sentinel)
        elif isinstance(node, ast.AugAssign):
            for name in _coverage_target_names(node.target):
                result.setdefault(name, []).append(sentinel)
        elif isinstance(node, ast.NamedExpr):
            record(node.target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            for name in _coverage_target_names(node.target):
                result.setdefault(name, []).append(sentinel)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    for name in _coverage_target_names(item.optional_vars):
                        result.setdefault(name, []).append(sentinel)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            result.setdefault(node.name, []).append(sentinel)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                for name in _coverage_target_names(target):
                    result.setdefault(name, []).append(sentinel)
    return result


def _fragment_text_safe(value: str) -> bool:
    tokens = _sqlite_tokens(value)
    if any(token.kind == "symbol" and token.value == ";" for token in tokens):
        return False
    words = {token.value for token in tokens if token.kind == "word"}
    return not (words & _READONLY_BANNED_WORDS)


def _coverage_key_alias_ok(expr: ast.expr | None) -> bool:
    """key_tuple may only alias the validated primary_key parameter (task-261 C6)."""
    if isinstance(expr, ast.Name) and expr.id == "primary_key":
        return True
    return bool(
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in {"tuple", "list"}
        and len(expr.args) == 1
        and not expr.keywords
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id == "primary_key"
    )


def _coverage_safe_fragment_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Names that may be interpolated into coverage SQL fragments without taint."""
    parameters = {
        argument.arg
        for argument in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    }
    events = _coverage_binding_events(function)
    by_name: dict[str, list[tuple[str, ast.expr | None, ast.expr]]] = {}
    for event in events:
        for name in _coverage_target_names(event[2]):
            by_name.setdefault(name, []).append(event)
    safe: set[str] = set()
    for name in ("table", "primary_key", "alias"):
        if name in parameters and name not in by_name:
            safe.add(name)
    key_events = by_name.get("key_tuple", [])
    if (
        ("key_tuple" in parameters and "key_tuple" not in by_name)
        or (
            "primary_key" in parameters
            and "primary_key" not in by_name
            and key_events
            and all(
                kind == "assign"
                and isinstance(target, ast.Name)
                and target.id == "key_tuple"
                and _coverage_key_alias_ok(value)
                for kind, value, target in key_events
            )
        )
    ):
        safe.add("key_tuple")
    return safe


def _coverage_sql_arg_proof(
    expr: ast.expr,
    function,
    assignments: dict[str, list[ast.expr]],
    parse_ok,
    *,
    fragment: bool = False,
    depth: int = 0,
    safe_names: frozenset[str] | set[str] = frozenset(),
    bound_names: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """Prove a coverage-helper SQL argument is a read-only count/keys/anti-join query."""
    if expr is None or depth > 8:
        return False
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        if fragment:
            return _fragment_text_safe(expr.value)
        return _readonly_query_sql(expr.value) and _fragment_text_safe(expr.value)
    if isinstance(expr, ast.Name):
        if expr.id in bound_names:
            return fragment
        if expr.id in safe_names:
            return fragment
        values = assignments.get(expr.id)
        if not values:
            return False
        return all(
            _coverage_sql_arg_proof(
                value, function, assignments, parse_ok,
                fragment=fragment, depth=depth + 1,
                safe_names=safe_names, bound_names=bound_names,
            )
            for value in values
        )
    if isinstance(expr, (ast.JoinedStr, ast.BinOp)):
        if isinstance(expr, ast.JoinedStr):
            pieces = []
            formatted = []
            for part in expr.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    pieces.append(part.value)
                elif isinstance(part, ast.FormattedValue):
                    pieces.append("x")
                    formatted.append(part.value)
                else:
                    return False
            skeleton = "".join(pieces)
            if not all(
                _coverage_sql_arg_proof(
                    value, function, assignments, parse_ok,
                    fragment=True, depth=depth + 1,
                    safe_names=safe_names, bound_names=bound_names,
                )
                for value in formatted
            ):
                return False
        else:
            if not (
                isinstance(expr.op, ast.Add)
                and isinstance(expr.left, ast.Constant)
                and isinstance(expr.left.value, str)
            ):
                return False
            left = _coverage_sql_arg_proof(
                expr.left, function, assignments, parse_ok,
                fragment=fragment, depth=depth + 1,
                safe_names=safe_names, bound_names=bound_names,
            )
            right_skeleton = ast.unparse(expr.right)
            right = _coverage_sql_arg_proof(
                expr.right, function, assignments, parse_ok,
                fragment=fragment, depth=depth + 1,
                safe_names=safe_names, bound_names=bound_names,
            )
            if not (left and right):
                return False
            skeleton = expr.left.value + right_skeleton
        if fragment:
            return _fragment_text_safe(skeleton)
        return _readonly_query_sql(skeleton) and _fragment_text_safe(skeleton)
    if isinstance(expr, ast.Call):
        name = expr.func.id if isinstance(expr.func, ast.Name) else None
        if name is not None and parse_ok(name):
            return fragment
        if isinstance(expr.func, ast.Attribute) and expr.func.attr == "join":
            if len(expr.args) != 1:
                return False
            argument = expr.args[0]
            if isinstance(argument, ast.GeneratorExp):
                if len(argument.generators) != 1:
                    return False
                generator = argument.generators[0]
                safe_targets = _coverage_target_names(generator.target)
                if not safe_targets:
                    return False
                iter_ok = _coverage_sql_arg_proof(
                    generator.iter, function, assignments, parse_ok,
                    fragment=True, depth=depth + 1,
                    safe_names=safe_names, bound_names=bound_names,
                )
                if not iter_ok:
                    return False
                return _coverage_sql_arg_proof(
                    argument.elt, function, assignments, parse_ok,
                    fragment=True, depth=depth + 1,
                    safe_names=safe_names, bound_names=bound_names | safe_targets,
                )
            return _coverage_sql_arg_proof(
                argument, function, assignments, parse_ok,
                fragment=True, depth=depth + 1,
                safe_names=safe_names, bound_names=bound_names,
            )
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in {"strip", "lstrip", "rstrip"}:
            return _coverage_sql_arg_proof(
                expr.func.value, function, assignments, parse_ok,
                fragment=fragment, depth=depth + 1,
                safe_names=safe_names, bound_names=bound_names,
            )
        if isinstance(expr.func, ast.Name) and expr.func.id == "str" and len(expr.args) == 1:
            return _coverage_sql_arg_proof(
                expr.args[0], function, assignments, parse_ok,
                fragment=True, depth=depth + 1,
                safe_names=safe_names, bound_names=bound_names,
            )
        return False
    if isinstance(expr, ast.Subscript):
        return fragment and isinstance(expr.value, ast.Name)
    return False


def _coverage_slice_strip_ok(expr: ast.expr | None, source_name: str, lower: str, upper: str | None) -> bool:
    if not (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "strip"
        and not expr.args
        and not expr.keywords
    ):
        return False
    value = expr.func.value
    if not (
        isinstance(value, ast.Subscript)
        and isinstance(value.value, ast.Name)
        and value.value.id == source_name
        and isinstance(value.slice, ast.Slice)
    ):
        return False
    slice_node = value.slice
    if not (isinstance(slice_node.lower, ast.Name) and slice_node.lower.id == lower):
        return False
    if upper is None:
        return slice_node.upper is None
    return isinstance(slice_node.upper, ast.Name) and slice_node.upper.id == upper


def _coverage_joined_parts(expr: ast.expr, literals: list[str], slots: list[str]) -> bool:
    if not isinstance(expr, ast.JoinedStr):
        return False
    for part in expr.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            literals.append(part.value)
        elif isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name):
            slots.append(part.value.id)
        else:
            return False
    return True


def _coverage_key_select_ok(expr: ast.expr | None) -> bool:
    if not (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "join"
        and isinstance(expr.func.value, ast.Constant)
        and expr.func.value.value == ", "
        and len(expr.args) == 1
        and not expr.keywords
    ):
        return False
    argument = expr.args[0]
    if not (isinstance(argument, ast.GeneratorExp) and len(argument.generators) == 1):
        return False
    generator = argument.generators[0]
    if not (
        isinstance(generator.iter, ast.Name)
        and generator.iter.id == "primary_key"
        and _coverage_target_names(generator.target) == {"column"}
    ):
        return False
    elt = argument.elt
    if not isinstance(elt, ast.JoinedStr):
        return False
    literals: list[str] = []
    for position, part in enumerate(elt.values):
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            literals.append(part.value)
            continue
        if not isinstance(part, ast.FormattedValue):
            return False
        value = part.value
        if position == 0:
            if not (
                isinstance(value, ast.BoolOp)
                and isinstance(value.op, ast.Or)
                and len(value.values) == 2
                and all(
                    isinstance(item, ast.Name) and item.id in {"alias", "table"}
                    for item in value.values
                )
            ):
                return False
            continue
        if not (isinstance(value, ast.Name) and value.id == "column"):
            return False
    return "".join(literals) == ". AS "


def _coverage_target_ref_ok(expr: ast.expr | None) -> bool:
    if not (isinstance(expr, ast.IfExp) and isinstance(expr.test, ast.Name) and expr.test.id == "alias"):
        return False
    literals: list[str] = []
    slots: list[str] = []
    if not _coverage_joined_parts(expr.body, literals, slots):
        return False
    if literals != [" AS "] or slots != ["table", "alias"]:
        return False
    return isinstance(expr.orelse, ast.Name) and expr.orelse.id == "table"


def _coverage_from_sql_ok(expr: ast.expr | None) -> bool:
    if not (isinstance(expr, ast.IfExp) and isinstance(expr.test, ast.Name) and expr.test.id == "from_text"):
        return False
    body_literals: list[str] = []
    body_slots: list[str] = []
    if not _coverage_joined_parts(expr.body, body_literals, body_slots):
        return False
    if body_literals != ["FROM ", ", "] or body_slots != ["target_ref", "from_text"]:
        return False
    else_literals: list[str] = []
    else_slots: list[str] = []
    if not _coverage_joined_parts(expr.orelse, else_literals, else_slots):
        return False
    return else_literals == ["FROM "] and else_slots == ["target_ref"]


def _coverage_cte_prefix_ok(expr: ast.expr | None) -> bool:
    if not (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "update_sql"
        and isinstance(expr.slice, ast.Slice)
        and expr.slice.lower is None
    ):
        return False
    upper = expr.slice.upper
    return bool(
        isinstance(upper, ast.Attribute)
        and upper.attr == "start"
        and isinstance(upper.value, ast.Subscript)
        and isinstance(upper.value.value, ast.Name)
        and upper.value.value.id == "tokens"
        and isinstance(upper.value.slice, ast.Name)
        and upper.value.slice.id == "main_update"
    )


def _coverage_tokens_binding_ok(assignments, events) -> bool:
    values = assignments.get("tokens", [])
    token_events = [event for event in events if "tokens" in _coverage_target_names(event[2])]
    if len(values) != 1 or len(token_events) != 1:
        return False
    value = values[0]
    return bool(
        token_events[0][0] == "assign"
        and isinstance(token_events[0][2], ast.Name)
        and token_events[0][2].id == "tokens"
        and token_events[0][1] is value
        and isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "_coverage_sql_tokens"
        and len(value.args) == 1
        and not value.keywords
        and isinstance(value.args[0], ast.Name)
        and value.args[0].id == "update_sql"
    )


def _coverage_token_index_bindings_ok(events, name: str) -> bool:
    name_events = [event for event in events if name in _coverage_target_names(event[2])]
    if not name_events:
        return False
    saw_index = False
    for kind, value, target in name_events:
        if kind != "assign" or not isinstance(target, ast.Name) or target.id != name:
            return False
        if isinstance(value, ast.Constant) and value.value is None:
            continue
        if isinstance(value, ast.Name) and value.id == "index":
            saw_index = True
            continue
        return False
    return saw_index


def _coverage_single_assignment_ok(events, assignments, name: str) -> bool:
    values = assignments.get(name, [])
    name_events = [event for event in events if name in _coverage_target_names(event[2])]
    return bool(
        len(values) == 1
        and len(name_events) == 1
        and name_events[0][0] == "assign"
        and isinstance(name_events[0][2], ast.Name)
        and name_events[0][2].id == name
        and name_events[0][1] is values[0]
    )


def _coverage_token_offset_ok(expr, index_name: str, attr: str) -> bool:
    return bool(
        isinstance(expr, ast.Attribute)
        and expr.attr == attr
        and isinstance(expr.value, ast.Subscript)
        and isinstance(expr.value.value, ast.Name)
        and expr.value.value.id == "tokens"
        and isinstance(expr.value.slice, ast.Name)
        and expr.value.slice.id == index_name
    )


def _coverage_from_end_index_ok(expr) -> bool:
    return bool(
        isinstance(expr, ast.IfExp)
        and isinstance(expr.test, ast.Compare)
        and isinstance(expr.test.left, ast.Name)
        and expr.test.left.id == "where_index"
        and len(expr.test.ops) == 1
        and isinstance(expr.test.ops[0], ast.IsNot)
        and len(expr.test.comparators) == 1
        and isinstance(expr.test.comparators[0], ast.Constant)
        and expr.test.comparators[0].value is None
        and isinstance(expr.body, ast.Name)
        and expr.body.id == "where_index"
        and isinstance(expr.orelse, ast.Call)
        and isinstance(expr.orelse.func, ast.Name)
        and expr.orelse.func.id == "len"
        and len(expr.orelse.args) == 1
        and isinstance(expr.orelse.args[0], ast.Name)
        and expr.orelse.args[0].id == "tokens"
    )


def _coverage_from_end_offset_ok(expr) -> bool:
    if not (
        isinstance(expr, ast.IfExp)
        and isinstance(expr.test, ast.Compare)
        and isinstance(expr.test.left, ast.Name)
        and expr.test.left.id == "from_end_index"
        and len(expr.test.ops) == 1
        and isinstance(expr.test.ops[0], ast.Lt)
        and len(expr.test.comparators) == 1
        and isinstance(expr.test.comparators[0], ast.Call)
        and isinstance(expr.test.comparators[0].func, ast.Name)
        and expr.test.comparators[0].func.id == "len"
        and len(expr.test.comparators[0].args) == 1
        and isinstance(expr.test.comparators[0].args[0], ast.Name)
        and expr.test.comparators[0].args[0].id == "tokens"
    ):
        return False
    if not _coverage_token_offset_ok(expr.body, "from_end_index", "start"):
        return False
    return bool(
        isinstance(expr.orelse, ast.Call)
        and isinstance(expr.orelse.func, ast.Name)
        and expr.orelse.func.id == "len"
        and len(expr.orelse.args) == 1
        and isinstance(expr.orelse.args[0], ast.Name)
        and expr.orelse.args[0].id == "update_sql"
    )


def _coverage_parser_offsets_ok(events, assignments) -> bool:
    """task-270 C3: slice offsets must be token-derived and single-assigned."""
    if not _coverage_tokens_binding_ok(assignments, events):
        return False
    for index_name in ("where_index", "from_index", "main_update"):
        if not _coverage_token_index_bindings_ok(events, index_name):
            return False
    where_offsets = assignments.get("where_start_offset", [])
    if len(where_offsets) != 1 or not _coverage_single_assignment_ok(
        events, assignments, "where_start_offset",
    ):
        return False
    if not _coverage_token_offset_ok(where_offsets[0], "where_index", "end"):
        return False
    from_offsets = assignments.get("from_start_offset", [])
    if len(from_offsets) != 1 or not _coverage_single_assignment_ok(
        events, assignments, "from_start_offset",
    ):
        return False
    if not _coverage_token_offset_ok(from_offsets[0], "from_index", "end"):
        return False
    from_end_values = assignments.get("from_end_offset", [])
    if len(from_end_values) != 1 or not _coverage_single_assignment_ok(
        events, assignments, "from_end_offset",
    ):
        return False
    if not _coverage_from_end_offset_ok(from_end_values[0]):
        return False
    from_end_index_values = assignments.get("from_end_index", [])
    if len(from_end_index_values) != 1 or not _coverage_single_assignment_ok(
        events, assignments, "from_end_index",
    ):
        return False
    return _coverage_from_end_index_ok(from_end_index_values[0])


def _coverage_parse_select_only(functions, cache, name: str, depth: int = 0) -> bool:
    """The helper's UPDATE->SELECT derivation is single-assignment SELECT DISTINCT only."""
    if name in cache:
        return cache[name]
    if depth > 2:
        return False
    function = functions.get(name)
    if function is None:
        cache[name] = False
        return False
    source = ast.unparse(function)
    required = (
        "_COVERAGE_FORBIDDEN_KEYWORDS",
        "_COVERAGE_WHERE_FORBIDDEN",
        "target_token.text.lower() != table",
        "where_index is None",
        "';'",
    )
    if not all(marker in source for marker in required):
        cache[name] = False
        return False
    assignments = _coverage_assignments(function)
    events = _coverage_binding_events(function)
    parameters = {
        argument.arg
        for argument in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    }
    if not {"update_sql", "table", "primary_key"} <= parameters:
        cache[name] = False
        return False
    for protected in ("update_sql", "table", "primary_key"):
        if any(protected in _coverage_target_names(target) for _k, _v, target in events):
            cache[name] = False
            return False
    if not _coverage_parser_offsets_ok(events, assignments):
        cache[name] = False
        return False
    # Exactly one target_select assignment: f"{prefix}SELECT DISTINCT {key_select} {from_sql} WHERE {where_text}\n"
    target_select_values = assignments.get("target_select", [])
    if len(target_select_values) != 1:
        cache[name] = False
        return False
    target_select = target_select_values[0]
    literals: list[str] = []
    slots: list[str] = []
    if not _coverage_joined_parts(target_select, literals, slots):
        cache[name] = False
        return False
    if literals != ["SELECT DISTINCT ", " ", " WHERE ", "\n"] or slots != [
        "prefix", "key_select", "from_sql", "where_text",
    ]:
        cache[name] = False
        return False
    target_select_events = [
        event for event in events if "target_select" in _coverage_target_names(event[2])
    ]
    if len(target_select_events) != 1 or not (
        target_select_events[0][0] == "assign"
        and isinstance(target_select_events[0][2], ast.Name)
        and target_select_events[0][2].id == "target_select"
        and target_select_events[0][1] is target_select
    ):
        cache[name] = False
        return False
    # Where/from text must be verbatim suffixes of the same validated UPDATE text.
    where_values = assignments.get("where_text", [])
    if len(where_values) != 1 or not _coverage_slice_strip_ok(
        where_values[0], "update_sql", "where_start_offset", None,
    ):
        cache[name] = False
        return False
    from_values = assignments.get("from_text", [])
    if not from_values:
        cache[name] = False
        return False
    for value in from_values:
        if isinstance(value, ast.Constant) and value.value is None:
            continue
        if not _coverage_slice_strip_ok(
            value, "update_sql", "from_start_offset", "from_end_offset",
        ):
            cache[name] = False
            return False
    # k/v projections, FROM assembly and CTE prefix are exact fixed shapes.
    key_select_values = assignments.get("key_select", [])
    if len(key_select_values) != 1 or not _coverage_key_select_ok(key_select_values[0]):
        cache[name] = False
        return False
    target_ref_values = assignments.get("target_ref", [])
    if len(target_ref_values) != 1 or not _coverage_target_ref_ok(target_ref_values[0]):
        cache[name] = False
        return False
    from_sql_values = assignments.get("from_sql", [])
    if len(from_sql_values) != 1 or not _coverage_from_sql_ok(from_sql_values[0]):
        cache[name] = False
        return False
    prefix_values = assignments.get("prefix", [])
    if not prefix_values or not all(
        (isinstance(value, ast.Constant) and value.value == "")
        or (isinstance(value, ast.Name) and value.id == "cte_prefix")
        for value in prefix_values
    ):
        cache[name] = False
        return False
    cte_prefix_values = assignments.get("cte_prefix", [])
    if len(cte_prefix_values) != 1 or not _coverage_cte_prefix_ok(cte_prefix_values[0]):
        cache[name] = False
        return False
    select_param_values = assignments.get("select_params", [])
    if len(select_param_values) != 1:
        cache[name] = False
        return False
    # Only the final single tuple return is allowed.
    returns = [
        node for node in ast.walk(function)
        if isinstance(node, ast.Return) and node.value is not None
    ]
    if len(returns) != 1:
        cache[name] = False
        return False
    returned = returns[0].value
    if not (
        isinstance(returned, ast.Tuple)
        and len(returned.elts) == 2
        and isinstance(returned.elts[0], ast.Name)
        and returned.elts[0].id == "target_select"
        and isinstance(returned.elts[1], ast.Name)
        and returned.elts[1].id == "select_params"
    ):
        cache[name] = False
        return False
    cache[name] = True
    return True


def _coverage_executor_functions(tree: ast.Module) -> dict[str, dict[str, object]]:
    """Functions whose only SQL sink runs a SQL parameter (e.g. _coverage_query)."""
    functions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    result: dict[str, dict[str, object]] = {}
    for function in functions.values():
        positions = [*function.args.posonlyargs, *function.args.args]
        parameters = {argument.arg for argument in positions}
        sinks = []
        for node in ast.walk(function):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _SQL_SINK_METHODS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in parameters
            ):
                continue
            sink_sql = node.args[0] if node.args else next(
                (keyword.value for keyword in node.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS),
                None,
            )
            if isinstance(sink_sql, ast.Name) and sink_sql.id in parameters:
                sinks.append(sink_sql.id)
        if len(sinks) == 1 and sinks[0] in {argument.arg for argument in positions}:
            position = [argument.arg for argument in positions].index(sinks[0])
            result[function.name] = {"param": sinks[0], "position": position}
    return result


def _coverage_helper_readonly_parameters(tree: ast.Module, consts: dict[str, object]) -> dict[int, set[str]]:
    """Prove the coverage helper's own SQL sink only runs count/keys/anti-join SELECTs."""
    functions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    forbidden = consts.get("_COVERAGE_FORBIDDEN_KEYWORDS")
    where_forbidden = consts.get("_COVERAGE_WHERE_FORBIDDEN")
    if not isinstance(forbidden, (set, frozenset, tuple, list)):
        return {}
    if not isinstance(where_forbidden, (set, frozenset, tuple, list)):
        return {}
    forbidden_words = {str(item).lower() for item in forbidden}
    where_words = {str(item).lower() for item in where_forbidden}
    if not {"delete", "insert", "update", "drop", "alter", "create", "copy", "attach", "execute", "pragma"} <= forbidden_words:
        return {}
    if not {"select", "with", "from", "join", "union", "except", "intersect", "returning", "values", "set", "where", "into"} <= where_words:
        return {}
    parents = _parents(tree)
    result: dict[int, set[str]] = {}
    parse_cache: dict[str, bool] = {}
    for function in functions.values():
        parameters = [argument.arg for argument in function.args.args]
        sinks = []
        for node in ast.walk(function):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _SQL_SINK_METHODS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in parameters
            ):
                continue
            sink_sql = node.args[0] if node.args else next(
                (keyword.value for keyword in node.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS),
                None,
            )
            if isinstance(sink_sql, ast.Name) and sink_sql.id in parameters:
                sinks.append((node, sink_sql.id))
        if len(sinks) != 1:
            continue
        sink, sql_param = sinks[0]
        sql_index = parameters.index(sql_param)
        call_sites = []
        direct_func_ids: set[int] = set()
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == function.name
            ):
                continue
            direct_func_ids.add(id(node.func))
            if any(isinstance(argument, ast.Starred) for argument in node.args) or any(
                keyword.arg is None for keyword in node.keywords
            ):
                call_sites = []
                break
            if node.args:
                if len(node.args) <= sql_index:
                    call_sites = []
                    break
                sql_argument = node.args[sql_index]
            else:
                keyword_match = next(
                    (keyword.value for keyword in node.keywords if keyword.arg == sql_param),
                    None,
                )
                if keyword_match is None:
                    call_sites = []
                    break
                sql_argument = keyword_match
            caller = _enclosing_function(parents, node)
            call_sites.append((caller, sql_argument))
        if not call_sites or any(caller is None for caller, _arg in call_sites):
            continue
        # task-261 C1: any alias/reference to the executor outside a direct call
        # (or a rebinding of its name) can run arbitrary SQL through the proven sink.
        unaccounted_reference = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == function.name:
                if isinstance(node.ctx, ast.Load):
                    if id(node) not in direct_func_ids:
                        unaccounted_reference = True
                        break
                elif isinstance(node.ctx, (ast.Store, ast.Del)):
                    unaccounted_reference = True
                    break
            elif isinstance(node, ast.Attribute) and node.attr == function.name:
                unaccounted_reference = True
                break
        if unaccounted_reference:
            continue

        def parse_ok(name: str, cache=parse_cache) -> bool:
            return _coverage_parse_select_only(functions, cache, name)

        proven = True
        for caller, sql_argument in call_sites:
            assignments = _coverage_assignments(caller)
            safe_names = _coverage_safe_fragment_names(caller)
            if not _coverage_sql_arg_proof(
                sql_argument, caller, assignments, parse_ok,
                safe_names=safe_names,
            ):
                proven = False
                break
        if proven:
            result.setdefault(id(function), set()).add(sql_param)
    return result


def _coverage_cross_file_findings(tree: ast.Module, path: Path, root: Path) -> list[DeleteFinding]:
    """Calls to an imported coverage SQL executor are unproven dynamic SQL sinks."""
    helper_candidates = [
        root / "_maintenance_safety.py",
        root / "scripts" / "_maintenance_safety.py",
        PROJECT_ROOT / "scripts" / "_maintenance_safety.py",
    ]
    helper_tree = None
    for candidate in helper_candidates:
        if candidate.is_file() and candidate.resolve() != path.resolve():
            try:
                helper_tree = ast.parse(candidate.read_text(encoding="utf-8"))
            except (OSError, SyntaxError):
                helper_tree = None
            if helper_tree is not None:
                break
    if helper_tree is None:
        return []
    executors = _coverage_executor_functions(helper_tree)
    if not executors:
        return []
    imported_functions: dict[str, str] = {}
    module_aliases: set[str] = set()
    scripts_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in {"scripts._maintenance_safety", "_maintenance_safety"}:
                for item in node.names:
                    if item.name in executors:
                        imported_functions[item.asname or item.name] = item.name
            elif module == "scripts":
                for item in node.names:
                    if item.name == "_maintenance_safety":
                        module_aliases.add(item.asname or item.name)
        elif isinstance(node, ast.Import):
            for item in node.names:
                if item.name == "scripts":
                    scripts_aliases.add(item.asname or "scripts")
                elif item.name == "scripts._maintenance_safety":
                    if item.asname:
                        module_aliases.add(item.asname)
                    else:
                        scripts_aliases.add("scripts")
                elif item.name == "_maintenance_safety":
                    module_aliases.add(item.asname or "_maintenance_safety")

    def _is_helper_module(expr: ast.expr) -> bool:
        if isinstance(expr, ast.NamedExpr):
            return _is_helper_module(expr.value)
        if isinstance(expr, ast.Name):
            return expr.id in module_aliases
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == "_maintenance_safety"
            and isinstance(expr.value, ast.Name)
            and expr.value.id in scripts_aliases
        )

    def _binding_pairs():
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    yield target, node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                yield node.target, node.value

    def _executor_expr(expr: ast.expr | None) -> str | None:
        if expr is None:
            return None
        if isinstance(expr, ast.NamedExpr):
            return _executor_expr(expr.value)
        if isinstance(expr, ast.Name):
            return imported_functions.get(expr.id)
        if (
            isinstance(expr, ast.Attribute)
            and expr.attr in executors
            and _is_helper_module(expr.value)
        ):
            return expr.attr
        return None

    for _ in range(12):
        changed = False
        for target, value in list(_binding_pairs()):
            target_names = _coverage_target_names(target)
            if not target_names:
                continue
            resolved_function = _executor_expr(value)
            if resolved_function is not None:
                for target_name in target_names:
                    if imported_functions.get(target_name) != resolved_function:
                        imported_functions[target_name] = resolved_function
                        changed = True
                continue
            if _is_helper_module(value):
                for target_name in target_names:
                    if target_name not in module_aliases:
                        module_aliases.add(target_name)
                        changed = True
        if not changed:
            break
    parents = _parents(tree)
    findings: list[DeleteFinding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        executor = _executor_expr(node.func)
        if executor is None:
            continue
        signature = executors[executor]
        sql_expr: ast.expr | None = None
        position = int(signature["position"])
        param_name = str(signature["param"])
        if len(node.args) > position and not any(
            isinstance(argument, ast.Starred) for argument in node.args[: position + 1]
        ):
            sql_expr = node.args[position]
        else:
            sql_expr = next(
                (keyword.value for keyword in node.keywords if keyword.arg == param_name),
                None,
            )
        owner = _enclosing_function(parents, node)
        function_name = owner.name if owner is not None else ""
        if isinstance(sql_expr, ast.Constant) and isinstance(sql_expr.value, str):
            value = sql_expr.value
            if _readonly_query_sql(value):
                continue
            operations = _dangerous_operations(value)
            if operations:
                for table, schema, has_where, operation in operations:
                    findings.append(DeleteFinding(
                        path=path, line=node.lineno, table=table, function=function_name,
                        sql=value, has_where=has_where, has_guard=False, allowlisted=False,
                        schema=schema, op=operation,
                        evidence=(
                            f"coverage helper executor {executor!r} called with literal non-readonly SQL; "
                            "only direct proven count/keys/anti-join calls inside _maintenance_safety.py are read-only"
                        ),
                    ))
                continue
            findings.append(DeleteFinding(
                path=path, line=node.lineno, table="<dynamic>", function=function_name,
                sql=value, has_where=False, has_guard=False, allowlisted=False,
                op="execute",
                evidence="coverage helper executor called with unproven SQL literal",
            ))
            continue
        findings.append(DeleteFinding(
            path=path, line=node.lineno, table="<dynamic>", function=function_name,
            sql=ast.unparse(sql_expr)[:200] if sql_expr is not None else "?",
            has_where=False, has_guard=False, allowlisted=False, op="execute",
            evidence=(
                f"coverage helper executor {executor!r} called with dynamic SQL outside its "
                "proven read-only call shape (fail closed)"
            ),
        ))
    return findings


@dataclass(frozen=True)
class _CliAudit:
    """Structural facts for an argparse-based CLI write command.

    A CLI write switch is only real when the literal declaration is
    ``action=store_true`` with ``default=False``, the parser is actually built
    and ``parse_args`` is bound to the ``args`` namespace used by the guards,
    and the entrypoint reaches that binding.  Comments, dead helper bodies or
    a same-named local boolean never qualify.
    """

    has_cli: bool
    parser_flags: dict[str, dict[str, frozenset[str]]]
    helper_flags: dict[str, frozenset[str]]
    write_fields: frozenset[str]
    declared_fields: frozenset[str]
    confirm_flag: bool
    args_bound: bool
    entry_functions: frozenset[str]
    problems: tuple[str, ...]


def _entry_functions(tree: ast.Module, local_functions: set[str]) -> frozenset[str]:
    entries: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (
            isinstance(test, ast.Compare) and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq) and isinstance(test.left, ast.Name)
            and test.left.id == "__name__" and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == "__main__"
        ):
            continue
        for call in (item for item in ast.walk(node) if isinstance(item, ast.Call)):
            if isinstance(call.func, ast.Name) and call.func.id in local_functions:
                entries.add(call.func.id)
    return frozenset(entries)


def _literal_keyword(call: ast.Call, name: str) -> tuple[bool, object]:
    for keyword in call.keywords:
        if keyword.arg == name:
            if isinstance(keyword.value, ast.Constant):
                return True, keyword.value.value
            return True, _UNKNOWN
    return False, _UNKNOWN


def _analyze_cli(tree: ast.Module, aliases: dict[str, str]) -> _CliAudit:
    functions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    entries = _entry_functions(tree, set(functions))

    def _scope_nodes(owner: str) -> list[ast.AST]:
        if owner == "<module>":
            return [node for node in tree.body if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        return list(ast.walk(functions[owner]))

    scopes: dict[str, list[ast.AST]] = {"<module>": _scope_nodes("<module>")}
    scopes.update({name: _scope_nodes(name) for name in functions})

    parser_vars: dict[str, set[str]] = {}
    parser_fields: dict[str, dict[str, set[str]]] = {}  # owner -> parser var -> valid guard fields
    declarations: dict[str, list[tuple[bool, str, str, int, str]]] = {}
    for owner, nodes in scopes.items():
        vars_for_owner: set[str] = set()
        for node in nodes:
            if not (isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                continue
            if not isinstance(node.value, ast.Call):
                continue
            name = _call_name(node.value, aliases)
            if name in {"argparse.ArgumentParser", "ArgumentParser"}:
                vars_for_owner.add(targets[0].id)
        parser_vars[owner] = vars_for_owner
        parser_fields[owner] = {var: set() for var in vars_for_owner}

    for owner, nodes in scopes.items():
        for node in nodes:
            if not (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument" and isinstance(node.func.value, ast.Name)
                and node.func.value.id in parser_vars.get(owner, set())
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            option = node.args[0].value
            if not option.startswith("--"):
                continue
            field = option[2:].replace("-", "_")
            if field not in _GUARD_NAMES and field not in _CONFIRM_FLAGS:
                continue
            has_action, action = _literal_keyword(node, "action")
            has_default, default = _literal_keyword(node, "default")
            has_dest, dest = _literal_keyword(node, "dest")
            if field in _CONFIRM_FLAGS:
                valid = True
                problem = ""
            else:
                action_ok = has_action and action == "store_true"
                default_ok = not has_default or default is False
                dest_ok = not has_dest or dest == field
                valid = action_ok and default_ok and dest_ok
                problem = (
                    f"--{field}@line {node.lineno} must be literal action=store_true "
                    f"default=False without dest rewrite "
                    f"(action={action if has_action else None!r}, "
                    f"default={default if has_default else None!r})"
                )
            declarations.setdefault(field, []).append((valid, problem, owner, node.lineno, node.func.value.id))
            if valid and field in _GUARD_NAMES:
                parser_fields[owner][node.func.value.id].add(field)

    problems: list[str] = []
    declared_fields = frozenset(declarations)
    write_fields: set[str] = set()
    confirm_flag = False
    for field, items in declarations.items():
        if field in _CONFIRM_FLAGS:
            confirm_flag = True
            continue
        valid_items = [item for item in items if item[0]]
        if field in _LOW_LEVEL_FLAGS:
            if not valid_items:
                problems.append(items[0][1])
            if len(items) > 1:
                problems.append(
                    f"duplicate --{field} declarations at lines {[item[3] for item in items]}"
                )
        if field in {"yes", "execute"} and valid_items:
            write_fields.add(field)

    helper_flags: dict[str, frozenset[str]] = {}
    for owner, function in functions.items():
        if not parser_vars.get(owner) and not any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument" for node in ast.walk(function)
        ):
            continue
        nodes = scopes[owner]
        returns = [node for node in nodes if isinstance(node, ast.Return)]
        if not returns:
            continue
        parsed_vars: list[str] = []
        all_parse = True
        for item in returns:
            value = item.value
            if (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                and value.func.attr == "parse_args" and isinstance(value.func.value, ast.Name)
                and value.func.value.id in parser_vars.get(owner, set())
            ):
                parsed_vars.append(value.func.value.id)
            else:
                all_parse = False
        if all_parse and parsed_vars:
            flags: set[str] = set()
            for var in parsed_vars:
                flags.update(parser_fields[owner].get(var, set()))
            helper_flags[owner] = frozenset(flags)

    bound_by: dict[str, frozenset[str]] = {}
    for owner, nodes in scopes.items():
        for node in nodes:
            if not (isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                continue
            target = targets[0].id
            value = node.value
            flags: frozenset[str] | None = None
            if (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                and value.func.attr == "parse_args" and isinstance(value.func.value, ast.Name)
            ):
                parser_var = value.func.value.id
                if parser_var in parser_vars.get(owner, set()):
                    flags = frozenset(parser_fields[owner].get(parser_var, set()))
            elif (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id in helper_flags
            ):
                flags = helper_flags[value.func.id]
            if flags is not None and target == "args":
                bound_by[owner] = flags

    has_parser_decl = any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        for owner in scopes for node in scopes[owner]
    )
    parser_constructed = any(parser_vars.values())
    has_cli = (has_parser_decl or parser_constructed) and bool(entries)
    args_bound = bool(entries) and all(entry in bound_by for entry in entries)
    if has_cli and not args_bound:
        problems.append(
            "parser not bound: entrypoint args is not assigned from a real "
            "parse_args()/local parser helper"
        )
    if has_cli and not write_fields and not confirm_flag and "dry_run" not in declared_fields:
        problems.append("no --yes/--execute/--dry-run CLI switch declared")
    return _CliAudit(
        has_cli=has_cli,
        parser_flags={owner: {var: frozenset(fields) for var, fields in mapping.items()} for owner, mapping in parser_fields.items()},
        helper_flags=helper_flags,
        write_fields=frozenset(write_fields),
        declared_fields=declared_fields,
        confirm_flag=confirm_flag,
        args_bound=args_bound,
        entry_functions=entries,
        problems=tuple(problems),
    )


def _cli_parser_permissions(tree: ast.Module) -> dict[str, frozenset[str]]:
    """Compatibility view: valid parser flags keyed by parser variable."""
    audit = _analyze_cli(tree, _aliases(tree))
    result: dict[str, frozenset[str]] = {}
    for mapping in audit.parser_flags.values():
        for var, flags in mapping.items():
            result.setdefault(var, frozenset())
            result[var] = result[var] | flags
    return result


# --------------------------------------------------------------------------- #
_NAMESPACE_MUTATOR_METHODS = frozenset({
    "update", "setdefault", "pop", "popitem", "clear", "append", "extend",
    "insert", "remove", "discard", "add", "sort", "reverse",
    "difference_update", "intersection_update", "symmetric_difference_update",
    "appendleft", "extendleft",
})
_CONTAINER_POPULATING_METHODS = frozenset({
    "update", "setdefault", "append", "extend", "insert", "add",
    "appendleft", "extendleft", "__setitem__", "__iadd__",
})
_BUILTIN_CONTAINER_METHOD_BASES = frozenset({"list", "dict", "set", "deque", "collections.deque"})


class _GuardAnalyzer(ast.NodeVisitor):
    """Conservative intraprocedural path analysis for covered authorization idioms."""

    def __init__(
        self,
        aliases: dict[str, str],
        consts: dict[str, object],
        guard_helpers: frozenset[str],
        none_rejecting: frozenset[str],
        cli_parsers: dict[str, frozenset[str]],
        imported_guards: frozenset[str] = frozenset(),
        lock_withs: dict[int, str] | None = None,
        helper_flags: dict[str, frozenset[str]] | None = None,
        lock_items: dict[int, str] | None = None,
    ) -> None:
        self.aliases = aliases
        self.consts = consts
        self.guard_helpers = guard_helpers
        self.none_rejecting = none_rejecting
        self.paths: list[frozenset[str]] = [frozenset()]
        self.call_guards: dict[int, bool] = {}
        self.call_confirm: dict[int, bool] = {}
        self.call_lock: dict[int, bool] = {}
        self.call_kinds: dict[int, frozenset[str]] = {}
        self.var_guards: dict[str, str] = {}
        self.none_aliases: set[str] = set()
        self.cli_parsers = cli_parsers
        self.lock_withs = lock_withs or {}
        self.lock_items: dict[int, str] = lock_items or {}
        self.helper_flags = helper_flags or {}
        self.imported_guards = imported_guards
        self.cli_namespaces: dict[str, frozenset[str]] = {}
        self._function_parameters: frozenset[str] = frozenset()
        self.namespace_bases: set[str] = set()
        self._namespace_param_candidates: frozenset[str] = frozenset()
        self.alias_roots: dict[str, set[str]] = {}
        self.path_alias_roots: dict[str, set[str]] = {}
        self.blocked_namespaces: set[str] = set()
        self.blocked_scalar_params: set[str] = set()
        self.var_guard_deps: dict[str, set[str]] = {}
        self._invalidation_serial = 0

    def _authorize(self, paths: list[frozenset[str]], token: str) -> list[frozenset[str]]:
        return [path | {token} for path in paths]

    def _authorize_kinds(self, paths: list[frozenset[str]], kinds: frozenset[str]) -> list[frozenset[str]]:
        if not kinds:
            return paths
        return [path | kinds for path in paths]

    @staticmethod
    def _merge(paths: list[frozenset[str]]) -> list[frozenset[str]]:
        if not paths:
            return []
        common = set(paths[0]).intersection(*(set(path) for path in paths[1:]))
        return [frozenset(common)]

    def _visit_statements(self, statements: list[ast.stmt]) -> None:
        for statement in statements:
            self.visit(statement)
            if isinstance(statement, (ast.Return, ast.Raise)):
                self.paths = []

    def _path_key(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            base = self._path_key(node.value)
            return f"{base}.{node.attr}" if base is not None else None
        if isinstance(node, ast.Subscript):
            base = self._path_key(node.value)
            if base is None:
                return None
            try:
                index = ast.unparse(node.slice)
            except Exception:
                index = "*"
            return f"{base}[{index}]"
        if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            try:
                return ast.unparse(node)
            except Exception:
                return None
        if isinstance(node, ast.Call):
            function = node.func
            if (
                isinstance(function, ast.Name)
                and function.id == "vars"
                and len(node.args) == 1
                and not node.keywords
            ):
                base = self._path_key(node.args[0])
                return f"{base}.__dict__" if base is not None else None
            if (
                isinstance(function, ast.Name)
                and function.id == "getattr"
                and len(node.args) == 2
                and not node.keywords
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                base = self._path_key(node.args[0])
                return f"{base}.{node.args[1].value}" if base is not None else None
            if (
                isinstance(function, ast.Attribute)
                and function.attr in {"__getattribute__", "__getattr__"}
                and len(node.args) == 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                base = self._path_key(node.args[0])
                return f"{base}.{node.args[1].value}" if base is not None else None
            return None
        if isinstance(node, ast.NamedExpr):
            return self._path_key(node.value)
        return None

    def _namespace_roots(self, node: ast.AST | None) -> set[str]:
        if node is None:
            return set()
        key = self._path_key(node)
        if key is not None and key in self.path_alias_roots:
            return set(self.path_alias_roots[key])
        if isinstance(node, ast.Name):
            roots = set(self.alias_roots.get(node.id, set()))
            if node.id in self.namespace_bases:
                roots.add(node.id)
            return roots
        if isinstance(node, ast.Attribute):
            return self._namespace_roots(node.value)
        if isinstance(node, ast.Subscript):
            return self._namespace_roots(node.value)
        if isinstance(node, ast.Call):
            roots: set[str] = set()
            if isinstance(node.func, ast.Attribute):
                roots |= self._namespace_roots(node.func.value)
            for argument in node.args:
                roots |= self._namespace_roots(argument)
            for keyword in node.keywords:
                roots |= self._namespace_roots(keyword.value)
            return roots
        if isinstance(node, ast.UnaryOp):
            return self._namespace_roots(node.operand)
        if isinstance(node, ast.BoolOp):
            roots = set()
            for value in node.values:
                roots |= self._namespace_roots(value)
            return roots
        if isinstance(node, ast.Compare):
            roots = self._namespace_roots(node.left)
            for comparator in node.comparators:
                roots |= self._namespace_roots(comparator)
            return roots
        if isinstance(node, ast.IfExp):
            return self._namespace_roots(node.body) | self._namespace_roots(node.orelse)
        if isinstance(node, ast.NamedExpr):
            return self._namespace_roots(node.value)
        if isinstance(node, ast.Starred):
            return self._namespace_roots(node.value)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            roots: set[str] = set()
            for element in node.elts:
                roots |= self._namespace_roots(element)
            return roots
        if isinstance(node, ast.Dict):
            roots = set()
            for key in node.keys:
                if key is not None:
                    roots |= self._namespace_roots(key)
            for value in node.values:
                roots |= self._namespace_roots(value)
            return roots
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            roots = self._namespace_roots(node.elt)
            for generator in node.generators:
                roots |= self._namespace_roots(generator.iter)
                for condition in generator.ifs:
                    roots |= self._namespace_roots(condition)
            return roots
        if isinstance(node, ast.DictComp):
            roots = self._namespace_roots(node.key) | self._namespace_roots(node.value)
            for generator in node.generators:
                roots |= self._namespace_roots(generator.iter)
                for condition in generator.ifs:
                    roots |= self._namespace_roots(condition)
            return roots
        return set()

    def _alias_roots(self, node: ast.AST | None) -> set[str]:
        """Roots of namespace *objects* carried/aliased, not arbitrary values derived from fields."""
        if node is None:
            return set()
        key = self._path_key(node)
        if key is not None and key in self.path_alias_roots:
            return set(self.path_alias_roots[key])
        if isinstance(node, ast.Name):
            roots = set(self.alias_roots.get(node.id, set()))
            if node.id in self.namespace_bases:
                roots.add(node.id)
            return roots
        if isinstance(node, ast.Attribute):
            if node.attr == "__dict__":
                return self._alias_roots(node.value)
            return set()
        if isinstance(node, ast.Subscript):
            return self._alias_roots(node.value)
        if isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Name) and function.id in {"vars", "getattr", "locals"} and node.args:
                return self._alias_roots(node.args[0])
            roots: set[str] = set()
            if isinstance(function, ast.Attribute):
                roots |= self._alias_roots(function.value)
            for argument in node.args:
                roots |= self._alias_roots(argument)
            for keyword in node.keywords:
                roots |= self._alias_roots(keyword.value)
            return roots
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            roots = set()
            for element in node.elts:
                roots |= self._alias_roots(element)
            return roots
        if isinstance(node, ast.Dict):
            roots = set()
            for key_node in node.keys:
                if key_node is not None:
                    roots |= self._alias_roots(key_node)
            for value in node.values:
                roots |= self._alias_roots(value)
            return roots
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            roots = self._alias_roots(node.elt)
            for generator in node.generators:
                roots |= self._alias_roots(generator.iter)
                for condition in generator.ifs:
                    roots |= self._alias_roots(condition)
            return roots
        if isinstance(node, ast.DictComp):
            roots = self._alias_roots(node.key) | self._alias_roots(node.value)
            for generator in node.generators:
                roots |= self._alias_roots(generator.iter)
                for condition in generator.ifs:
                    roots |= self._alias_roots(condition)
            return roots
        if isinstance(node, ast.IfExp):
            return self._alias_roots(node.body) | self._alias_roots(node.orelse)
        if isinstance(node, ast.BoolOp):
            roots = set()
            for value in node.values:
                roots |= self._alias_roots(value)
            return roots
        if isinstance(node, ast.UnaryOp):
            return self._alias_roots(node.operand)
        if isinstance(node, ast.NamedExpr):
            return self._alias_roots(node.value)
        if isinstance(node, ast.Starred):
            return self._alias_roots(node.value)
        return set()

    def _clear_alias_prefix(self, key: str) -> None:
        for existing in list(self.path_alias_roots):
            if existing == key or existing.startswith(key + ".") or existing.startswith(key + "["):
                del self.path_alias_roots[existing]

    def _invalidate_paths(self) -> None:
        self._invalidation_serial += 1
        self.paths = [frozenset(path & {"writer_lock"}) for path in self.paths]

    def _invalidate_namespaces(self, roots: set[str]) -> None:
        if not roots:
            return
        self.blocked_namespaces.update(roots)
        for name, dependencies in list(self.var_guard_deps.items()):
            if dependencies & roots:
                self.var_guards.pop(name, None)
                self.var_guard_deps.pop(name, None)
        self._invalidate_paths()

    def _producer_flags(self, value: ast.expr | None) -> frozenset[str] | None:
        if not isinstance(value, ast.Call):
            return None
        function = value.func
        if (
            isinstance(function, ast.Attribute)
            and function.attr == "parse_args"
            and isinstance(function.value, ast.Name)
        ):
            return self.cli_parsers.get(function.value.id, frozenset())
        if isinstance(function, ast.Name) and function.id in self.helper_flags:
            return self.helper_flags[function.id]
        return None

    def _block_namespace_variable(self, name: str, is_param: bool) -> None:
        self.cli_namespaces.pop(name, None)
        if is_param or name in self._namespace_param_candidates:
            self.blocked_namespaces.add(name)
        else:
            self.namespace_bases.discard(name)
        self._invalidate_paths()

    def _apply_name_target(self, name: str, value: ast.expr | None) -> None:
        self.var_guards.pop(name, None)
        self.var_guard_deps.pop(name, None)
        self.none_aliases.discard(name)
        self._clear_alias_prefix(name)
        self.alias_roots.pop(name, None)
        was_namespace = (
            name in self.namespace_bases
            or name in self.cli_namespaces
            or name in self._namespace_param_candidates
        )
        is_param = name in self._function_parameters
        is_guard_param = is_param and name.lower() in _GUARD_NAMES
        producer = self._producer_flags(value)
        if producer is not None:
            self.cli_namespaces[name] = producer
            self.namespace_bases.add(name)
            self.blocked_namespaces.discard(name)
            self.blocked_scalar_params.discard(name)
            return
        guard = self._guard_name(value) if value is not None else None
        dependency_roots = self._namespace_roots(value)
        value_roots = self._alias_roots(value)
        if guard is not None:
            self.var_guards[name] = guard
            self.var_guard_deps[name] = dependency_roots
            self.blocked_scalar_params.discard(name)
            if was_namespace:
                self._block_namespace_variable(name, is_param)
            return
        if isinstance(value, ast.Call):
            callee = _call_name(value, self.aliases).rsplit(".", 1)[-1]
            if callee in self.guard_helpers:
                self.var_guards[name] = "helper:" + callee
                self.var_guard_deps[name] = dependency_roots
                self.blocked_scalar_params.discard(name)
                if was_namespace:
                    self._block_namespace_variable(name, is_param)
                return
            if callee in self.none_rejecting:
                self.none_aliases.add(name)
                if was_namespace:
                    self._block_namespace_variable(name, is_param)
                return
        if value_roots:
            self.alias_roots[name] = set(value_roots)
            if is_guard_param:
                self.blocked_scalar_params.add(name)
                self._invalidate_paths()
            if was_namespace:
                self._block_namespace_variable(name, is_param)
            return
        if was_namespace:
            self._block_namespace_variable(name, is_param)
        if is_guard_param:
            self.blocked_scalar_params.add(name)
            self._invalidate_paths()

    def _bind_target_roots(self, target: ast.AST, roots: set[str]) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._bind_target_roots(element, roots)
            return
        if isinstance(target, ast.Starred):
            self._bind_target_roots(target.value, roots)
            return
        if isinstance(target, ast.Name):
            self._apply_name_target(target.id, None)
            if roots:
                self.alias_roots[target.id] = set(roots)
            return
        if isinstance(target, (ast.Attribute, ast.Subscript)):
            key = self._path_key(target)
            if key is not None:
                self._clear_alias_prefix(key)
            target_roots = self._namespace_roots(target.value)
            if target_roots:
                self._invalidate_namespaces(target_roots)
            if roots and key is not None:
                self.path_alias_roots[key] = set(roots)
            return
        self._apply_target(target, None)

    def _apply_target(self, target: ast.AST, value: ast.expr | None) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)):
                values = value.elts
                for index, element in enumerate(target.elts):
                    if isinstance(element, ast.Starred):
                        remaining = ast.List(elts=list(values[index:]), ctx=ast.Load())
                        self._apply_target(element, remaining)
                    else:
                        element_value = values[index] if index < len(values) else None
                        self._apply_target(element, element_value)
                return
            roots = self._namespace_roots(value) if value is not None else set()
            if roots:
                self._bind_target_roots(target, roots)
            else:
                for element in target.elts:
                    self._apply_target(element, None)
            return
        if isinstance(target, ast.Starred):
            self._apply_target(target.value, value)
            return
        if isinstance(target, ast.Name):
            self._apply_name_target(target.id, value)
            return
        if isinstance(target, (ast.Attribute, ast.Subscript)):
            key = self._path_key(target)
            if key is not None:
                self._clear_alias_prefix(key)
            roots = self._namespace_roots(target.value)
            if roots:
                self._invalidate_namespaces(roots)
            if value is not None:
                value_roots = self._alias_roots(value)
                if value_roots and key is not None:
                    self.path_alias_roots[key] = set(value_roots)
                    if isinstance(target, ast.Subscript):
                        base_key = self._path_key(target.value)
                        if isinstance(target.value, ast.Name):
                            prior = set(self.alias_roots.get(target.value.id, set()))
                            self.alias_roots[target.value.id] = prior | value_roots
                        elif base_key is not None:
                            prior = set(self.path_alias_roots.get(base_key, set()))
                            self.path_alias_roots[base_key] = prior | value_roots

    def _mutator_roots(self, node: ast.Call) -> set[str]:
        canonical = _call_name(node, self.aliases)
        last = canonical.rsplit(".", 1)[-1]
        roots: set[str] = set()
        if last in {"setattr", "delattr", "setitem", "delitem"}:
            if node.args:
                roots |= self._namespace_roots(node.args[0])
            return roots
        if last in {
            "__setattr__", "__delattr__", "__setitem__", "__delitem__",
            "__iadd__", "__imul__",
        }:
            if node.args:
                roots |= self._namespace_roots(node.args[0])
            if isinstance(node.func, ast.Attribute):
                roots |= self._namespace_roots(node.func.value)
            elif "." in canonical:
                base = canonical.rsplit(".", 1)[0]
                roots |= self._roots_from_path_key(base)
                if base in _BUILTIN_CONTAINER_METHOD_BASES and node.args:
                    roots |= self._namespace_roots(node.args[0])
            return roots
        if last in _NAMESPACE_MUTATOR_METHODS:
            if isinstance(node.func, ast.Attribute):
                roots |= self._namespace_roots(node.func.value)
                base = canonical.rsplit(".", 1)[0]
                if base in _BUILTIN_CONTAINER_METHOD_BASES and node.args:
                    roots |= self._namespace_roots(node.args[0])
            elif "." in canonical:
                base = canonical.rsplit(".", 1)[0]
                roots |= self._roots_from_path_key(base)
                if base in _BUILTIN_CONTAINER_METHOD_BASES and node.args:
                    roots |= self._namespace_roots(node.args[0])
        return roots

    def _roots_from_path_key(self, key: str) -> set[str]:
        if key in self.path_alias_roots:
            return set(self.path_alias_roots[key])
        root = re.split(r"[.\[]", key, maxsplit=1)[0]
        if root in self.alias_roots:
            return set(self.alias_roots[root])
        if root in self.namespace_bases:
            return {root}
        return set()

    def _guard_name(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            if node.id in self.var_guards:
                return self.var_guards[node.id]
            if (
                node.id in self._function_parameters
                and node.id.lower() in _GUARD_NAMES
                and node.id not in self.blocked_scalar_params
            ):
                return node.id.lower()
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id not in self.blocked_namespaces
            and (
                node.value.id in self._function_parameters
                or node.value.id in self.cli_namespaces
            )
            and node.attr.lower() in _GUARD_NAMES
            and (
                node.value.id not in self.cli_namespaces
                or node.attr in self.cli_namespaces[node.value.id]
            )
        ):
            return node.attr.lower()
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "bool"
            and len(node.args) == 1
            and not node.keywords
        ):
            return self._guard_name(node.args[0])
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in self.imported_guards
            and len(node.args) == 1
            and not node.keywords
        ):
            return "confirm_destructive"
        return None

    def _executing_condition(self, condition: ast.expr) -> bool:
        if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.And):
            return any(self._executing_condition(value) for value in condition.values)
        name = self._guard_name(condition)
        if name is not None and not name.startswith("helper:"):
            return name != "dry_run"
        if isinstance(condition, ast.UnaryOp) and isinstance(condition.op, ast.Not):
            return self._guard_name(condition.operand) == "dry_run"
        comparison = self._comparison(condition)
        if comparison is None:
            return False
        name, operator, value = comparison
        if name is None or name.startswith("helper:"):
            return False
        if not isinstance(operator, (ast.Eq, ast.Is)):
            return False
        return not bool(value) if name == "dry_run" else bool(value)

    def _comparison(self, condition: ast.expr) -> tuple[str | None, ast.cmpop, object] | None:
        if not isinstance(condition, ast.Compare) or len(condition.ops) != 1 or len(condition.comparators) != 1:
            return None
        name = self._guard_name(condition.left)
        if name is None and isinstance(condition.left, ast.Name) and condition.left.id in self.none_aliases:
            name = "none"
        comparator = condition.comparators[0]
        value = _const_value(comparator, self.consts)
        if value is _UNKNOWN:
            if isinstance(comparator, ast.Constant) and comparator.value is None:
                value = None
            else:
                return None
        return name, condition.ops[0], value

    def _unauthorized_exit(self, condition: ast.expr) -> bool:
        if isinstance(condition, ast.BoolOp):
            values = [self._unauthorized_exit(value) for value in condition.values]
            return all(values) if isinstance(condition.op, ast.And) else any(values)
        if isinstance(condition, ast.UnaryOp) and isinstance(condition.op, ast.Not):
            return self._executing_condition(condition.operand)
        if self._guard_name(condition) == "dry_run":
            return True
        comparison = self._comparison(condition)
        if comparison is None:
            return False
        name, operator, value = comparison
        if name is None:
            return False
        if name == "none":
            return isinstance(operator, (ast.Is, ast.Eq)) and value is None
        if name.startswith("helper:"):
            return isinstance(operator, (ast.NotEq, ast.IsNot)) and (value in (0, False) or value is None)
        if isinstance(operator, ast.NotEq):
            return name != "dry_run" or not bool(value)
        if isinstance(operator, (ast.Eq, ast.Is)):
            return bool(value) if name == "dry_run" else not bool(value)
        return False

    def _guard_kind_atom(self, node: ast.AST) -> str | None:
        name = self._guard_name(node)
        if name is not None:
            return name
        comparison = self._comparison(node)
        if comparison is not None and comparison[0] is not None:
            return comparison[0]
        return None

    def _executing_kinds(self, condition: ast.expr) -> frozenset[str]:
        if isinstance(condition, ast.BoolOp):
            kinds: set[str] = set()
            for value in condition.values:
                if self._executing_condition(value):
                    nested = self._executing_kinds(value)
                    if nested:
                        kinds.update(nested)
                    else:
                        kind = self._guard_kind_atom(value)
                        if kind and not kind.startswith("helper:"):
                            kinds.add("dry_run" if kind == "dry_run" else kind)
            return frozenset(kinds)
        name = self._guard_name(condition)
        if name is not None and not name.startswith("helper:") and name != "dry_run":
            return frozenset({name})
        if isinstance(condition, ast.UnaryOp) and isinstance(condition.op, ast.Not):
            if self._guard_name(condition.operand) == "dry_run":
                return frozenset({"dry_run"})
            return frozenset()
        comparison = self._comparison(condition)
        if comparison is not None:
            name, operator, value = comparison
            if (
                name is not None and not name.startswith("helper:")
                and not isinstance(operator, (ast.NotEq, ast.IsNot))
                and self._executing_condition(condition)
            ):
                return frozenset({name})
        return frozenset()

    def _exit_kinds(self, condition: ast.expr) -> frozenset[str]:
        if isinstance(condition, ast.BoolOp):
            kinds: set[str] = set()
            for value in condition.values:
                if self._unauthorized_exit(value):
                    kinds.update(self._exit_kinds(value))
            return frozenset(kinds)
        if isinstance(condition, ast.UnaryOp) and isinstance(condition.op, ast.Not):
            kind = self._guard_kind_atom(condition.operand)
            return frozenset({kind}) if kind and not kind.startswith("helper:") else frozenset()
        name = self._guard_name(condition)
        if name == "dry_run":
            return frozenset({"dry_run"})
        comparison = self._comparison(condition)
        if comparison is not None:
            name = comparison[0]
            if name is not None and name != "none" and not name.startswith("helper:"):
                return frozenset({name})
        return frozenset()

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        mutated = self._mutator_roots(node)
        if mutated:
            self._invalidate_namespaces(mutated)
        canonical = _call_name(node, self.aliases)
        last = canonical.rsplit(".", 1)[-1]
        if last in _CONTAINER_POPULATING_METHODS:
            base = canonical.rsplit(".", 1)[0] if "." in canonical else ""
            receiver: ast.expr | None = None
            if base in _BUILTIN_CONTAINER_METHOD_BASES and node.args:
                receiver = node.args[0]
            elif isinstance(node.func, ast.Attribute):
                receiver = node.func.value
            if receiver is not None:
                argument_roots: set[str] = set()
                for argument in node.args:
                    argument_roots |= self._alias_roots(argument)
                for keyword in node.keywords:
                    argument_roots |= self._alias_roots(keyword.value)
                if argument_roots:
                    if isinstance(receiver, ast.Name):
                        prior = set(self.alias_roots.get(receiver.id, set()))
                        self.alias_roots[receiver.id] = prior | argument_roots
                    else:
                        key = self._path_key(receiver)
                        if key is not None:
                            prior = set(self.path_alias_roots.get(key, set()))
                            self.path_alias_roots[key] = prior | argument_roots
        if not self.paths:
            common: set[str] = set()
        else:
            common = set.intersection(*(set(path) for path in self.paths))
        kinds = frozenset(common - {"writer_lock"})
        self.call_kinds[id(node)] = kinds
        self.call_lock[id(node)] = "writer_lock" in common
        self.call_confirm[id(node)] = bool(kinds)
        self.call_guards[id(node)] = bool(common)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:  # noqa: N802
        if node.value is not None:
            self._apply_target(node.target, node.value)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        for decorator in node.decorator_list:
            self.visit(decorator)
        for default in [*node.args.defaults, *(value for value in node.args.kw_defaults if value)]:
            self.visit(default)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        self.visit(node.test)
        incoming = self.paths
        executing = self._executing_condition(node.test)
        if executing:
            kinds = self._executing_kinds(node.test)
            self.paths = self._authorize_kinds(incoming, kinds) if kinds else self._authorize(incoming, "guard")
        else:
            self.paths = incoming
        self._visit_statements(node.body)
        body_paths = self.paths
        else_paths = incoming
        continuation_authorized = (
            self._unauthorized_exit(node.test) and not body_paths
            or self._guard_name(node.test) == "dry_run" and bool(node.orelse)
        )
        if continuation_authorized:
            if self._unauthorized_exit(node.test) and not body_paths:
                kinds = self._exit_kinds(node.test)
            else:
                kinds = frozenset({"dry_run"})
            else_paths = self._authorize_kinds(incoming, kinds) if kinds else self._authorize(incoming, "guard")
        self.paths = else_paths
        self._visit_statements(node.orelse)
        self.paths = self._merge([*body_paths, *self.paths])

    def visit_With(self, node: ast.With) -> None:  # noqa: N802
        incoming = self.paths
        current = incoming
        serial = self._invalidation_serial
        for item in node.items:
            self.paths = current
            self.visit(item.context_expr)
            context_roots = self._alias_roots(item.context_expr)
            current = self.paths
            if id(item) in self.lock_items:
                current = self._authorize(current, "writer_lock")
            if item.optional_vars is not None:
                if context_roots:
                    self._bind_target_roots(item.optional_vars, context_roots)
                else:
                    self._apply_target(item.optional_vars, None)
                current = self.paths
        self.paths = current
        self._visit_statements(node.body)
        if self._invalidation_serial != serial:
            incoming = [frozenset(path & {"writer_lock"}) for path in incoming]
        self.paths = incoming

    visit_AsyncWith = visit_With

    def _non_dominating(self, statements: list[ast.stmt], incoming: list[frozenset[str]]) -> None:
        self.paths = incoming
        self._visit_statements(statements)

    def visit_For(self, node: ast.For) -> None:  # noqa: N802
        self.visit(node.iter)
        iter_roots = self._alias_roots(node.iter)
        if iter_roots:
            self._bind_target_roots(node.target, iter_roots)
        else:
            self._apply_target(node.target, None)
        incoming = self.paths
        serial = self._invalidation_serial
        self._non_dominating(node.body, incoming)
        self._non_dominating(node.orelse, incoming)
        if self._invalidation_serial != serial:
            incoming = [frozenset(path & {"writer_lock"}) for path in incoming]
        self.paths = incoming

    visit_AsyncFor = visit_For

    def visit_While(self, node: ast.While) -> None:  # noqa: N802
        self.visit(node.test)
        incoming = self.paths
        serial = self._invalidation_serial
        self._non_dominating(node.body, incoming)
        self._non_dominating(node.orelse, incoming)
        if self._invalidation_serial != serial:
            incoming = [frozenset(path & {"writer_lock"}) for path in incoming]
        self.paths = incoming

    def visit_Try(self, node: ast.Try) -> None:  # noqa: N802
        incoming = self.paths
        serial = self._invalidation_serial
        for statements in [node.body, node.orelse, node.finalbody]:
            self._non_dominating(statements, incoming)
        for handler in node.handlers:
            self._non_dominating(handler.body, incoming)
        if self._invalidation_serial != serial:
            incoming = [frozenset(path & {"writer_lock"}) for path in incoming]
        self.paths = incoming

    visit_TryStar = visit_Try

    def visit_Assign(self, node: ast.Assign) -> None:  # noqa: N802
        for target in node.targets:
            self._apply_target(target, node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:  # noqa: N802
        if isinstance(node.target, ast.Name):
            old_roots = self._namespace_roots(node.target)
            value_roots = self._alias_roots(node.value)
            self._apply_target(node.target, None)
            if old_roots:
                self._invalidate_namespaces(old_roots)
            combined = old_roots | value_roots
            if combined:
                self.alias_roots[node.target.id] = combined
        else:
            self._apply_target(node.target, node.value)
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:  # noqa: N802
        for target in node.targets:
            self._apply_target(target, None)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:  # noqa: N802
        self._apply_target(node.target, node.value)
        self.visit(node.value)

    def _visit_comprehension(self, node: ast.AST, elements: list[ast.expr]) -> None:
        generators = getattr(node, "generators", [])
        for generator in generators:
            self.visit(generator.iter)
            roots = self._alias_roots(generator.iter)
            if roots:
                self._bind_target_roots(generator.target, roots)
            else:
                self._apply_target(generator.target, None)
            for condition in generator.ifs:
                self.visit(condition)
        for element in elements:
            self.visit(element)

    def visit_ListComp(self, node: ast.ListComp) -> None:  # noqa: N802
        self._visit_comprehension(node, [node.elt])

    visit_SetComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp

    def visit_DictComp(self, node: ast.DictComp) -> None:  # noqa: N802
        self._visit_comprehension(node, [node.key, node.value])

    def _collect_guard_param_bases(self, function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        bases: set[str] = set()
        stack: list[ast.AST] = list(function.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in self._function_parameters
                and node.attr.lower() in _GUARD_NAMES
            ):
                bases.add(node.value.id)
            stack.extend(ast.iter_child_nodes(node))
        return bases

    def run(self, function: ast.FunctionDef | ast.AsyncFunctionDef) -> _GuardFacts:
        self._function_parameters = frozenset(
            argument.arg
            for argument in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
        )
        self._namespace_param_candidates = frozenset(self._collect_guard_param_bases(function))
        self.namespace_bases = set(self._namespace_param_candidates)
        self._visit_statements(function.body)
        return _GuardFacts(
            call_guards=self.call_guards,
            call_confirm=self.call_confirm,
            call_lock=self.call_lock,
            call_kinds=self.call_kinds,
        )


@dataclass
class _GuardFacts:
    call_guards: dict[int, bool]
    call_confirm: dict[int, bool]
    call_lock: dict[int, bool]
    call_kinds: dict[int, frozenset[str]]
    _empty: bool = False

    def get(self, call_id: int, default: bool = False) -> bool:
        return self.call_guards.get(call_id, default)


_EMPTY_GUARD_FACTS = _GuardFacts({}, {}, {}, {}, _empty=True)


def _guard_map(
    function: ast.FunctionDef | ast.AsyncFunctionDef | None,
    aliases: dict[str, str],
    consts: dict[str, object],
    guard_helpers: frozenset[str],
    none_rejecting: frozenset[str],
    cli_parsers: dict[str, frozenset[str]],
    imported_guards: frozenset[str] = frozenset(),
    lock_withs: dict[int, str] | None = None,
    helper_flags: dict[str, frozenset[str]] | None = None,
    lock_items: dict[int, str] | None = None,
) -> _GuardFacts:
    if function is None:
        return _EMPTY_GUARD_FACTS
    return _GuardAnalyzer(
        aliases, consts, guard_helpers, none_rejecting, cli_parsers, imported_guards,
        lock_withs, helper_flags, lock_items,
    ).run(function)


# --------------------------------------------------------------------------- #
# writer-lock / validated-path proof for CLI write commands
# --------------------------------------------------------------------------- #
class _CanonicalBindings:
    """Resolve real canonical imports/aliases and reject shadowed/fake names."""

    def __init__(self, tree: ast.Module, module_symbols: dict[str, set[str]]):
        self.module_symbols = module_symbols
        self.symbol_names = {symbol for symbols in module_symbols.values() for symbol in symbols}
        self.module_aliases: dict[str, str] = {}
        local_to_symbol: dict[str, str] = {}
        tainted: set[str] = set()
        tainted_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for item in node.names:
                    local = item.asname or item.name
                    if module in module_symbols and item.name in module_symbols[module]:
                        if local not in tainted:
                            local_to_symbol[local] = item.name
                    elif module == "scripts" and item.name == "_maintenance_safety":
                        # ``from scripts import _maintenance_safety [as alias]``
                        # is a canonical module alias (task-260).
                        self.module_aliases[local] = "scripts._maintenance_safety"
                    elif item.name == "*":
                        for symbol in module_symbols.get(module, set()):
                            tainted.add(symbol)
                    elif local in self.symbol_names or local in local_to_symbol:
                        tainted.add(local)
            elif isinstance(node, ast.Import):
                for item in node.names:
                    if item.asname and item.name in module_symbols:
                        self.module_aliases[item.asname] = item.name
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in self.symbol_names or node.name in local_to_symbol:
                    tainted.add(node.name)
        self.local_to_symbol = local_to_symbol
        for _ in range(4):
            changed = False
            for node in ast.walk(tree):
                targets: list[ast.expr] = []
                value: ast.expr | None = None
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                    value = node.value
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
                    targets = [node.target]
                    value = node.value
                else:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in self.module_aliases:
                        if target.id not in tainted_modules:
                            tainted_modules.add(target.id)
                            changed = True
                        continue
                    if (
                        isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                        and target.value.id in self.module_aliases
                        and target.attr in self.symbol_names
                    ):
                        if target.value.id not in tainted_modules:
                            tainted_modules.add(target.value.id)
                            changed = True
                        continue
                    if not isinstance(target, ast.Name):
                        continue
                    resolved = self._symbol_expr(value) if value is not None else None
                    if resolved is not None and target.id not in tainted and target.id not in tainted_modules:
                        if local_to_symbol.get(target.id) != resolved:
                            local_to_symbol[target.id] = resolved
                            changed = True
                    elif target.id in self.symbol_names or target.id in local_to_symbol or target.id in tainted:
                        if target.id not in tainted:
                            tainted.add(target.id)
                            changed = True
                        if local_to_symbol.pop(target.id, None) is not None:
                            changed = True
            if not changed:
                break
        for name in tainted:
            local_to_symbol.pop(name, None)
        for name in tainted_modules:
            self.module_aliases.pop(name, None)
        self.local_to_symbol = local_to_symbol
        self.canonical_names = frozenset(local_to_symbol)

    def _symbol_expr(self, expr: ast.expr) -> str | None:
        if isinstance(expr, ast.Name):
            return self.local_to_symbol.get(expr.id)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            module = self.module_aliases.get(expr.value.id)
            if module is not None and expr.attr in self.module_symbols.get(module, set()):
                return expr.attr
        return None

    def call_target(self, func: ast.expr) -> tuple[str, str] | None:
        if isinstance(func, ast.Name):
            symbol = self.local_to_symbol.get(func.id)
            return (symbol, "") if symbol else None
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            module = self.module_aliases.get(func.value.id)
            if module is not None and func.attr in self.module_symbols.get(module, set()):
                return func.attr, ""
            base = self.local_to_symbol.get(func.value.id)
            if base is not None:
                return base, func.attr
        return None


def _signature(function: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], dict[str, ast.expr | None]]:
    args = function.args
    positional = [*args.posonlyargs, *args.args]
    defaults: dict[str, ast.expr | None] = {
        argument.arg: None for argument in positional
    }
    for argument, default in zip(positional[len(positional) - len(args.defaults):], args.defaults, strict=True):
        defaults[argument.arg] = default
    names = [argument.arg for argument in positional]
    for argument, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        names.append(argument.arg)
        defaults[argument.arg] = default
    return names, defaults


def _bind_call_args(
    call: ast.Call, names: list[str], defaults: dict[str, ast.expr | None],
) -> dict[str, tuple[bool, ast.expr | None]]:
    bound: dict[str, tuple[bool, ast.expr | None]] = {
        name: (False, defaults.get(name)) for name in names
    }
    for index, node in enumerate(call.args):
        if index < len(names):
            bound[names[index]] = (True, node)
    for keyword in call.keywords:
        if keyword.arg in bound:
            bound[keyword.arg] = (True, keyword.value)
    return bound


class _WriterLockAnalysis:
    """Prove the CLI writer lock from real canonical imports, validated paths,
    call-site dominance and helper bodies; never from names or transactions."""

    def __init__(self, tree: ast.Module, aliases: dict[str, str], *, trusted_helper: bool = True):
        self.tree = tree
        self.functions = {
            node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.signatures = {name: _signature(function) for name, function in self.functions.items()}
        self.lock_bindings = _CanonicalBindings(tree, {_LOCK_MODULE: {"exclusive_update"}})
        context_modules = _CONTEXT_MODULES
        if not trusted_helper:
            context_modules = {
                module: symbols for module, symbols in _CONTEXT_MODULES.items()
                if module not in {"scripts._maintenance_safety", "_maintenance_safety"}
            }
        self.context_bindings = _CanonicalBindings(tree, context_modules)
        self.sorted_nodes: dict[str, list[ast.AST]] = {
            name: sorted(ast.walk(function), key=lambda item: getattr(item, "lineno", 0))
            for name, function in self.functions.items()
        }
        self.validators = self._local_path_validators()
        self.records = self._local_call_records()
        self.pathset_params: dict[str, set[str]] = {name: set() for name in self.functions}
        self.dbpath_params: dict[str, set[str]] = {name: set() for name in self.functions}
        self.store_params: dict[str, set[str]] = {name: set() for name in self.functions}
        self._propagate_path_params()
        self.contexts: dict[str, tuple[set[str], set[str], set[str]]] = {}
        self.locals: dict[str, tuple[set[str], set[str], set[str]]] = {}
        for name in self.functions:
            local = self._scan_locals(
                name, self.pathset_params[name], self.dbpath_params[name], self.store_params[name],
            )
            self.locals[name] = local
            self.contexts[name] = (
                local[0] | self.pathset_params[name],
                local[1] | self.dbpath_params[name],
                local[2] | self.store_params[name],
            )
        self.problems: list[str] = []
        self.lock_factory_params = self._lock_factory_fallbacks()
        self.cond_locks = self._conditional_locks()
        self.lock_items: dict[int, str] = {}
        self.with_locks = self._scan_with_locks()
        self.lock_sites = self._lock_sites()

    # -- path expressions -------------------------------------------------- #
    def _is_path_source_call(self, call: ast.Call) -> bool:
        if isinstance(call.func, ast.Name) and call.func.id in getattr(self, "validators", set()):
            return True
        target = self.context_bindings.call_target(call.func)
        if target:
            symbol, attr = target
            if symbol in {"require_formal_maintenance_paths", "resolve_and_validate_paths"} and not attr:
                return True
            if symbol == "DatabasePathSet" and attr == "from_env":
                return True
        if isinstance(call.func, ast.Attribute) and call.func.attr == "validate":
            inner = call.func.value
            if isinstance(inner, ast.Call):
                inner_target = self.context_bindings.call_target(inner.func)
                if inner_target and inner_target[0] == "DatabasePathSet":
                    return True
        return False

    def _local_path_validators(self) -> set[str]:
        validators: set[str] = set()
        for _ in range(6):
            changed = False
            for name, function in self.functions.items():
                if name in validators:
                    continue
                returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
                if not returns:
                    continue
                if all(
                    node.value is not None and isinstance(node.value, ast.Call)
                    and self._is_path_source_call(node.value)
                    for node in returns
                ):
                    validators.add(name)
                    changed = True
            if not changed:
                break
        return validators

    def _is_store_call(self, call: ast.Call, pathset: set[str], dbpath: set[str], store: set[str]) -> bool:
        target = self.context_bindings.call_target(call.func)
        if not target or target[1] or target[0] not in {"SQLiteStore", "DuckDBStore"}:
            return False
        paths_expr = next((keyword.value for keyword in call.keywords if keyword.arg == "paths"), None)
        if paths_expr is None and call.args:
            paths_expr = call.args[0]
        if paths_expr is None:
            return False
        return self._expr_kind(paths_expr, pathset, dbpath, store) == "paths"

    def _expr_kind(
        self, expr: ast.expr, pathset: set[str], dbpath: set[str], store: set[str],
    ) -> str:
        if isinstance(expr, ast.Name):
            if expr.id in dbpath:
                return "dbpath"
            if expr.id in pathset:
                return "paths"
            if expr.id in store:
                return "store"
            return "other"
        if isinstance(expr, ast.Attribute):
            if expr.attr == "duckdb_path":
                base = expr.value
                if isinstance(base, ast.Name) and base.id in pathset:
                    return "dbpath"
                if (
                    isinstance(base, ast.Attribute) and base.attr == "paths"
                    and isinstance(base.value, ast.Name) and base.value.id in store
                ):
                    return "dbpath"
                if isinstance(base, ast.Call) and self._is_path_source_call(base):
                    return "dbpath"
            return "other"
        if isinstance(expr, ast.Call):
            if self._is_path_source_call(expr):
                return "paths"
            if self._is_store_call(expr, pathset, dbpath, store):
                return "store"
        return "other"

    def _scan_locals(
        self, function_name: str, param_pathset: set[str], param_dbpath: set[str],
        param_store: set[str],
    ) -> tuple[set[str], set[str], set[str]]:
        pathset: set[str] = set()
        dbpath: set[str] = set()
        store: set[str] = set()
        for node in self.sorted_nodes[function_name]:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
                value = node.value
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
                targets = [node.target]
                value = node.value
            else:
                continue
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                pathset.discard(target.id)
                dbpath.discard(target.id)
                store.discard(target.id)
                if value is None:
                    continue
                kind = self._expr_kind(
                    value, pathset | param_pathset, dbpath | param_dbpath, store | param_store,
                )
                if kind == "paths":
                    pathset.add(target.id)
                elif kind == "dbpath":
                    dbpath.add(target.id)
                elif kind == "store":
                    store.add(target.id)
        return pathset, dbpath, store

    # -- call graph parameter propagation ---------------------------------- #
    def _enclosing_function(self, node: ast.AST) -> str | None:
        best: tuple[int, str] | None = None
        for name, function in self.functions.items():
            for child in ast.walk(function):
                if child is node:
                    span = getattr(function, "end_lineno", 0) - function.lineno
                    if best is None or span < best[0]:
                        best = (span, name)
                    break
        return best[1] if best else None

    def _local_call_records(self) -> list[tuple[str, str, ast.Call, dict[str, tuple[bool, ast.expr | None]]]]:
        records: list[tuple[str, str, ast.Call, dict[str, tuple[bool, ast.expr | None]]]] = []
        for caller, _function in self.functions.items():
            for node in self.sorted_nodes[caller]:
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                    continue
                callee = node.func.id
                if callee not in self.functions:
                    continue
                names, defaults = self.signatures[callee]
                records.append((caller, callee, node, _bind_call_args(node, names, defaults)))
        return records

    def _propagate_path_params(self) -> None:
        for _ in range(8):
            contexts: dict[str, tuple[set[str], set[str], set[str]]] = {}
            for name in self.functions:
                local = self._scan_locals(
                    name, self.pathset_params[name], self.dbpath_params[name],
                    self.store_params[name],
                )
                contexts[name] = (
                    local[0] | self.pathset_params[name],
                    local[1] | self.dbpath_params[name],
                    local[2] | self.store_params[name],
                )
            observed: dict[tuple[str, str], list[tuple[bool, str]]] = {}
            for caller, callee, _call, bound in self.records:
                pathset, dbpath, store = contexts[caller]
                for parameter, (present, expression) in bound.items():
                    if not present or expression is None:
                        observed.setdefault((callee, parameter), []).append((False, "other"))
                    else:
                        observed.setdefault((callee, parameter), []).append(
                            (True, self._expr_kind(expression, pathset, dbpath, store))
                        )
            changed = False
            for callee in self.functions:
                for parameter in self.signatures[callee][0]:
                    values = observed.get((callee, parameter), [])
                    for kind, target in (
                        ("paths", self.pathset_params),
                        ("dbpath", self.dbpath_params),
                        ("store", self.store_params),
                    ):
                        ok = bool(values) and all(present and value == kind for present, value in values)
                        if ok and parameter not in target[callee]:
                            target[callee].add(parameter)
                            changed = True
                        elif not ok and parameter in target[callee]:
                            target[callee].discard(parameter)
                            changed = True
            if not changed:
                break

    def _caller_path_problem(
        self, function_name: str, parameter: str, allowed: frozenset[str],
    ) -> tuple[bool, str]:
        sites = [(caller, call, bound) for caller, callee, call, bound in self.records if callee == function_name]
        if not sites:
            return False, "no in-file caller proves the validated path"
        for caller, call, bound in sites:
            present, expression = bound.get(parameter, (False, None))
            if not present or expression is None:
                return False, f"caller line {call.lineno} omits {parameter} (default None/no_lock)"
            pathset, dbpath, store = self.contexts.get(caller, self.contexts.get(function_name, (set(), set(), set())))
            if self._expr_kind(expression, pathset, dbpath, store) not in allowed:
                return False, f"caller line {call.lineno} passes unvalidated path to {parameter}"
        return True, f"all in-file callers pass validated paths through {parameter}"

    # -- conditional lock / lock factory ----------------------------------- #
    def _parent_map(self, function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[int, ast.AST]:
        parents: dict[int, ast.AST] = {}
        for parent in ast.walk(function):
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent
        return parents

    def _is_none_test(self, test: ast.expr, parameter: str) -> bool:
        return (
            isinstance(test, ast.Compare) and len(test.ops) == 1
            and isinstance(test.ops[0], (ast.Is, ast.Eq))
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value is None
            and isinstance(test.left, ast.Name) and test.left.id == parameter
        )

    def _is_noop_context(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        if isinstance(expr.func, ast.Name) and expr.func.id in self.functions:
            body = self.functions[expr.func.id].body
            statements = [
                statement for statement in body
                if not (
                    isinstance(statement, ast.Expr)
                    and isinstance(statement.value, ast.Constant)
                    and isinstance(statement.value.value, str)
                )
            ]
            return (
                len(statements) == 1
                and isinstance(statements[0], ast.Expr)
                and isinstance(statements[0].value, ast.Yield)
            )
        target = self.context_bindings.call_target(expr.func)
        return bool(target and target[0] == "nullcontext")

    def _lock_factory_fallbacks(self) -> dict[str, dict[str, str]]:
        result: dict[str, dict[str, str]] = {}
        for name, function in self.functions.items():
            names, defaults = self.signatures[name]
            parents = self._parent_map(function)
            for parameter in names:
                if parameter not in self.lock_bindings.local_to_symbol:
                    continue
                default = defaults.get(parameter)
                if not (isinstance(default, ast.Constant) and default.value is None):
                    continue
                found = False
                for node in self.sorted_nodes[name]:
                    targets: list[ast.expr] = []
                    value: ast.expr | None = None
                    if isinstance(node, ast.Assign):
                        targets = list(node.targets)
                        value = node.value
                    elif isinstance(node, ast.AnnAssign) and node.value is not None:
                        targets = [node.target]
                        value = node.value
                    else:
                        continue
                    if value is None or self.lock_bindings._symbol_expr(value) != "exclusive_update":
                        continue
                    if not any(isinstance(target, ast.Name) and target.id == parameter for target in targets):
                        continue
                    current: ast.AST | None = node
                    while current is not None:
                        parent = parents.get(id(current))
                        if isinstance(parent, ast.If) and self._is_none_test(parent.test, parameter):
                            found = True
                            break
                        current = parent
                    if found:
                        break
                if not found:
                    continue
                sites = [(caller, call, bound) for caller, callee, call, bound in self.records if callee == name]
                if not sites:
                    self.problems.append(
                        f"lock_factory fallback {name}({parameter}) has no in-file caller"
                    )
                    continue
                okay = True
                for _caller, call, bound in sites:
                    present, expression = bound.get(parameter, (False, None))
                    if not present or (
                        isinstance(expression, ast.Constant) and expression.value is None
                    ):
                        continue
                    if expression is not None and self.lock_bindings._symbol_expr(expression) == "exclusive_update":
                        continue
                    okay = False
                    self.problems.append(
                        f"lock_factory caller line {call.lineno} passes a non-canonical lock to {name}({parameter})"
                    )
                    break
                if okay:
                    result.setdefault(name, {})[parameter] = (
                        "lock_factory fallback to canonical exclusive_update; all in-file callers omit/None/canonical"
                    )
        return result

    def _conditional_locks(self) -> dict[str, dict[str, str]]:
        result: dict[str, dict[str, str]] = {}
        for name, _function in self.functions.items():
            names = set(self.signatures[name][0])
            for node in self.sorted_nodes[name]:
                targets: list[ast.expr] = []
                value: ast.expr | None = None
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                    value = node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    targets = [node.target]
                    value = node.value
                else:
                    continue
                if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                    continue
                if not isinstance(value, ast.IfExp):
                    continue
                conditional = self._conditional_lock_shape(value)
                if conditional is None:
                    continue
                parameter = conditional
                if parameter not in names:
                    continue
                okay, reason = self._caller_path_problem(name, parameter, frozenset({"dbpath"}))
                if not okay:
                    self.problems.append(
                        f"conditional lock at {name}:{node.lineno} cannot authorize writes: {reason}"
                    )
                    continue
                result.setdefault(name, {})[targets[0].id] = (
                    f"conditional:exclusive_update({parameter}) only when {parameter} is not None; "
                    f"callers={reason}; no_lock/no-op branch is not authorized as a lock"
                )
        return result

    def _conditional_lock_shape(self, value: ast.IfExp) -> str | None:
        test, body, orelse = value.test, value.body, value.orelse
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1):
            return None
        if not isinstance(test.left, ast.Name):
            return None
        parameter = test.left.id
        comparator = test.comparators[0]
        if not (isinstance(comparator, ast.Constant) and comparator.value is None):
            return None
        if isinstance(test.ops[0], ast.IsNot):
            lock_branch, noop_branch = body, orelse
        elif isinstance(test.ops[0], ast.Is):
            lock_branch, noop_branch = orelse, body
        else:
            return None
        if not (
            isinstance(lock_branch, ast.Call) and len(lock_branch.args) == 1
            and isinstance(lock_branch.args[0], ast.Name)
            and lock_branch.args[0].id == parameter
            and self.lock_bindings.call_target(lock_branch.func) == ("exclusive_update", "")
        ):
            return None
        if not self._is_noop_context(noop_branch):
            return None
        return parameter

    # -- with-lock detection ----------------------------------------------- #
    def _lock_arg(self, call: ast.Call) -> ast.expr | None:
        if call.args:
            return call.args[0]
        return next((keyword.value for keyword in call.keywords if keyword.arg == "database_path"), None)

    def _lock_context_reason(
        self, expression: ast.expr, function_name: str,
        param_names: set[str], context: tuple[set[str], set[str], set[str]],
    ) -> str:
        if isinstance(expression, ast.Name):
            return self.cond_locks.get(function_name, {}).get(expression.id, "")
        if not isinstance(expression, ast.Call):
            return ""
        func = expression.func
        if isinstance(func, ast.Name) and func.id in param_names:
            fallback = self.lock_factory_params.get(function_name, {}).get(func.id)
            if not fallback:
                return ""
            path_expr = self._lock_arg(expression)
            if path_expr is None or self._expr_kind(path_expr, *context) != "dbpath":
                return ""
            return f"{fallback}; path={ast.unparse(path_expr)}"
        target = self.lock_bindings.call_target(func)
        if not target or target[0] != "exclusive_update":
            return ""
        path_expr = self._lock_arg(expression)
        if path_expr is None or self._expr_kind(path_expr, *context) != "dbpath":
            return ""
        return f"exclusive_update({ast.unparse(path_expr)})"

    def _scan_with_locks(self) -> dict[int, str]:
        with_locks: dict[int, str] = {}
        for name, _function in self.functions.items():
            param_names = set(self.signatures[name][0])
            context = self.contexts[name]
            for node in self.sorted_nodes[name]:
                if not isinstance(node, ast.With):
                    continue
                reasons: list[str] = []
                for item in node.items:
                    reason = self._lock_context_reason(item.context_expr, name, param_names, context)
                    if reason:
                        rendered = f"{name}:{reason}"
                        self.lock_items[id(item)] = rendered
                        reasons.append(rendered)
                if reasons:
                    with_locks[id(node)] = ";".join(reasons)
        return with_locks

    def _lock_sites(self) -> list[str]:
        sites = list(self.with_locks.values())
        for name, mapping in self.cond_locks.items():
            sites.extend(f"{name}:{reason}" for reason in mapping.values())
        for name, mapping in self.lock_factory_params.items():
            sites.extend(f"{name}:{reason}" for reason in mapping.values())
        return sites

    # -- protected DB setup/write calls ------------------------------------ #
    def protected_calls(self) -> list[tuple[ast.Call, str, str]]:
        result: list[tuple[ast.Call, str, str]] = []
        for name, _function in self.functions.items():
            for node in self.sorted_nodes[name]:
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                label = ""
                if isinstance(func, ast.Name):
                    target = self.context_bindings.call_target(func)
                    if target and target[0] == "init_duckdb_schema":
                        label = "schema_init"
                    elif target and target[0] == "backup_tables":
                        label = "backup"
                elif isinstance(func, ast.Attribute) and func.attr in _PROTECTED_DB_METHODS:
                    label = func.attr
                if label:
                    result.append((node, name, label))
        return result



def _membership_bound(test: ast.expr, consts: dict[str, object]) -> tuple[str, frozenset[str]] | None:
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.In)):
        return None
    if not isinstance(test.left, ast.Name):
        return None
    container = _const_value(test.comparators[0], consts)
    if isinstance(container, dict):
        values = frozenset(container)
    elif isinstance(container, (list, tuple, set, frozenset)):
        if not all(isinstance(value, str) for value in container):
            return None
        values = frozenset(container)
    else:
        return None
    if not values or not all(isinstance(value, str) and _is_simple_identifier(value) for value in values):
        return None
    return test.left.id, frozenset(values)


# --------------------------------------------------------------------------- #
# SQL call visitor
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Bounded caller-sensitive SQL provenance
# --------------------------------------------------------------------------- #
class _LiteralSqlProvenance:
    """Resolve only explicit expression/call shapes; never infer SQL from a name.

    Query exceptions need both a structural local factory *and* all call arguments.
    This is deliberately not a general Python evaluator: arbitrary operations,
    external functions and unknown branches do not acquire a proof.
    """

    def __init__(
        self, tree: ast.Module, consts: dict[str, object], aliases: dict[str, str],
    ) -> None:
        self.tree = tree
        self.consts = consts
        self.aliases = aliases
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef | None] = {}
        self.functions_by_id: dict[int, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.nested_functions: dict[int, dict[str, ast.FunctionDef | ast.AsyncFunctionDef | None]] = {}
        self.classes: dict[str, list[ast.ClassDef]] = {}
        self.methods: dict[int, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {}
        # Calls are keyed by the *definition identity*: two classes may define the
        # same method name, and a bound receiver is not a caller argument.
        self.calls: dict[
            int,
            list[tuple[
                ast.Call, ast.FunctionDef | ast.AsyncFunctionDef | None, int, ast.expr | None,
                tuple[ast.ClassDef, ...],
            ]],
        ] = {}
        self.locals: dict[int, dict[str, list[ast.expr]]] = {}
        self.loop_sources: dict[int, dict[str, list[ast.expr]]] = {}
        self.module_values: dict[str, list[ast.expr]] = {}
        self.class_fields: dict[
            int, dict[str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.expr]]]
        ] = {}
        # Every syntactic call site is retried until receiver/argument facts stop
        # growing; a call site that never resolves taints the definitions it could
        # reach instead of silently leaving their parameter proofs complete.
        self.call_sites: list[
            tuple[
                ast.Call, ast.FunctionDef | ast.AsyncFunctionDef | None,
                tuple[ast.ClassDef, ...], tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
            ]
        ] = []
        self.tainted_defs: set[int] = set()
        self.scope_chain: dict[
            int, tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...]
        ] = {}
        self._recorded_calls: set[tuple[int, int]] = set()
        self.parameter_cache: dict[tuple[int, str], list[object] | None] = {}
        self._budget = _PROVENANCE_BUDGET
        self.query_shapes = _readonly_sql_parameters(tree)
        self.query_aliases = _read_query_aliases(tree)
        self.query_returns: dict[int, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.query_implementations: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                self.classes.setdefault(node.name, []).append(node)
                self.methods[id(node)] = {
                    child.name: child for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
        self.method_names: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
        for methods in self.methods.values():
            for name, method in methods.items():
                self.method_names.setdefault(name, []).append(method)
        for statement in tree.body:
            if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if isinstance(statement, ast.Assign):
                    for target in statement.targets:
                        if isinstance(target, ast.Name):
                            self.module_values.setdefault(target.id, []).append(statement.value)
                elif (
                    isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name)
                    and statement.value is not None
                ):
                    self.module_values.setdefault(statement.target.id, []).append(statement.value)
                continue
            self.functions_by_id[id(statement)] = statement
            if statement.name in self.functions:
                self.functions[statement.name] = None
            else:
                self.functions[statement.name] = statement
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            nested: dict[str, ast.FunctionDef | ast.AsyncFunctionDef | None] = {}
            for child in ast.walk(function):
                if child is function or not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if child.name in nested:
                    nested[child.name] = None
                else:
                    nested[child.name] = child
            self.nested_functions[id(function)] = nested
            self.locals[id(function)] = self._local_assignments(function)
            self.loop_sources[id(function)] = {}
            for child in ast.walk(function):
                if isinstance(child, (ast.For, ast.comprehension)) and isinstance(child.target, ast.Name):
                    self.loop_sources[id(function)].setdefault(child.target.id, []).append(child.iter)
            for child in function.body:
                if isinstance(child, ast.FunctionDef) and id(child) in self.query_shapes:
                    self.query_returns[id(child)] = child
                    self.query_implementations.append(child)
        for klass_id, methods in self.methods.items():
            fields: dict[
                str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.expr]]
            ] = {}
            for method in methods.values():
                for node in ast.walk(method):
                    targets: list[ast.expr] = []
                    if isinstance(node, ast.Assign):
                        targets = [target for target in node.targets if isinstance(target, ast.Attribute)]
                        if not targets:
                            continue
                    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Attribute):
                        targets = [node.target]
                        if node.value is None:
                            continue
                    else:
                        continue
                    for target in targets:
                        if (
                            isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id == "self"
                        ):
                            fields.setdefault(target.attr, []).append((method, node.value))
            self.class_fields[klass_id] = fields

        def visit_calls(
            node: ast.AST,
            owner: ast.FunctionDef | ast.AsyncFunctionDef | None = None,
            class_stack: tuple[ast.ClassDef, ...] = (),
            scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...] = (),
        ) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.ClassDef):
                    visit_calls(child, owner, (*class_stack, child), scope)
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.scope_chain[id(child)] = (*scope, child)
                    visit_calls(child, child, class_stack, (*scope, child))
                else:
                    if isinstance(child, ast.Call):
                        self.call_sites.append((child, owner, class_stack, scope))
                    visit_calls(child, owner, class_stack, scope)
        visit_calls(tree)
        self._finalize_calls()

    def _spend(self) -> bool:
        if self._budget <= 0:
            return False
        self._budget -= 1
        return True

    def _single_class(self, name: str) -> ast.ClassDef | None:
        if name in self.aliases:
            # Imported/aliased names have no single file-local class identity;
            # mixing a same-named local class with an external provider is exactly
            # the heuristic this resolver refuses.
            return None
        candidates = self.classes.get(name, [])
        return candidates[0] if len(candidates) == 1 else None

    def _closure_binding(
        self, owner: ast.FunctionDef | ast.AsyncFunctionDef | None, name: str,
    ) -> tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, object] | None:
        """A name captured from an enclosing function's parameter or local."""
        if owner is None:
            return None
        chain = self.scope_chain.get(id(owner), (owner,))
        for function in reversed(chain[:-1]):
            if name in {argument.arg for argument in function.args.args}:
                return "param", function, self._parameter_exprs(function, name, 0)
            assignments = self.locals.get(id(function), {}).get(name)
            if assignments:
                return "local", function, assignments
        return None

    def _is_query_parameter(self, owner: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
        if name not in {argument.arg for argument in owner.args.args}:
            return False
        annotation = next(
            (argument.annotation for argument in owner.args.args if argument.arg == name), None,
        )
        return isinstance(annotation, ast.Name) and annotation.id in self.query_aliases

    @staticmethod
    def _decorators(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        return {node.id for node in function.decorator_list if isinstance(node, ast.Name)}

    def _bound_targets(
        self, klass: ast.ClassDef, attr: str, receiver: ast.expr, *, static_offset: int = 0,
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]]:
        method = self.methods.get(id(klass), {}).get(attr)
        if method is None:
            return []
        decorators = self._decorators(method)
        if "staticmethod" in decorators:
            return [(method, 0, None)]
        if "classmethod" in decorators:
            return [(method, 1, receiver)]
        if static_offset:
            return []
        return [(method, 1, receiver)]

    def _returned_local_function(
        self, outer: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        """A local factory whose body returns exactly one nested function."""
        children = [
            child for child in outer.body
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        returned = {
            node.value.id
            for node in ast.walk(outer)
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Name)
        }
        candidates = [child for child in children if child.name in returned]
        return candidates[0] if len(candidates) == 1 else None

    def _identity_callable(
        self, node: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        depth: int,
    ) -> tuple[list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]], bool]:
        """(proven local targets, unverified boundary) for a callable value.

        Each source is resolved independently: a local factory/definition keeps
        its identity even when a sibling source is a param→param external
        boundary. That boundary is reported, never silently treated as covered
        and never allowed to erase the proven local callers.
        """
        if depth > 32:
            return [], True
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                function = self._factory_function(node.func.id, owner, depth + 1)
                if function is not None:
                    nested = self._returned_local_function(function)
                    return ([(nested, 0, None)], False) if nested is not None else ([], True)
                returned_factory = self._query_return(node.func.id)
                return ([(returned_factory, 0, None)], False) if returned_factory is not None else ([], True)
            return [], True
        if isinstance(node, ast.Name):
            if owner is not None and node.id in {argument.arg for argument in owner.args.args}:
                items = self._parameter_exprs(owner, node.id, depth + 1)
                if not items:
                    return [], True
                targets: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] = []
                unverified = False
                for value, value_owner, _value_stack in items:
                    if (
                        isinstance(value, ast.Name) and value_owner is not None
                        and value.id in {argument.arg for argument in value_owner.args.args}
                    ):
                        # Parameter-to-parameter forwarding: no local identity.
                        unverified = True
                        continue
                    resolved, item_unverified = self._identity_callable(
                        value, value_owner, class_stack, depth + 1,
                    )
                    targets.extend(resolved)
                    unverified = unverified or item_unverified
                return targets, unverified
            if owner is not None:
                assignments = self.locals.get(id(owner), {}).get(node.id)
                if assignments:
                    targets = []
                    unverified = False
                    for value in assignments:
                        resolved, item_unverified = self._identity_callable(
                            value, owner, class_stack, depth + 1,
                        )
                        targets.extend(resolved)
                        unverified = unverified or item_unverified
                    return targets, unverified
            function = self.functions.get(node.id)
            return ([(function, 0, None)], False) if function is not None else ([], True)
        if isinstance(node, ast.Attribute):
            resolved = self._attribute_targets(node, owner, class_stack, depth + 1)
            return (resolved, False) if resolved else ([], True)
        if isinstance(node, ast.IfExp):
            body, body_unverified = self._identity_callable(node.body, owner, class_stack, depth + 1)
            fallback, fallback_unverified = self._identity_callable(
                node.orelse, owner, class_stack, depth + 1,
            )
            return [*body, *fallback], body_unverified or fallback_unverified
        return [], True

    def _factory_function(
        self, name: str,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        depth: int,
    ) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        """A module/nested function, following single-name local/module aliases."""
        if depth > 32:
            return None
        function = self.functions.get(name)
        if function is not None:
            return function
        if owner is not None:
            assignments = self.locals.get(id(owner), {}).get(name)
            if assignments is not None:
                if len(assignments) != 1 or not isinstance(assignments[0], ast.Name):
                    return None
                return self._factory_function(assignments[0].id, owner, depth + 1)
        module_values = self.module_values.get(name)
        if module_values is not None:
            if len(module_values) != 1 or not isinstance(module_values[0], ast.Name):
                return None
            return self._factory_function(module_values[0].id, None, depth + 1)
        return None

    def _field_callable_targets(
        self, klass: ast.ClassDef,
        fields: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.expr]],
        depth: int,
    ) -> tuple[
        list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]], bool,
    ]:
        """Per-assignment identity: proven local targets survive a sibling
        external/unverified source instead of collapsing the whole field.

        A param-to-param or otherwise unverifiable assignment is only an
        explicit external boundary marker; it never erases proven local callers
        and never claims they cover every runtime value of the field.
        """
        targets: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] = []
        unverified = False
        for method, value in fields:
            resolved, item_unverified = self._identity_callable(value, method, (klass,), depth + 1)
            targets.extend(resolved)
            unverified = unverified or item_unverified
        unique: dict[int, tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] = {}
        for target in targets:
            unique.setdefault(id(target[0]), target)
        return list(unique.values()), unverified

    @staticmethod
    def _bindings(
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        call: ast.Call, offset: int, receiver: ast.expr | None,
    ) -> dict[str, ast.expr] | None:
        if any(isinstance(argument, ast.Starred) for argument in call.args):
            return None
        if any(keyword.arg is None for keyword in call.keywords):
            return None
        positional = [argument.arg for argument in function.args.args]
        bindings: dict[str, ast.expr] = {}
        if offset and positional:
            # A bound receiver is the implicit first parameter, not arg[0].
            bindings[positional[0]] = receiver if receiver is not None else ast.Constant(value=None)
        for index, argument in enumerate(call.args, start=offset):
            if index < len(positional):
                bindings[positional[index]] = argument
        defaults_start = len(positional) - len(function.args.defaults)
        for arg, default in zip(positional[defaults_start:], function.args.defaults, strict=True):
            bindings.setdefault(arg, default)
        for keyword in call.keywords:
            if keyword.arg is not None:
                bindings[keyword.arg] = keyword.value
        return bindings

    def _parameter_exprs(
        self, function: ast.FunctionDef | ast.AsyncFunctionDef, name: str, depth: int,
    ) -> list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] | None:
        if depth > 32:
            return None
        calls = self.calls.get(id(function), [])
        if not calls:
            return None
        items: list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] = []
        for call, caller, offset, receiver, caller_stack in calls:
            bindings = self._bindings(function, call, offset, receiver)
            if bindings is None or name not in bindings:
                return None
            items.append((bindings[name], caller, caller_stack))
        return items

    def _instance_classes(
        self, node: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...], depth: int,
    ) -> list[ast.ClassDef] | None:
        if depth > 32:
            return None
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                klass = self._single_class(node.func.id)
                return [klass] if klass is not None else None
            if (
                isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id in self.aliases
            ):
                klass = self._single_class(node.func.attr)
                return [klass] if klass is not None else None
            return None
        if isinstance(node, ast.Name):
            if owner is not None and node.id in {argument.arg for argument in owner.args.args}:
                items = self._parameter_exprs(owner, node.id, depth + 1)
                return self._resolve_instance_items(items, depth + 1) if items is not None else None
            if owner is not None:
                assignments = self.locals.get(id(owner), {}).get(node.id)
                if assignments:
                    items = [(value, owner, class_stack) for value in assignments]
                    return self._resolve_instance_items(items, depth + 1)
            closure = self._closure_binding(owner, node.id)
            if closure is not None:
                kind, function, values = closure
                if kind == "param":
                    return (
                        self._resolve_instance_items(values, depth + 1)
                        if values is not None else None
                    )
                return self._resolve_instance_items(
                    [(value, function, class_stack) for value in values], depth + 1,
                )
            module_values = self.module_values.get(node.id)
            if module_values:
                return self._resolve_instance_items(
                    [(value, None, ()) for value in module_values], depth + 1,
                )
            return None
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"} and class_stack:
                values = self.class_fields.get(id(class_stack[-1]), {}).get(node.attr)
                if not values:
                    return None
                return self._resolve_instance_items([
                    (value, method, (class_stack[-1],)) for method, value in values
                ], depth + 1)
            return None
        if isinstance(node, ast.IfExp):
            left = self._instance_classes(node.body, owner, class_stack, depth + 1)
            right = self._instance_classes(node.orelse, owner, class_stack, depth + 1)
            if left is None or right is None:
                return None
            return [*left, *right]
        return None

    def _resolve_instance_items(
        self,
        items: list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] | None,
        depth: int,
    ) -> list[ast.ClassDef] | None:
        if items is None:
            return None
        classes: list[ast.ClassDef] = []
        for value, value_owner, value_stack in items:
            resolved = self._instance_classes(value, value_owner, value_stack, depth + 1)
            if resolved is None:
                return None
            classes.extend(resolved)
        return classes or None

    def _external_instance(
        self, node: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...], depth: int,
    ) -> bool:
        """True when the value is provably an instance of a non-local class.

        ``SQLiteStore(paths=...)`` is an external object: an unresolved method on
        it says nothing about a same-named local class, so it must not taint one.
        A bare unknown parameter (no call sites) is *not* external.
        """
        if depth > 32:
            return False
        if isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Name):
                return (
                    self._single_class(function.id) is None
                    and function.id not in self.functions
                )
            if isinstance(function, ast.Attribute):
                root: ast.expr = function
                while isinstance(root, ast.Attribute):
                    root = root.value
                return isinstance(root, ast.Name) and root.id in self.aliases
            return False
        if isinstance(node, ast.Name):
            if owner is not None and node.id in {argument.arg for argument in owner.args.args}:
                items = self._parameter_exprs(owner, node.id, depth + 1)
                if not items:
                    return False
                return all(
                    self._external_instance(value, value_owner, value_stack, depth + 1)
                    for value, value_owner, value_stack in items
                )
            if owner is not None:
                assignments = self.locals.get(id(owner), {}).get(node.id)
                if assignments:
                    return all(
                        self._external_instance(value, owner, class_stack, depth + 1)
                        for value in assignments
                    )
            closure = self._closure_binding(owner, node.id)
            if closure is not None:
                kind, function, values = closure
                if kind == "param":
                    if not values:
                        return False
                    return all(
                        self._external_instance(value, value_owner, value_stack, depth + 1)
                        for value, value_owner, value_stack in values
                    )
                return all(
                    self._external_instance(value, function, class_stack, depth + 1)
                    for value in values
                )
            return False
        if isinstance(node, ast.IfExp):
            return self._external_instance(node.body, owner, class_stack, depth + 1) and self._external_instance(
                node.orelse, owner, class_stack, depth + 1,
            )
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"} and class_stack:
                values = self.class_fields.get(id(class_stack[-1]), {}).get(node.attr)
                if not values:
                    return False
                return all(
                    self._external_instance(value, method, (class_stack[-1],), depth + 1)
                    for method, value in values
                )
            root: ast.expr = node
            while isinstance(root, ast.Attribute):
                root = root.value
            return isinstance(root, ast.Name) and root.id in self.aliases
        return False

    def _attribute_targets(
        self,
        node: ast.Attribute,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        depth: int,
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] | None:
        if depth > 32:
            return None
        attr = node.attr
        receiver = node.value
        if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"}:
            if not class_stack:
                return None
            klass = class_stack[-1]
            targets = self._bound_targets(klass, attr, receiver)
            if targets:
                return targets
            field_values = self.class_fields.get(id(klass), {}).get(attr)
            if field_values is not None:
                resolved, _unverified = self._field_callable_targets(klass, field_values, depth + 1)
                if resolved:
                    # The field holds a locally defined callable/factory result:
                    # its call arguments belong to the same-definition all-callers
                    # proof, so a SELECT sibling can never mask a later DML.
                    return resolved
                # Identity is not file-local (a Query/parameter forwarded from
                # another function): explicit external boundary, not a proof.
                return []
            return None if attr in self.method_names else []
        if isinstance(receiver, ast.Name):
            klass = self._single_class(receiver.id)
            if klass is not None:
                return self._bound_targets(klass, attr, receiver, static_offset=1)
            shadowed = owner is not None and receiver.id in {
                argument.arg for argument in owner.args.args
            }
            if not shadowed and receiver.id in self.aliases:
                # os.path.join(...) / imported-module attribute: external call.
                return []
        classes = self._instance_classes(receiver, owner, class_stack, depth + 1)
        if classes is not None:
            targets = []
            for klass in classes:
                bound = self._bound_targets(klass, attr, receiver)
                if not bound and attr in self.methods.get(id(klass), {}):
                    return None
                targets.extend(bound)
            if targets:
                return targets
            return None if attr in self.method_names else []
        if self._external_instance(receiver, owner, class_stack, depth + 1):
            return []
        return None if attr in self.method_names else []

    def _resolve_callable_items(
        self,
        items: list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] | None,
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] | None:
        if items is None:
            return None
        targets: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] = []
        for value, value_owner, value_stack in items:
            resolved = self._callable_targets(value, value_owner, value_stack, scope, depth + 1)
            if resolved is None:
                return None
            targets.extend(resolved)
        return targets

    def _value_expressions(
        self, node: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...], depth: int,
    ) -> list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] | None:
        if depth > 32:
            return None
        if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            return [(node, owner, class_stack)]
        if isinstance(node, ast.Name):
            if owner is not None and node.id in {argument.arg for argument in owner.args.args}:
                return self._parameter_exprs(owner, node.id, depth + 1)
            if owner is not None:
                assignments = self.locals.get(id(owner), {}).get(node.id)
                if assignments:
                    items: list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] = []
                    for value in assignments:
                        nested = self._value_expressions(value, owner, class_stack, depth + 1)
                        if nested is None:
                            return None
                        items.extend(nested)
                    return items
            closure = self._closure_binding(owner, node.id)
            if closure is not None:
                kind, function, values = closure
                if kind == "param":
                    return values  # type: ignore[return-value]
                items = []
                for value in values:  # type: ignore[union-attr]
                    nested = self._value_expressions(value, function, class_stack, depth + 1)
                    if nested is None:
                        return None
                    items.extend(nested)
                return items
            module_values = self.module_values.get(node.id)
            if module_values:
                items = []
                for value in module_values:
                    nested = self._value_expressions(value, None, (), depth + 1)
                    if nested is None:
                        return None
                    items.extend(nested)
                if items:
                    return items
            return None
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"} and class_stack:
                values = self.class_fields.get(id(class_stack[-1]), {}).get(node.attr)
                if values:
                    items = []
                    for method, value in values:
                        nested = self._value_expressions(value, method, (class_stack[-1],), depth + 1)
                        if nested is None:
                            return None
                        items.extend(nested)
                    return items
            return None
        if isinstance(node, ast.IfExp):
            left = self._value_expressions(node.body, owner, class_stack, depth + 1)
            right = self._value_expressions(node.orelse, owner, class_stack, depth + 1)
            if left is None or right is None:
                return None
            return [*left, *right]
        return None

    def _container_values(
        self, node: ast.Subscript,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...], depth: int,
    ) -> list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] | None:
        if depth > 32:
            return None
        containers = self._value_expressions(node.value, owner, class_stack, depth + 1)
        if containers is None:
            return None
        index = node.slice
        if (
            isinstance(index, ast.Constant) and isinstance(index.value, (int, str))
            and not isinstance(index.value, bool)
        ):
            key: object = index.value
        else:
            key = _UNKNOWN
        items: list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] = []
        for expr, expr_owner, expr_stack in containers:
            if isinstance(expr, ast.Dict):
                matched = [
                    (value, expr_owner, expr_stack)
                    for key_node, value in zip(expr.keys, expr.values, strict=True)
                    if key is _UNKNOWN or (isinstance(key_node, ast.Constant) and key_node.value == key)
                ]
            elif isinstance(expr, (ast.List, ast.Tuple)):
                if key is _UNKNOWN:
                    matched = [(value, expr_owner, expr_stack) for value in expr.elts]
                elif isinstance(key, int) and 0 <= key < len(expr.elts):
                    matched = [(expr.elts[key], expr_owner, expr_stack)]
                else:
                    return None
            else:
                return None
            items.extend(matched)
        return items or None

    def _getattr_targets(
        self, call: ast.Call,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...], depth: int,
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] | None:
        if depth > 8 or len(call.args) < 2:
            return None
        receiver = call.args[0]
        if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"} and class_stack:
            classes: list[ast.ClassDef] | None = [class_stack[-1]]
        else:
            classes = self._instance_classes(receiver, owner, class_stack, depth + 1)
        names = self._string_values(call.args[1], owner, class_stack, depth + 1)
        if classes is not None and names:
            targets: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] = []
            for klass in classes:
                for name in names:
                    bound = self._bound_targets(klass, name, receiver)
                    if not bound:
                        return None
                    targets.extend(bound)
            return targets
        if self._external_instance(receiver, owner, class_stack, depth + 1):
            return []
        return None

    def _string_values(
        self, node: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...], depth: int,
    ) -> list[str] | None:
        values = self._values(node, owner, {}, depth)
        if values is None or not values or not all(isinstance(value, str) for value in values):
            return None
        return list(values)

    def _callable_targets(
        self, node: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] | None:
        """Resolve a callable expression; None means the target set is unknown."""
        if depth > 32:
            return None
        if not self._spend():
            return None
        if isinstance(node, ast.Name):
            return self._name_targets(node.id, owner, class_stack, scope, depth + 1)
        if isinstance(node, ast.Attribute):
            return self._attribute_targets(node, owner, class_stack, depth + 1)
        if isinstance(node, ast.IfExp):
            return self._resolve_callable_items([
                (node.body, owner, class_stack), (node.orelse, owner, class_stack),
            ], scope, depth + 1)
        if isinstance(node, ast.Subscript):
            items = self._container_values(node, owner, class_stack, depth + 1)
            return self._resolve_callable_items(items, scope, depth + 1)
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "getattr" and len(node.args) >= 2
        ):
            return self._getattr_targets(node, owner, class_stack, depth + 1)
        return None

    def _name_targets(
        self, name: str,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] | None:
        if depth > 32:
            return None
        if owner is not None and name in {argument.arg for argument in owner.args.args}:
            if self._is_query_parameter(owner, name):
                return [(implementation, 0, None) for implementation in self.query_implementations]
            items = self._parameter_exprs(owner, name, depth + 1)
            return self._resolve_callable_items(items, scope, depth + 1)
        if owner is not None:
            assignments = self.locals.get(id(owner), {}).get(name)
            if assignments:
                return self._resolve_callable_items(
                    [(value, owner, class_stack) for value in assignments], scope, depth + 1,
                )
            loop_sources = self.loop_sources.get(id(owner), {}).get(name)
            if loop_sources:
                return self._resolve_callable_items(
                    [(value, owner, class_stack) for value in loop_sources], scope, depth + 1,
                )
        if any(name in {argument.arg for argument in function.args.args} for function in scope):
            # A captured parameter could hold any callable; not a module function.
            return None
        for enclosing in reversed(scope):
            nested = self.nested_functions.get(id(enclosing), {})
            if name in nested:
                function = nested[name]
                return [(function, 0, None)] if function is not None else None
        function = self.functions.get(name)
        if function is not None:
            return [(function, 0, None)]
        return []

    def _finalize_calls(self) -> None:
        for _ in range(8):
            changed = False
            self.parameter_cache.clear()
            for call, owner, class_stack, scope in self.call_sites:
                targets = self._resolve_invoke(call, owner, class_stack, scope, 0)
                if targets:
                    for target in targets:
                        if self._add_call(call, owner, class_stack, target):
                            changed = True
            if not changed:
                break
        for call, owner, class_stack, scope in self.call_sites:
            if self._resolve_invoke(call, owner, class_stack, scope, 0) is None:
                self.tainted_defs.update(
                    self._candidate_defs(call, owner, class_stack, scope, 0)
                )

    def _resolve_invoke(
        self, call: ast.Call,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] | None:
        if depth > 32:
            return None
        if not self._spend():
            return None
        if isinstance(call.func, ast.Name):
            shadowed = any(
                call.func.id in {argument.arg for argument in function.args.args}
                for function in scope
            ) or (owner is not None and call.func.id in self.locals.get(id(owner), {}))
            if not shadowed:
                klass = self._single_class(call.func.id)
                if klass is not None:
                    init = self.methods.get(id(klass), {}).get("__init__")
                    return [(init, 1, call)] if init is not None else []
        return self._callable_targets(call.func, owner, class_stack, scope, depth + 1)

    def _add_call(
        self, call: ast.Call,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        target: tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None],
    ) -> bool:
        function, offset, receiver = target
        key = (id(call), id(function))
        if key in self._recorded_calls:
            return False
        self._recorded_calls.add(key)
        self.calls.setdefault(id(function), []).append(
            (call, owner, offset, receiver, class_stack)
        )
        return True

    def _all_method_ids(self) -> set[int]:
        return {
            id(method) for methods in self.method_names.values() for method in methods
        }

    def _candidate_defs(
        self, call: ast.Call,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> set[int]:
        """Definitions an unresolved call site could reach; they lose proofs."""
        if not self._spend():
            return set()
        func = call.func
        if isinstance(func, ast.Attribute):
            attr = func.attr
            receiver = func.value
            if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"} and class_stack:
                klass = class_stack[-1]
                method = self.methods.get(id(klass), {}).get(attr)
                if method is not None:
                    return {id(method)}
                fields = self.class_fields.get(id(klass), {}).get(attr)
                if fields:
                    resolved, _unverified = self._field_callable_targets(klass, fields, depth + 1)
                    if resolved:
                        return {id(target[0]) for target in resolved}
                    # Externally supplied callable: no file-local candidate.
                    return set()
                return self._all_method_ids()
            if isinstance(receiver, ast.Name):
                klass = self._single_class(receiver.id)
                if klass is not None:
                    method = self.methods.get(id(klass), {}).get(attr)
                    return {id(method)} if method is not None else set()
            classes = self._instance_classes(receiver, owner, class_stack, depth + 1)
            if classes:
                return {
                    id(self.methods[id(klass)][attr])
                    for klass in classes
                    if attr in self.methods.get(id(klass), {})
                }
            if self._external_instance(receiver, owner, class_stack, depth + 1):
                return set()
            return {id(method) for method in self.method_names.get(attr, [])}
        if isinstance(func, ast.Subscript):
            items = self._container_values(func, owner, class_stack, depth + 1)
            if not items:
                return set()
            result = set()
            for value, value_owner, value_stack in items:
                targets = self._callable_targets(value, value_owner, value_stack, scope, depth + 1)
                if targets:
                    result.update(id(target[0]) for target in targets)
                else:
                    result.update(self._all_method_ids())
            return result
        if (
            isinstance(func, ast.Call) and isinstance(func.func, ast.Name)
            and func.func.id == "getattr" and len(func.args) >= 2
        ):
            return self._getattr_candidates(func, owner, class_stack, scope, depth + 1)
        if isinstance(func, ast.Name):
            return self._value_candidates(func, owner, class_stack, scope, depth + 1)
        return set()

    def _value_candidates(
        self, node: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> set[int]:
        """Definitions a local alias may hold when its value cannot be pinned."""
        if depth > 32:
            return set()
        if isinstance(node, ast.Name):
            if owner is not None and node.id in {argument.arg for argument in owner.args.args}:
                items = self._parameter_exprs(owner, node.id, depth + 1)
                if not items:
                    return set()
                return self._items_candidates(items, scope, depth + 1)
            if owner is not None:
                assignments = self.locals.get(id(owner), {}).get(node.id)
                if assignments:
                    return self._items_candidates(
                        [(value, owner, class_stack) for value in assignments], scope, depth + 1,
                    )
            return set()
        if isinstance(node, ast.Attribute):
            receiver = node.value
            if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"} and class_stack:
                klass = class_stack[-1]
                method = self.methods.get(id(klass), {}).get(node.attr)
                if method is not None:
                    return {id(method)}
                fields = self.class_fields.get(id(klass), {}).get(node.attr)
                if fields:
                    resolved, _unverified = self._field_callable_targets(klass, fields, depth + 1)
                    if resolved:
                        return {id(target[0]) for target in resolved}
                    return set()
                return set()
            classes = self._instance_classes(receiver, owner, class_stack, depth + 1)
            if classes:
                return {
                    id(self.methods[id(klass)][node.attr])
                    for klass in classes
                    if node.attr in self.methods.get(id(klass), {})
                }
            if self._external_instance(receiver, owner, class_stack, depth + 1):
                return set()
            return {id(method) for method in self.method_names.get(node.attr, [])}
        if isinstance(node, ast.IfExp):
            return self._value_candidates(
                node.body, owner, class_stack, scope, depth + 1,
            ) | self._value_candidates(node.orelse, owner, class_stack, scope, depth + 1)
        if isinstance(node, ast.Subscript):
            items = self._container_values(node, owner, class_stack, depth + 1)
            return self._items_candidates(items, scope, depth + 1)
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "getattr" and len(node.args) >= 2
        ):
            return self._getattr_candidates(node, owner, class_stack, scope, depth + 1)
        return set()

    def _items_candidates(
        self,
        items: list[tuple[ast.expr, ast.FunctionDef | ast.AsyncFunctionDef | None, tuple[ast.ClassDef, ...]]] | None,
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> set[int]:
        if not items:
            return set()
        result: set[int] = set()
        for value, value_owner, value_stack in items:
            targets = self._callable_targets(value, value_owner, value_stack, scope, depth + 1)
            if targets:
                result.update(id(target[0]) for target in targets)
            else:
                result.update(
                    self._value_candidates(value, value_owner, value_stack, scope, depth + 1)
                )
        return result

    def _getattr_candidates(
        self, call: ast.Call,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        scope: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...],
        depth: int,
    ) -> set[int]:
        receiver = call.args[0]
        if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"} and class_stack:
            classes: list[ast.ClassDef] | None = [class_stack[-1]]
        else:
            classes = self._instance_classes(receiver, owner, class_stack, depth + 1)
        names = self._string_values(call.args[1], owner, class_stack, depth + 1)
        if classes is not None:
            if names:
                return {
                    id(self.methods[id(klass)][name])
                    for klass in classes for name in names
                    if name in self.methods.get(id(klass), {})
                }
            return {
                id(method) for klass in classes
                for method in self.methods.get(id(klass), {}).values()
            }
        if self._external_instance(receiver, owner, class_stack, depth + 1):
            return set()
        if names:
            return {
                id(method) for name in names for method in self.method_names.get(name, [])
            }
        return self._all_method_ids()

    @staticmethod
    def _local_assignments(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, list[ast.expr]]:
        result: dict[str, list[ast.expr]] = {}
        for node in ast.walk(function):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        result.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                result.setdefault(node.target.id, []).append(node.value)
        return result

    def sql_values(self, node: ast.expr, owner: ast.FunctionDef | ast.AsyncFunctionDef | None) -> list[str] | None:
        if not self._spend():
            return None
        values = self._values(node, owner, {}, depth=0)
        if values is None or not values or not all(isinstance(value, str) for value in values):
            return None
        return list(values)

    def call_targets(
        self, call: ast.Call,
        owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
    ) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, ast.expr | None]] | None:
        """Local definitions a call resolves to, or None/[] for unknown/external."""
        if not self._spend():
            return None
        return self._callable_targets(call.func, owner, class_stack, (), 0)

    def readonly_parameters(self) -> dict[int, set[str]]:
        result: dict[int, set[str]] = {}
        for function in ast.walk(self.tree):
            if self._budget <= 0:
                break
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if id(function) in self.tainted_defs:
                continue
            for argument in function.args.args:
                values = self._parameter_values(function, argument.arg)
                if values and all(
                    isinstance(value, str) and _readonly_query_sql(value)
                    for value in values
                ):
                    result.setdefault(id(function), set()).add(argument.arg)
        return result

    def _parameter_values(self, function: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> list[object] | None:
        if not self._spend():
            return None
        key = (id(function), name)
        if key in self.parameter_cache:
            return self.parameter_cache[key]
        self.parameter_cache[key] = None  # recursion/unknown fails closed
        if id(function) in self.tainted_defs:
            # An unresolved call site could reach this definition: its callers
            # are not enumerable, so no parameter may acquire a proof.
            return None
        calls = self.calls.get(id(function), [])
        if not calls:
            return None
        result: list[object] = []
        for call, owner, offset, receiver, _class_stack in calls:
            if function in self.query_returns.values() and isinstance(call.func, ast.Name):
                references = self._values(ast.Name(id=function.name, ctx=ast.Load()), owner, {}, depth=0)
                if references is None or function not in references:
                    return None
            bindings = self._bindings(function, call, offset, receiver)
            if bindings is None or name not in bindings:
                return None
            values = self._values(bindings[name], owner, {}, depth=0)
            if values is None:
                return None
            result.extend(values)
        self.parameter_cache[key] = result or None
        return result or None

    def _query_return(self, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        outer = self.functions.get(name)
        if outer is None:
            return None
        children = [child for child in outer.body if isinstance(child, ast.FunctionDef) and id(child) in self.query_shapes]
        if len(children) != 1:
            return None
        child = children[0]
        if any(isinstance(node, ast.Return) and isinstance(node.value, ast.Name) and node.value.id == child.name for node in outer.body):
            return child
        return None

    def _local_call(self, call: ast.Call, owner: ast.FunctionDef | ast.AsyncFunctionDef | None, depth: int) -> list[object] | None:
        if depth >= 16 or not isinstance(call.func, ast.Name):
            return None
        returned_factory = self._query_return(call.func.id)
        if returned_factory is not None:
            return [returned_factory]
        function = self.functions.get(call.func.id)
        if function is None or any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in function.body):
            return None
        names = [argument.arg for argument in function.args.args]
        environment: dict[str, ast.expr] = dict(zip(
            names[len(names)-len(function.args.defaults):], function.args.defaults, strict=True,
        ))
        offset = 1 if names and names[0] in {"self", "cls"} else 0
        for index, argument in enumerate(call.args):
            if index >= len(names) - offset:
                return None
            environment[names[index + offset]] = argument
        for keyword in call.keywords:
            if keyword.arg is None:
                return None
            environment[keyword.arg] = keyword.value
        values: list[object] = []
        for node in ast.walk(function):
            if not isinstance(node, ast.Return) or node.value is None:
                continue
            value = self._values(node.value, function, environment, depth=depth + 1)
            if value is None:
                return None
            values.extend(value)
        return values or None

    def _values(
        self, node: ast.expr, owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        environment: dict[str, ast.expr], depth: int,
    ) -> list[object] | None:
        if depth >= 16:
            return None
        if not self._spend():
            return None
        if isinstance(node, ast.Constant):
            return [node.value] if type(node.value) in {str, int, float, bool} or node.value is None else None
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            values: list[object] = []
            for element in node.elts:
                value = self._values(element, owner, environment, depth + 1)
                if value is None:
                    return None
                values.extend(value)
            return values
        if isinstance(node, ast.Name):
            if node.id in environment:
                return self._values(environment[node.id], owner, {}, depth + 1)
            if owner is not None and node.id in self.locals.get(id(owner), {}):
                values: list[object] = []
                for expression in self.locals[id(owner)][node.id]:
                    value = self._values(expression, owner, environment, depth + 1)
                    if value is None:
                        return None
                    values.extend(value)
                return values
            if (
                owner is not None and node.id not in {argument.arg for argument in owner.args.args}
                and node.id in self.loop_sources.get(id(owner), {})
            ):
                values: list[object] = []
                for expression in self.loop_sources[id(owner)][node.id]:
                    value = self._values(expression, owner, environment, depth + 1)
                    if value is None:
                        return None
                    values.extend(value)
                return values
            if owner is not None and node.id in {argument.arg for argument in owner.args.args}:
                return self._parameter_values(owner, node.id)
            value = self.consts.get(node.id, _UNKNOWN)
            if isinstance(value, str) or type(value) in {int, float, bool}:
                return [value]
            if isinstance(value, (tuple, list, set, frozenset)) and all(isinstance(item, str) for item in value):
                return list(value)
            return None
        if isinstance(node, ast.JoinedStr):
            parts: list[list[object]] = []
            for part in node.values:
                if isinstance(part, ast.Constant):
                    parts.append([part.value] if isinstance(part.value, str) else ["?"])
                elif isinstance(part, ast.FormattedValue):
                    value = self._values(part.value, owner, environment, depth + 1)
                    if value is None:
                        return None
                    parts.append(value)
            result = [""]
            for part in parts:
                if not part or len(result) * len(part) > 64:
                    return None
                result = [prefix + str(value) for prefix in result for value in part]
            return result
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Div, ast.Mod, ast.Pow, ast.Sub)):
            # Keep a numeric SQL token when the expression can only produce a scalar.
            return [1]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            def numeric(value: ast.AST) -> bool:
                return (
                    isinstance(value, ast.Constant) and type(value.value) in {int, float, bool}
                    or isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                    and value.func.id in {"int", "float"} and len(value.args) == 1
                    or isinstance(value, ast.BinOp) and numeric(value.left) and numeric(value.right)
                )
            if numeric(node):
                return [1]
            left = self._values(node.left, owner, environment, depth + 1)
            right = self._values(node.right, owner, environment, depth + 1)
            if left is None or right is None or not all(isinstance(value, str) for value in [*left, *right]):
                return None
            if len(left) * len(right) > 64:
                return None
            return [a + b for a in left for b in right]
        if isinstance(node, ast.IfExp):
            body = self._values(node.body, owner, environment, depth + 1)
            fallback = self._values(node.orelse, owner, environment, depth + 1)
            return None if body is None or fallback is None else [*body, *fallback]
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute) and node.func.attr == "join"
                and isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str)
                and len(node.args) == 1 and isinstance(node.args[0], ast.GeneratorExp)
            ):
                return self._joined_generator(node.func.value.value, node.args[0], owner, environment, depth + 1)
            if (
                isinstance(node.func, ast.Attribute) and node.func.attr in {"strip", "lstrip", "rstrip"}
                and len(node.args) <= 1 and (not node.args or isinstance(node.args[0], ast.Constant))
            ):
                source = self._values(node.func.value, owner, environment, depth + 1)
                if source is None or len(source) != 1 or not isinstance(source[0], str):
                    return None
                result = source[0].strip() if node.func.attr == "strip" else (
                    source[0].lstrip() if node.func.attr == "lstrip" else source[0].rstrip()
                )
                if node.args:
                    result = result.strip(node.args[0].value) if node.func.attr == "strip" else (
                        result.lstrip(node.args[0].value) if node.func.attr == "lstrip" else result.rstrip(node.args[0].value)
                    )
                return [result]
            if (
                isinstance(node.func, ast.Attribute) and node.func.attr == "as_posix"
                and not node.args and not node.keywords
            ):
                # Path presentation only; not a SQL escaping/authority proof.
                return None
            if isinstance(node.func, ast.Name) and node.func.id in {"int", "float"} and len(node.args) == 1:
                return [1]
            if isinstance(node.func, ast.Name) and node.func.id == "str" and len(node.args) == 1:
                return self._values(node.args[0], owner, environment, depth + 1)
            if isinstance(node.func, ast.Name) and node.func.id in {"tuple", "list", "set", "frozenset", "sorted"} and len(node.args) == 1:
                return self._values(node.args[0], owner, environment, depth + 1)
            return self._local_call(node, owner, depth)
        return None

    def _joined_generator(
        self, separator: str, node: ast.GeneratorExp, owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
        environment: dict[str, ast.expr], depth: int,
    ) -> list[object] | None:
        if depth >= 16 or len(node.generators) != 1 or node.generators[0].ifs:
            return None
        generator = node.generators[0]
        if isinstance(node.elt, ast.Constant) and node.elt.value == "?":
            return ["?"]
        choices = self._values(generator.iter, owner, environment, depth + 1)
        if not choices or not isinstance(generator.target, ast.Name) or len(choices) * len(environment) > 64:
            return None
        pieces: list[str] = []
        for choice in choices:
            local_environment = dict(environment)
            local_environment[generator.target.id] = ast.Constant(value=choice)
            value = self._values(node.elt, owner, local_environment, depth + 1)
            if value is None or len(value) != 1 or not isinstance(value[0], str):
                return None
            pieces.append(value[0])
        return [separator.join(pieces)]


class _ReadOnlyConnections:
    """Prove an execute() receiver is an engine-enforced read-only connection.

    Authority is the literal connect() expression bound to a class-valued field
    or property. Class names, docstrings, attribute names, a read_only word in
    an unrelated expression or a settings/update-cycle field are not authority.
    Any rebinding of the field clears the proof.
    """

    def __init__(self, tree: ast.Module, aliases: dict[str, str]) -> None:
        self.aliases = aliases
        self.fields: dict[int, dict[str, str]] = {}
        self.properties: dict[int, dict[str, str]] = {}
        self.assignments: dict[int, dict[str, list[ast.expr]]] = {
            id(function): self._assignments(function)
            for function in ast.walk(tree)
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                self._collect_fields(node)
                self._collect_properties(node)

    @staticmethod
    def _assignments(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, list[ast.expr]]:
        result: dict[str, list[ast.expr]] = {}
        for node in ast.walk(function):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        result.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                result.setdefault(node.target.id, []).append(node.value)
        return result

    def _collect_fields(self, klass: ast.ClassDef) -> None:
        raw: dict[str, list[ast.expr]] = {}
        for node in ast.walk(klass):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                    ):
                        raw.setdefault(target.attr, []).append(node.value)
        proven: dict[str, str] = {}
        for name, values in raw.items():
            kinds = [_readonly_connect_kind(value, self.aliases) for value in values]
            if kinds and all(kind == kinds[0] for kind in kinds) and kinds[0]:
                proven[name] = kinds[0]
        self.fields[id(klass)] = proven

    def _collect_properties(self, klass: ast.ClassDef) -> None:
        proven: dict[str, str] = {}
        for child in klass.body:
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(
                isinstance(decorator, ast.Name) and decorator.id == "property"
                for decorator in child.decorator_list
            ):
                continue
            returns = [node.value for node in ast.walk(child) if isinstance(node, ast.Return) and node.value is not None]
            if len(returns) != 1:
                continue
            value = returns[0]
            kind = _readonly_connect_kind(value, self.aliases)
            if not kind and isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name) and value.value.id == "self":
                kind = self.fields.get(id(klass), {}).get(value.attr, "")
            if kind:
                proven[child.name] = kind
        self.properties[id(klass)] = proven

    def _expr_kind(
        self,
        node: ast.expr,
        function: ast.FunctionDef | ast.AsyncFunctionDef | None,
        class_stack: tuple[ast.ClassDef, ...],
        seen: frozenset[str],
    ) -> str:
        direct = _readonly_connect_kind(node, self.aliases)
        if direct:
            return direct
        if (
            isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "self" and class_stack
        ):
            klass = class_stack[-1]
            return self.properties.get(id(klass), {}).get(node.attr, "") or self.fields.get(id(klass), {}).get(node.attr, "")
        if isinstance(node, ast.Name) and function is not None and node.id not in seen:
            if node.id in {argument.arg for argument in function.args.args}:
                return ""
            assignments = self.assignments.get(id(function), {}).get(node.id, [])
            if not assignments:
                return ""
            kinds = {
                self._expr_kind(value, function, class_stack, seen | {node.id})
                for value in assignments
            }
            if len(kinds) == 1:
                return next(iter(kinds))
        return ""

    def execute_kind(
        self,
        call: ast.Call,
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        class_stack: tuple[ast.ClassDef, ...],
    ) -> str:
        if not isinstance(call.func, ast.Attribute):
            return ""
        return self._expr_kind(call.func.value, function, class_stack, frozenset())


# --------------------------------------------------------------------------- #
# proof-module wiring: only real public results, never name-based exemptions
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _ProofOverlay:
    """Per-call proof metadata; ``covered`` requires a real proven result."""

    covered: bool
    table: str = ""
    op: str = ""
    has_where: bool | None = None
    sql: str = ""
    proof: str = ""
    evidence: str = ""
    proof_status: str = ""
    proof_owners: str = ""
    coverage_kind: str = ""
    rejections: str = ""


_PROOF_MEMO: dict[tuple[object, ...], object] = {}


def _file_key(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return (str(path.resolve()), stat.st_mtime_ns, stat.st_size)


def _memo(key: tuple[object, ...], factory):
    if key in _PROOF_MEMO:
        return _PROOF_MEMO[key]
    value = factory()
    _PROOF_MEMO[key] = value
    return value


def _proof_project_root(path: Path, root: Path) -> Path:
    """Locate the project root that owns app/core/storage/schema.py."""
    candidates: list[Path] = []
    if root.name == "scripts":
        candidates.append(root.parent)
    candidates.extend((root, PROJECT_ROOT))
    for candidate in candidates:
        checker = candidate / "app" / "core" / "storage" / "schema.py"
        if checker.is_file():
            return candidate.resolve()
    return root.resolve()


def _proof_module_name(path: Path, project_root: Path) -> str:
    try:
        return path.resolve().relative_to(project_root).as_posix()
    except ValueError:
        return path.name


def _parents(tree: ast.Module) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
    return parents


def _enclosing_function(
    parents: dict[int, ast.AST], node: ast.AST,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    current: ast.AST | None = node
    while current is not None:
        current = parents.get(id(current))
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
    return None


def _sql_argument_of_call(call: ast.Call) -> ast.expr | None:
    if call.args:
        return call.args[0]
    return next(
        (keyword.value for keyword in call.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS),
        None,
    )


def _top_functions(tree: ast.Module) -> dict[str, list[ast.FunctionDef]]:
    result: dict[str, list[ast.FunctionDef]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            result.setdefault(node.name, []).append(node)
    return result


def _proof_bindings_summary(proof) -> tuple[int, dict[str, int], int]:
    kinds: dict[str, int] = {}
    chain = 0
    for binding in proof.bindings:
        kinds[binding.sql.kind] = kinds.get(binding.sql.kind, 0) + 1
        if not binding.callee.endswith("::_Reader.export"):
            chain += 1
    return chain, kinds, len(proof.bindings)


def _symbolic_call_sql(
    tree: ast.Module, call: ast.Call, consts: dict[str, object],
) -> str | None:
    """Render a pure local SQL-string builder for SELECT-side reads only.

    This is deliberately narrow: it follows literal strings, module constants,
    single-assignment locals and nested local string builders.  Unknown values
    render as ``?`` and the final text must be classified as a read-only SQL
    fact by the real ``_sql_readonly_ast.readonly_sql_fact`` classifier.  Any
    destructive statement is left unproven (``None``), so it still fails closed.
    """
    if not (isinstance(call.func, ast.Name) and isinstance(call.func.id, str)):
        return None
    functions = _top_functions(tree)
    rendered = _render_symbolic_function_call(
        functions, call.func.id, call, consts, stack=(), depth=0,
    )
    if not rendered:
        return None
    if _dangerous_operations(rendered):
        return None
    head = rendered.lstrip().split(None, 1)[0].lower() if rendered.strip() else ""
    if head not in {"select", "with", "pragma", "show", "explain", "values", "describe"}:
        return None
    fact = _sql_readonly_ast.readonly_sql_fact(rendered)
    if fact is not None and fact.kind not in {"select", "readonly_pragma"}:
        return None
    return rendered


def _named_mutations(inventory, name: str):
    """Only mutations that explicitly target ``name`` (not undirected ones)."""
    return tuple(
        mutation for mutation in inventory.mutations()
        if mutation.name == name
    )


def _render_symbolic_function_call(
    functions: dict[str, list[ast.FunctionDef]],
    name: str,
    call: ast.Call,
    consts: dict[str, object],
    *,
    stack: tuple[str, ...],
    depth: int,
) -> str | None:
    definitions = functions.get(name, [])
    if len(definitions) != 1 or name in stack or depth > 8:
        return None
    function = definitions[0]
    if function.decorator_list or function.args.vararg or function.args.kwarg:
        return None
    positional_params = [argument.arg for argument in function.args.args]
    keyword_params = [argument.arg for argument in function.args.kwonlyargs]
    all_params = positional_params + keyword_params
    env: dict[str, str] = {}
    positional = list(call.args)
    if len(positional) > len(positional_params):
        return None
    for index, argument in enumerate(positional):
        rendered = _render_symbolic_expr(
            argument, {}, consts, functions, stack, depth + 1,
        )
        env[positional_params[index]] = rendered if rendered is not None else "?"
    for keyword in call.keywords:
        if keyword.arg is None or keyword.arg not in all_params or keyword.arg in env:
            return None
        rendered = _render_symbolic_expr(
            keyword.value, {}, consts, functions, stack, depth + 1,
        )
        env[keyword.arg] = rendered if rendered is not None else "?"
    positional_defaults = function.args.defaults
    for index, param in enumerate(positional_params):
        if param in env:
            continue
        default_index = index - (len(positional_params) - len(positional_defaults))
        if 0 <= default_index < len(positional_defaults):
            rendered = _render_symbolic_expr(
                positional_defaults[default_index], {}, consts, functions, stack, depth + 1,
            )
            env[param] = rendered if rendered is not None else "?"
        else:
            return None
    for index, param in enumerate(keyword_params):
        if param in env:
            continue
        default = function.args.kw_defaults[index]
        if default is None:
            return None
        rendered = _render_symbolic_expr(
            default, {}, consts, functions, stack, depth + 1,
        )
        env[param] = rendered if rendered is not None else "?"
    local_env = dict(env)
    returned: str | None = None
    for statement in function.body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
            continue
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
            rendered = _render_symbolic_expr(
                statement.value, local_env, consts, functions, stack + (name,), depth + 1,
            )
            local_env[statement.targets[0].id] = rendered if rendered is not None else "?"
            continue
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value is not None:
            rendered = _render_symbolic_expr(
                statement.value, local_env, consts, functions, stack + (name,), depth + 1,
            )
            local_env[statement.target.id] = rendered if rendered is not None else "?"
            continue
        if isinstance(statement, ast.Return):
            if statement.value is None:
                return None
            rendered = _render_symbolic_expr(
                statement.value, local_env, consts, functions, stack + (name,), depth + 1,
            )
            if rendered is None:
                return None
            if returned is not None:
                return None
            returned = rendered
            continue
        return None
    return returned


def _render_symbolic_expr(
    node: ast.expr,
    env: dict[str, str],
    consts: dict[str, object],
    functions: dict[str, list[ast.FunctionDef]],
    stack: tuple[str, ...],
    depth: int,
) -> str | None:
    if depth > 12:
        return None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return node.value
        if node.value is None:
            return "?"
        if isinstance(node.value, (int, float, bool)):
            return str(node.value)
        return "?"
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        value = consts.get(node.id, _UNKNOWN)
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float, bool)):
            return str(value)
        return "?"
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                rendered = _render_symbolic_expr(
                    value.value, env, consts, functions, stack, depth + 1,
                )
                parts.append(rendered if rendered is not None else "?")
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _render_symbolic_expr(node.left, env, consts, functions, stack, depth + 1)
        right = _render_symbolic_expr(node.right, env, consts, functions, stack, depth + 1)
        if left is None or right is None:
            return None
        return left + right
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"strip", "lstrip", "rstrip"}
        and not node.args and not node.keywords
    ):
        return _render_symbolic_expr(node.func.value, env, consts, functions, stack, depth + 1)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return _render_symbolic_function_call(
            functions, node.func.id, node, consts, stack=stack, depth=depth + 1,
        )
    if isinstance(node, ast.Call):
        # Unknown helpers (including str.join over runtime values) stay opaque.
        return "?"
    return "?"


def _factory_returns_function(tree: ast.Module, name: str) -> bool:
    definitions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    if len(definitions) != 1:
        return False
    nested = {
        child.name for child in definitions[0].body if isinstance(child, ast.FunctionDef)
    }
    if not nested:
        return False
    return any(
        isinstance(node.value, ast.Name) and node.value.id in nested
        for node in ast.walk(definitions[0]) if isinstance(node, ast.Return)
    )


def _annotation_is_query(annotation: ast.expr | None) -> bool:
    if annotation is None:
        return False
    text = ast.unparse(annotation)
    return "Query" in text or "Callable" in text


def _class_field_callable_adapter(
    tree: ast.Module, klass: ast.ClassDef, attr: str,
) -> bool:
    """A class field holding a local/typed Query callable is a SQL adapter."""
    parameters: dict[str, ast.expr | None] = {}
    for node in ast.walk(klass):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for argument in [*node.args.args, *node.args.kwonlyargs, *node.args.posonlyargs]:
                parameters.setdefault(argument.arg, argument.annotation)
    for method in (item for item in klass.body if isinstance(item, ast.FunctionDef)):
        for node in ast.walk(method):
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
            for target in targets:
                if not (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                    and target.attr == attr
                ):
                    continue
                value = node.value
                if isinstance(value, ast.Name) and _annotation_is_query(
                    parameters.get(value.id)
                ):
                    return True
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and _factory_returns_function(tree, value.func.id)
                ):
                    return True
    return False


class _DeleteCallVisitor(ast.NodeVisitor):
    def __init__(
        self,
        aliases: dict[str, str],
        consts: dict[str, object],
        quoted_helpers: frozenset[str],
        dispatch_targets: frozenset[str],
    ) -> None:
        self.aliases = aliases
        self.consts = consts
        self.quoted_helpers = quoted_helpers
        self.dispatch_targets = dispatch_targets
        self._function_stack: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        self.calls: list[tuple[ast.Call, ast.FunctionDef | ast.AsyncFunctionDef | None, list[str]]] = []
        self.all_calls: list[tuple[ast.Call, str, str]] = []
        self._sql_scopes: list[dict[str, list[ast.expr]]] = [{}]
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.module_calls: list[ast.Call] = []
        self.entrypoint_calls: list[ast.Call] = []
        self.entrypoint: ast.FunctionDef | None = None
        self._bounds: list[dict[str, frozenset[str]]] = [{}]
        self.sql_identifier_proofs: dict[int, dict[str, str]] = {}
        self.dynamic_sql_values: dict[int, list[str]] = {}
        self._current_sql_call: int | None = None
        self.archive_sources: set[int] = set()
        self._manifest_vars: list[set[str]] = [set()]
        self._archive_narrow: list[bool] = [False]
        self._unknown_sql: set[int] = set()
        self._bound_executors: list[dict[str, str]] = [{}]
        self._class_stack: list[ast.ClassDef] = []
        self.readonly_connections: _ReadOnlyConnections | None = None
        self.literal_provenance: _LiteralSqlProvenance | None = None
        self.readonly_execute_calls: dict[int, str] = {}
        self.sqlite_other_db_calls: list[tuple[ast.Call, ast.FunctionDef | None]] = []
        self.tree: ast.Module | None = None

    def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: N802
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        self._class_stack.append(node)
        for statement in node.body:
            self.visit(statement)
        self._class_stack.pop()

    def visit_For(self, node: ast.For) -> None:  # noqa: N802
        iterator = node.iter
        is_manifest = False
        if isinstance(iterator, ast.Call) and isinstance(iterator.func, ast.Attribute):
            target = iterator.func.value
            is_manifest = (
                iterator.func.attr in {"items", "keys"}
                and isinstance(target, ast.Subscript)
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "tables"
            )
        names: set[str] = set()
        if is_manifest and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif (
            is_manifest and isinstance(node.target, (ast.Tuple, ast.List))
            and node.target.elts and isinstance(node.target.elts[0], ast.Name)
        ):
            names.add(node.target.elts[0].id)
        self.visit(iterator)
        self._manifest_vars.append(names)
        bindings = self._loop_bindings(node)
        self._sql_scopes.append({name: list(expressions) for name, expressions in bindings.items()})
        for statement in node.body:
            self.visit(statement)
        self._sql_scopes.pop()
        self._manifest_vars.pop()
        for statement in node.orelse:
            self.visit(statement)

    def _loop_bindings(self, node: ast.For) -> dict[str, list[ast.expr]]:
        """Bind an iterated dict literal's items/keys/values to the loop target.

        This is deliberately finite: only a literal dict in the same expression is
        bound, and each dict value keeps its own expression identity. A dict whose
        value is unknown stays '?' and any unknown element fails closed.
        """
        iterator = node.iter
        if (
            isinstance(iterator, (ast.List, ast.Tuple, ast.Set))
            and isinstance(node.target, ast.Name)
        ):
            return {node.target.id: list(iterator.elts)}
        if (
            isinstance(iterator, ast.Call) and isinstance(iterator.func, ast.Attribute)
            and isinstance(iterator.func.value, ast.Dict)
        ):
            mapping = iterator.func.value
            attribute = iterator.func.attr
            keys = [key for key in mapping.keys if key is not None]
            values = list(mapping.values)
            target = node.target
            if (
                attribute == "items" and isinstance(target, (ast.Tuple, ast.List))
                and len(target.elts) == 2 and all(isinstance(item, ast.Name) for item in target.elts)
            ):
                return {target.elts[0].id: keys, target.elts[1].id: values}
            if attribute == "keys" and isinstance(target, ast.Name):
                return {target.id: keys}
            if attribute == "values" and isinstance(target, ast.Name):
                return {target.id: values}
        return {}

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        for decorator in node.decorator_list:
            self.visit(decorator)
        for default in [*node.args.defaults, *(value for value in node.args.kw_defaults if value)]:
            self.visit(default)
        self.functions[node.name] = node
        self._function_stack.append(node)
        self._sql_scopes.append({})
        self._bounds.append({})
        self._bound_executors.append({})
        for statement in node.body:
            self.visit(statement)
        self._bounds.pop()
        self._bound_executors.pop()
        self._sql_scopes.pop()
        self._function_stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _visit_entrypoint(self, body: list[ast.stmt]) -> None:
        entrypoint = ast.FunctionDef(
            name="<entrypoint>", body=body, decorator_list=[], returns=None,
            args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
            type_comment=None,
        )
        self.entrypoint = entrypoint
        self.functions[entrypoint.name] = entrypoint
        self._sql_scopes.append({})
        self._bounds.append({})
        self._bound_executors.append({})
        self._function_stack.append(entrypoint)
        for statement in body:
            self.visit(statement)
        self._function_stack.pop()
        self._bounds.pop()
        self._bound_executors.pop()
        self._sql_scopes.pop()

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        is_entrypoint = (
            isinstance(node.test, ast.Compare)
            and len(node.test.ops) == len(node.test.comparators) == 1
            and isinstance(node.test.ops[0], ast.Eq)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
            and isinstance(node.test.comparators[0], ast.Constant)
            and node.test.comparators[0].value == "__main__"
        )
        if self._function_stack or not is_entrypoint or self.entrypoint is not None:
            self.visit(node.test)
            bound = _membership_bound(node.test, self.consts)
            if bound is not None:
                self._bounds[-1][bound[0]] = bound[1]
            test = node.test
            bounded_archive = False
            if (
                isinstance(test, ast.Compare) and len(test.ops) == len(test.comparators) == 1
                and isinstance(test.ops[0], (ast.In, ast.Eq))
                and isinstance(test.left, ast.Name)
                and any(test.left.id in names for names in reversed(self._manifest_vars))
            ):
                registry = _const_value(test.comparators[0], self.consts)
                if isinstance(registry, str):
                    bounded_archive = registry == "raw_response_archive_partitions"
                elif isinstance(registry, (list, tuple, set, frozenset)):
                    bounded_archive = "raw_response_archive_partitions" in registry
            self._archive_narrow.append(bounded_archive)
            for statement in node.body:
                self.visit(statement)
            self._archive_narrow.pop()
            if bound is not None:
                self._bounds[-1].pop(bound[0], None)
            for statement in node.orelse:
                self.visit(statement)
            return
        self._visit_entrypoint(node.body)
        for statement in node.orelse:
            self.visit(statement)

    def _join_sql_parts(self, parts: list[list[str]]) -> list[str]:
        result = [""]
        for part in parts:
            result = [prefix + value for prefix in result for value in part]
        return result

    def _quoted_identifier_value(self, node: ast.expr) -> str | None:
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1):
            return None
        wrappers = getattr(self, "quoted_wrappers", {})
        if node.func.id in wrappers:
            if self._current_sql_call is not None:
                self.sql_identifier_proofs[self._current_sql_call] = {
                    "helper": node.func.id, "suffix": wrappers[node.func.id],
                }
            return _DERIVED_PREFIX
        if node.func.id not in self.quoted_helpers:
            return None
        argument_parts = self._sql_values(node.args[0])
        suffixes: list[str] = []
        for value in argument_parts:
            marker = value.split("?")
            if len(marker) != 2 or not marker[1]:
                return None
            suffixes.append(marker[1])
        if not suffixes or len(set(suffixes)) != 1:
            return None
        suffix = suffixes[0]
        if not _is_simple_identifier(suffix.lstrip("_")):
            return None
        if self._current_sql_call is not None:
            self.sql_identifier_proofs[self._current_sql_call] = {"helper": node.func.id, "suffix": suffix}
        return _DERIVED_PREFIX

    def _sql_values(self, node: ast.expr, seen: frozenset[str] = frozenset()) -> list[str]:
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else ["?"]
        if isinstance(node, ast.JoinedStr):
            parts: list[list[str]] = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append([value.value])
                elif isinstance(value, ast.FormattedValue):
                    rendered = self._quoted_identifier_value(value.value)
                    parts.append([rendered] if rendered else self._sql_values(value.value, seen))
                else:
                    parts.append(["?"])
            return self._join_sql_parts(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._join_sql_parts([self._sql_values(node.left, seen), self._sql_values(node.right, seen)])
        if isinstance(node, ast.Name):
            if node.id in seen:
                return ["?"]
            for scope in reversed(self._bounds):
                if node.id in scope:
                    return sorted(scope[node.id])
            for scope in reversed(self._sql_scopes):
                assignments = scope.get(node.id)
                if assignments is None:
                    continue
                nested_seen = seen | {node.id}
                return [value for assignment in assignments for value in self._sql_values(assignment, nested_seen)]
            if isinstance(self.consts.get(node.id), str):
                return [self.consts[node.id]]
            provenance = getattr(self, "literal_provenance", None)
            if provenance is not None:
                values = provenance.sql_values(node, self._function_stack[-1] if self._function_stack else None)
                if values is not None:
                    return values
            return ["?"]
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "strip" and not node.args and not node.keywords
        ):
            return self._sql_values(node.func.value, seen)
        provenance = getattr(self, "literal_provenance", None)
        if provenance is not None:
            values = provenance.sql_values(node, self._function_stack[-1] if self._function_stack else None)
            if values is not None:
                return values
        resolved = _const_value(node, self.consts)
        if isinstance(resolved, str):
            return [resolved]
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and self.tree is not None
        ):
            rendered = _symbolic_call_sql(self.tree, node, self.consts)
            if rendered is not None:
                return [rendered]
        return ["?"]

    def _sql_values_marked(self, node: ast.expr, seen: frozenset[str] = frozenset()) -> list[str]:
        """Rendered SQL with unresolved dynamic interpolation distinct from a literal `?`."""
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else ["?"]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            wrappers = getattr(self, "quoted_wrappers", {})
            if node.func.id in wrappers:
                if self._current_sql_call is not None:
                    self.sql_identifier_proofs[self._current_sql_call] = {
                        "helper": node.func.id, "suffix": wrappers[node.func.id],
                    }
                return [_DERIVED_PREFIX]
            finite = getattr(self, "finite_literal_functions", {})
            if node.func.id in finite:
                return list(finite[node.func.id])
            if node.func.id in {"int", "float", "len", "abs", "round"} and node.args:
                return ["?"]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join":
            separator = node.func.value
            if (
                isinstance(separator, ast.Constant) and isinstance(separator.value, str)
                and set(separator.value) <= {",", " "} and node.args
            ):
                target = node.args[0]
                element = None
                if isinstance(target, (ast.GeneratorExp, ast.ListComp)):
                    element = target.elt
                elif isinstance(target, ast.BinOp) and isinstance(target.op, ast.Mult):
                    for side in (target.left, target.right):
                        if isinstance(side, ast.List) and len(side.elts) == 1:
                            element = side.elts[0]
                if isinstance(element, ast.Constant) and element.value == "?":
                    return ["?"]
        if (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow))
            and any(
                isinstance(item, ast.Constant) and isinstance(item.value, (int, float))
                for item in ast.walk(node)
            )
            and not any(isinstance(item, (ast.Subscript, ast.Attribute)) for item in ast.walk(node))
        ):
            return ["?"]
        if isinstance(node, ast.JoinedStr):
            parts: list[list[str]] = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append([value.value])
                elif isinstance(value, ast.FormattedValue):
                    rendered = self._quoted_identifier_value(value.value)
                    if rendered:
                        parts.append([rendered])
                    else:
                        marked = self._sql_values_marked(value.value, seen)
                        parts.append(marked if marked != ["?"] else ["?"])
                else:
                    parts.append([_DYNAMIC_FRAGMENT_SENTINEL])
            return self._join_sql_parts(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._join_sql_parts([
                self._sql_values_marked(node.left, seen),
                self._sql_values_marked(node.right, seen),
            ])
        if isinstance(node, ast.Name):
            if node.id in seen:
                return [_DYNAMIC_FRAGMENT_SENTINEL]
            for scope in reversed(self._bounds):
                if node.id in scope:
                    return sorted(scope[node.id])
            for scope in reversed(self._sql_scopes):
                assignments = scope.get(node.id)
                if assignments is None:
                    continue
                nested_seen = seen | {node.id}
                return [value for assignment in assignments for value in self._sql_values_marked(assignment, nested_seen)]
            if isinstance(self.consts.get(node.id), str):
                return [self.consts[node.id]]
            provenance = getattr(self, "literal_provenance", None)
            if provenance is not None:
                values = provenance.sql_values(node, self._function_stack[-1] if self._function_stack else None)
                if values is not None:
                    return values
            return [_DYNAMIC_FRAGMENT_SENTINEL]
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "strip" and not node.args and not node.keywords
        ):
            return self._sql_values_marked(node.func.value, seen)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            wrappers = getattr(self, "quoted_wrappers", {})
            if node.func.id in wrappers:
                if self._current_sql_call is not None:
                    self.sql_identifier_proofs[self._current_sql_call] = {
                        "helper": node.func.id, "suffix": wrappers[node.func.id],
                    }
                return [_DERIVED_PREFIX]
            finite = getattr(self, "finite_literal_functions", {})
            if node.func.id in finite:
                return list(finite[node.func.id])
        provenance = getattr(self, "literal_provenance", None)
        if provenance is not None:
            values = provenance.sql_values(node, self._function_stack[-1] if self._function_stack else None)
            if values is not None:
                return values
        resolved = _const_value(node, self.consts)
        if isinstance(resolved, str):
            return [resolved]
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and self.tree is not None
        ):
            rendered = _symbolic_call_sql(self.tree, node, self.consts)
            if rendered is not None:
                return [rendered]
        return [_DYNAMIC_FRAGMENT_SENTINEL]

    def _record_assignment(self, name: str, value: ast.expr) -> None:
        for scope in self._bounds:
            scope.pop(name, None)
        self._sql_scopes[-1].setdefault(name, []).append(value)

    def visit_Assign(self, node: ast.Assign) -> None:  # noqa: N802
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            self._record_assignment(target.id, node.value)
            if isinstance(node.value, ast.Attribute):
                self._bound_executors[-1][target.id] = _call_name(node.value, self.aliases)
            else:
                self._bound_executors[-1].pop(target.id, None)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:  # noqa: N802
        if isinstance(node.target, ast.Name) and node.value is not None:
            self._record_assignment(node.target.id, node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:  # noqa: N802
        if isinstance(node.target, ast.Name) and isinstance(node.op, ast.Add):
            reference = ast.Name(id=node.target.id, ctx=ast.Load())
            combined = ast.BinOp(left=reference, op=ast.Add(), right=node.value)
            self._record_assignment(node.target.id, combined)
        self.generic_visit(node)

    def _callee_names(self, node: ast.Call) -> list[str]:
        name = _call_name(node, self.aliases)
        if name.endswith(".func"):
            return sorted(self.dispatch_targets) or ["<dynamic-dispatch>"]
        return [name]

    def _sql_argument(self, node: ast.Call) -> tuple[bool, ast.expr | None]:
        supported = isinstance(node.func, ast.Attribute) and node.func.attr in _SQL_SINK_METHODS
        if isinstance(node.func, ast.Name):
            for aliases in reversed(self._bound_executors):
                method = aliases.get(node.func.id, "")
                supported = method.rsplit(".", 1)[-1] in _SQL_SINK_METHODS
                if supported:
                    break
        # Positional payload first, then the explicit ``query=`` / ``sql=``
        # keywords.  A SQL-looking keyword on an unrecognized method, or an
        # unknown receiver/attribute, is never treated as proven safe: it is
        # recorded below as an unproven/dynamic sink just like any other.
        argument = node.args[0] if node.args else next(
            (keyword.value for keyword in node.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS),
            None,
        )
        return supported, argument

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        if self._archive_narrow[-1]:
            self.archive_sources.add(id(node))
        function = self._function_stack[-1] if self._function_stack else None
        supported, argument = self._sql_argument(node)
        if (
            supported
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"query", "read_query", "execute_script", "write_query"}
            and self._class_stack
            and self.tree is not None
            and (
                (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "self"
                    and _class_field_callable_adapter(
                        self.tree, self._class_stack[-1], node.func.attr
                    )
                )
                or (
                    isinstance(node.func.value, ast.Attribute)
                    and isinstance(node.func.value.value, ast.Name)
                    and node.func.value.value.id == "self"
                    and _class_field_callable_adapter(
                        self.tree, self._class_stack[-1], node.func.value.attr
                    )
                )
            )
        ):
            # ``self.query(...)`` holding a Query adapter is a callable field,
            # not a SQLite/DuckDB store sink; the adapter's own execute sink is
            # still audited separately.
            supported = False
        if (
            supported and function is not None and self.literal_provenance is not None
        ):
            # A file-local wrapper (e.g. a Store-style execute method) is audited
            # at its own SQL sink with the bound arguments; counting the call site
            # again would duplicate the same operation.
            targets = self.literal_provenance.call_targets(
                node, function, tuple(self._class_stack)
            )
            if targets:
                supported = False
        readonly_parameter = (
            function is not None and isinstance(argument, ast.Name)
            and argument.id in getattr(self, "readonly_sql_parameters", {}).get(id(function), set())
        )
        sql_values = self._sql_values(argument) if argument is not None else []
        if argument is not None and sql_values:
            self.dynamic_sql_values[id(node)] = self._sql_values_marked(argument)
        readonly_kind = ""
        sqlite_readonly_receiver = False
        if supported and function is not None and self.readonly_connections is not None:
            readonly_kind = self.readonly_connections.execute_kind(
                node, function, tuple(self._class_stack),
            )
            if readonly_kind.startswith("sqlite"):
                sqlite_readonly_receiver = True
                attach_statements = [
                    value for value in sql_values
                    if isinstance(value, str) and _sqlite_attach_sql(value)
                ]
                if attach_statements:
                    # mode=ro protects one database only: ATTACH/DETACH can
                    # create or write another file/schema, so record it as a
                    # violation instead of just dropping the proof.
                    self.sqlite_other_db_calls.append((node, function))
                    readonly_kind = ""
                elif sql_values == ["?"]:
                    # An unknown statement could be ATTACH; keep it unknown.
                    readonly_kind = ""
            if readonly_kind:
                self.readonly_execute_calls[id(node)] = readonly_kind
        if (
            supported and sql_values == ["?"] and not readonly_kind
            and (sqlite_readonly_receiver or not readonly_parameter)
        ):
            self._unknown_sql.add(id(node))
        if (
            supported and argument is not None and sql_values
            and not (readonly_parameter and sql_values == ["?"] and not readonly_kind)
        ):
            previous = self._current_sql_call
            self._current_sql_call = id(node)
            self._sql_values(argument)
            self._current_sql_call = previous
            self.calls.append((node, function, sql_values))
        caller = function.name if function is not None else "<module>"
        for callee in self._callee_names(node):
            self.all_calls.append((node, caller, callee))
        if function is None:
            self.module_calls.append(node)
        elif function is self.entrypoint:
            self.entrypoint_calls.append(node)
        self.generic_visit(node)


# --------------------------------------------------------------------------- #
# scanning
# --------------------------------------------------------------------------- #
def _bindings_summary(proof, class_name: str) -> tuple[int, dict[str, int], int]:
    kinds: dict[str, int] = {}
    chain = 0
    suffix = f"::{class_name}.export"
    for binding in proof.bindings:
        kinds[binding.sql.kind] = kinds.get(binding.sql.kind, 0) + 1
        if not binding.callee.endswith(suffix):
            chain += 1
    return chain, kinds, len(proof.bindings)


def _receiver_proof_overlays(
    tree: ast.Module, path: Path, root: Path,
) -> dict[int, list[_ProofOverlay]]:
    """Wire the real lazy-readonly and strict-select proofs onto read sinks."""
    overlays: dict[int, list[_ProofOverlay]] = {}
    project_root = _proof_project_root(path, root)
    module = _proof_module_name(path, project_root)
    for klass in (node for node in tree.body if isinstance(node, ast.ClassDef)):
        properties: dict[str, ast.FunctionDef] = {}
        for statement in klass.body:
            if not (
                isinstance(statement, ast.FunctionDef)
                and any(isinstance(item, ast.Name) and item.id == "property" for item in statement.decorator_list)
            ):
                continue
            returns = [item for item in ast.walk(statement) if isinstance(item, ast.Return)]
            if (
                len(returns) == 1
                and isinstance(returns[0].value, ast.Attribute)
                and isinstance(returns[0].value.value, ast.Name)
                and returns[0].value.value.id == "self"
            ):
                properties[statement.name] = statement
        if not properties:
            continue
        for method in (item for item in klass.body if isinstance(item, ast.FunctionDef)):
            params = {argument.arg for argument in method.args.args}
            sink_calls: list[tuple[ast.Call, str, str]] = []
            for call in ast.walk(method):
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr in _SQL_SINK_METHODS
                ):
                    continue
                argument = _sql_argument_of_call(call)
                receiver = call.func.value
                if not (
                    isinstance(receiver, ast.Attribute)
                    and isinstance(receiver.value, ast.Name)
                    and receiver.value.id == "self"
                    and isinstance(argument, ast.Name)
                    and argument.id in params
                ):
                    continue
                sink_calls.append((call, receiver.attr, argument.id))
            if not sink_calls:
                continue
            property_names = [name for name in properties if name in {item[1] for item in sink_calls}]
            if not property_names:
                continue
            property_name = property_names[0]
            # ``prove_strict_select_cursor`` internally proves the sqlite
            # receiver property with ``prove_sqlite_lazy_readonly`` and carries
            # that result in its owners/evidence.  Calling both public proofs
            # separately duplicated ~40s of whole-tree work on the real export
            # script, so the lazy result is consumed from this real proof result.
            cursor = _memo(
                ("cursor", _file_key(path), module, klass.name, method.name, property_name, str(project_root)),
                lambda klass=klass, method=method, property_name=property_name: _sql_readonly_ast.prove_strict_select_cursor(
                    tree, module=module, class_name=klass.name,
                    method_name=method.name, connection_property=property_name,
                    project_root=project_root,
                ),
            )
            chain_count, kinds, total = _bindings_summary(cursor, klass.name)
            chain_bindings = [
                binding for binding in cursor.bindings
                if not binding.callee.endswith(f"::{klass.name}.export")
            ]
            all_select = bool(chain_bindings) and all(
                binding.sql.kind in {"select", "readonly_pragma"}
                and binding.sql.statements == 1 and binding.sql.main_only
                for binding in chain_bindings
            )
            proven = cursor.ok and all_select
            if proven:
                lazy_owner = cursor.owners[1] if len(cursor.owners) > 1 else cursor.owners[0]
                lazy_receiver_line = next(
                    (item for item in cursor.evidence if item.startswith("sqlite receiver:")),
                    f"sqlite receiver: {lazy_owner}",
                )
                lazy_factory_line = next(
                    (
                        item for item in cursor.evidence
                        if "open_readonly_sqlite" in item or "factory:" in item
                    ),
                    "factory evidence recorded in cursor proof",
                )
                lazy_evidence = (
                    "sqlite_lazy_readonly: proven (nested receiver proof in "
                    f"prove_strict_select_cursor) owner={lazy_owner}; "
                    f"{lazy_receiver_line}; {lazy_factory_line}"
                )
                cursor_evidence = (
                    f"cursor_strict_select: proven owners={'|'.join(cursor.owners)} "
                    f"chain_bindings={chain_count} kinds={kinds} total={total} "
                    "all_select_or_readonly_pragma=True"
                )
                duck_proof = None
                if any(receiver != property_name for _call, receiver, _arg in sink_calls):
                    duck_proof = _memo(
                        ("duck", _file_key(path), module, str(project_root)),
                        lambda: _sql_readonly_ast.prove_duckdb_read_connection(
                            tree, caller_module=module, project_root=project_root,
                        ),
                    )
                for call, receiver, argument_name in sink_calls:
                    if receiver == property_name:
                        overlay = _ProofOverlay(
                            covered=True, table="<proven_sql>", op="select",
                            has_where=False, sql=f"strict SELECT/PRAGMA at {method.name}({argument_name})",
                            proof="readonly_connection",
                            evidence=(
                                f"{lazy_evidence}; {cursor_evidence}; "
                                f"receiver_owner={module}::{klass.name}.{receiver}; "
                                f"sql_owner={module}::{klass.name}.{method.name}.{argument_name}"
                            ),
                            proof_status="proven",
                            proof_owners=f"{lazy_owner}|{cursor.owners[0]}",
                            coverage_kind="readonly_sql_cursor",
                        )
                    else:
                        duck_evidence = "duckdb_read_connection=not-run"
                        if duck_proof is not None:
                            reject_text = "; ".join(duck_proof.rejections) or "none"
                            duck_evidence = (
                                f"duckdb_read_connection={duck_proof.status} "
                                f"owners={'|'.join(duck_proof.owners)} rejections={reject_text}"
                            )
                        overlay = _ProofOverlay(
                            covered=True, table="<proven_sql>", op="select",
                            has_where=False, sql=f"strict SELECT/PRAGMA at {method.name}({argument_name})",
                            proof="strict_select_cursor",
                            evidence=(
                                f"{cursor_evidence}; receiver_owner={module}::{klass.name}.{receiver} "
                                "caller_owned_not_readonly (statement shape only, not a read-only connection); "
                                f"{duck_evidence}"
                            ),
                            proof_status="proven", proof_owners="|".join(cursor.owners),
                            coverage_kind="strict_select_sql_caller_owned_receiver",
                        )
                    overlays.setdefault(id(call), []).append(overlay)
            else:
                rejections = []
                if not cursor.ok:
                    rejections.append("cursor_strict_select: " + "; ".join(cursor.rejections))
                if cursor.ok and not all_select:
                    rejections.append("cursor_strict_select: bindings are not strict SELECT/readonly_pragma")
                owners = "|".join(cursor.owners)
                for call, _receiver, _argument in sink_calls:
                    overlays.setdefault(id(call), []).append(
                        _ProofOverlay(
                            covered=False, proof_status="unsupported",
                            proof_owners=owners, coverage_kind="proof_rejected",
                            rejections="; ".join(rejections),
                            evidence="readonly/cursor proof attempted but not proven; SQL stays fail-closed",
                        )
                    )
    return overlays


def _fresh_schema_overlays(
    tree: ast.Module, path: Path, root: Path,
) -> dict[int, list[_ProofOverlay]]:
    """Wire the real fresh-destination schema-init proof onto RawStore sinks."""
    overlays: dict[int, list[_ProofOverlay]] = {}
    imports_schema = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "app.core.storage.schema"
        and any(item.name == "init_duckdb_schema" for item in node.names)
        for node in ast.walk(tree)
    )
    has_connect = any(
        isinstance(node, ast.FunctionDef) and node.name == "_connect" for node in tree.body
    )
    if not (imports_schema and has_connect):
        return overlays
    candidates: list[tuple[ast.Call, str, str]] = []
    for klass in (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)):
        for method in (item for item in klass.body if isinstance(item, ast.FunctionDef)):
            params = {argument.arg for argument in method.args.args}
            for call in ast.walk(method):
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr in _SQL_SINK_METHODS
                ):
                    continue
                argument = _sql_argument_of_call(call)
                receiver = call.func.value
                if (
                    isinstance(receiver, ast.Attribute)
                    and isinstance(receiver.value, ast.Name)
                    and receiver.value.id == "self"
                    and isinstance(argument, ast.Name)
                    and argument.id in params
                ):
                    candidates.append((call, method.name, argument.id))
    if not candidates:
        return overlays
    project_root = _proof_project_root(path, root)
    module = _proof_module_name(path, project_root)
    proof = _memo(
        ("fresh", _file_key(path), module, str(project_root)),
        lambda: _sql_readonly_ast.prove_schema_init_fresh_store(
            tree, caller_module=module, project_root=project_root,
        ),
    )
    if proof.ok:
        dml = [binding for binding in proof.bindings if binding.sql.kind == "dml"]
        ddl = [binding for binding in proof.bindings if binding.sql.kind == "ddl"]
        scripts = [binding for binding in proof.bindings if binding.sql.kind == "ddl_script"]
        selects = [binding for binding in proof.bindings if binding.sql.kind == "select"]
        all_fresh = bool(dml) and all(
            "fresh_destination" in binding.sql.permissions and binding.sql.main_only
            and binding.sql.targets for binding in dml
        )
        bounded = all(
            binding.sql.has_where
            for binding in dml if binding.sql.operation in {"update", "delete"}
        )
        targets = sorted({target for binding in dml for target in binding.sql.targets})
        if all_fresh and bounded:
            evidence = (
                f"fresh_only_schema_init: proven owner={proof.owners[0]} "
                f"bindings={len(proof.bindings)} dml={len(dml)} ddl={len(ddl)} "
                f"ddl_script={len(scripts)} select={len(selects)} "
                f"dml_all_fresh_destination={all_fresh} dml_targets={targets} "
                f"update_delete_all_where={bounded}"
            )
            for call, method_name, argument_name in candidates:
                overlays.setdefault(id(call), []).append(
                    _ProofOverlay(
                        covered=True, table="<fresh_destination>", op="schema_init",
                        has_where=False,
                        sql=f"schema init statements via {method_name}({argument_name})",
                        proof="fresh_only_schema_init", evidence=evidence,
                        proof_status="proven", proof_owners="|".join(proof.owners),
                        coverage_kind="fresh_destination_schema_init",
                    )
                )
        else:
            rejection = "fresh_only_schema_init: DML not all fresh/bounded"
            for call, _method, _arg in candidates:
                overlays.setdefault(id(call), []).append(
                    _ProofOverlay(covered=False, proof_status="unsupported",
                                  rejections=rejection, coverage_kind="proof_rejected",
                                  proof_owners="|".join(proof.owners))
                )
    else:
        rejections = "; ".join(proof.rejections)
        for call, _method, _arg in candidates:
            overlays.setdefault(id(call), []).append(
                _ProofOverlay(
                    covered=False, proof_status="unsupported",
                    proof_owners="|".join(proof.owners),
                    coverage_kind="proof_rejected", rejections=rejections,
                    evidence="fresh schema proof attempted but not proven; SQL stays fail-closed",
                )
            )
    return overlays


def _cold_ddl_overlays(
    tree: ast.Module, path: Path,
) -> dict[int, list[_ProofOverlay]]:
    """Wire the real cold-archive DDL proof onto the switch execute sites."""
    overlays: dict[int, list[_ProofOverlay]] = {}
    has_loader = any(
        isinstance(node, ast.FunctionDef) and node.name == "_load_split_module"
        for node in tree.body
    )
    mentions_split = any(
        isinstance(node, ast.Constant) and isinstance(node.value, str)
        and "cold_archive_split.py" in node.value
        for node in ast.walk(tree)
    )
    if not (has_loader and mentions_split):
        return overlays
    dynamic_sinks: list[ast.Call] = []
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        for call in ast.walk(function):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in _SQL_SINK_METHODS
            ):
                continue
            argument = _sql_argument_of_call(call)
            if not isinstance(argument, ast.Constant):
                dynamic_sinks.append(call)
    if not dynamic_sinks:
        return overlays
    proof = _memo(
        ("cold", _file_key(path)),
        lambda: _cold_ddl_ast.prove_cold_archive_ddl(path),
    )
    if not proof.proved or not proof.descriptors:
        rejections = "; ".join(proof.unsupported) or "cold proof unsupported"
        for call in dynamic_sinks:
            overlays.setdefault(id(call), []).append(
                _ProofOverlay(
                    covered=False, proof_status="unsupported",
                    proof_owners="cold_archive_switch.py",
                    coverage_kind="proof_rejected", rejections=rejections,
                    evidence="cold archive DDL proof attempted but not proven; SQL stays fail-closed",
                )
            )
        return overlays
    by_line: dict[int, list[dict]] = {}
    for descriptor in proof.descriptors:
        line = int(descriptor.get("site", {}).get("execute_line", 0))
        by_line.setdefault(line, []).append(descriptor)
    calls_by_line: dict[int, ast.Call] = {
        call.lineno: call for call in dynamic_sinks
    }
    for line, descriptors in by_line.items():
        call = calls_by_line.get(line)
        if call is None:
            continue
        operations = [str(item.get("operation", "")) for item in descriptors]
        entrypoints = sorted({
            str(item.get("authority", {}).get("entrypoint", "")) for item in descriptors
        })
        none_dominates = all(
            bool(item.get("authority", {}).get("none_rejection_dominates")) for item in descriptors
        )
        dry_run_gates = [
            str(item.get("authority", {}).get("dry_run_gate"))
            for item in descriptors if item.get("authority", {}).get("dry_run_gate")
        ]
        table_sets = sorted({
            str(item.get("authority", {}).get("table_set", "")) for item in descriptors
        })
        evidence = (
            f"cold_archive_ddl: status=proved descriptors={len(proof.descriptors)} "
            f"at_line={len(descriptors)} operations={operations} entrypoints={entrypoints} "
            f"table_set={table_sets} none_rejection_dominates={none_dominates} "
            f"dry_run_gate={dry_run_gates or 'not-applicable-create-views'}"
        )
        overlays.setdefault(id(call), []).append(
            _ProofOverlay(
                covered=True, table="<authorized_table>",
                op="ddl" if len(operations) > 1 else operations[0].replace("_", "_"),
                has_where=False,
                sql=f"cold DDL at {line}: {','.join(operations)}",
                proof="cold_archive_ddl", evidence=evidence,
                proof_status="proven", proof_owners="scripts/cold_archive_switch.py",
                coverage_kind="cold_archive_ddl_authorized",
            )
        )
    return overlays


def _canonical_bootstrap_ids(tree: ast.Module) -> set[int]:
    """Node ids of the exact harmless sys.path bootstrap at module import."""
    ids: set[int] = set()
    has_project_root = any(
        isinstance(node, (ast.Assign, ast.AnnAssign))
        and isinstance(
            node.targets[0] if isinstance(node, ast.Assign) else node.target,
            ast.Name,
        )
        and (node.targets[0] if isinstance(node, ast.Assign) else node.target).id == "PROJECT_ROOT"
        for node in tree.body
    )
    if not has_project_root:
        return ids
    for node in tree.body:
        if not isinstance(node, ast.If) or node.orelse:
            continue
        test = node.test
        if not (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.NotIn)
            and isinstance(test.left, ast.Call)
            and isinstance(test.left.func, ast.Name)
            and test.left.func.id == "str"
            and len(test.left.args) == 1
            and isinstance(test.left.args[0], ast.Name)
            and isinstance(test.comparators[0], ast.Attribute)
            and isinstance(test.comparators[0].value, ast.Name)
            and test.comparators[0].value.id == "sys"
            and test.comparators[0].attr == "path"
        ):
            continue
        if len(node.body) != 1 or not isinstance(node.body[0], ast.Expr):
            continue
        call = node.body[0].value
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "insert"
            and isinstance(call.func.value, ast.Attribute)
            and isinstance(call.func.value.value, ast.Name)
            and call.func.value.value.id == "sys"
            and call.func.value.attr == "path"
            and len(call.args) == 2
            and isinstance(call.args[0], ast.Constant)
            and call.args[0].value == 0
        ):
            continue
        second = call.args[1]
        if not (
            isinstance(second, ast.Call)
            and isinstance(second.func, ast.Name)
            and second.func.id == "str"
            and len(second.args) == 1
            and isinstance(second.args[0], ast.Name)
            and second.args[0].id == "PROJECT_ROOT"
        ):
            continue
        ids.update(id(item) for item in ast.walk(node))
        ids.update(id(item) for item in ast.walk(node.body[0]))
    return ids


def _canonical_bootstrap_nodes(tree: ast.Module) -> list[ast.If]:
    ids = _canonical_bootstrap_ids(tree)
    return [
        node for node in tree.body
        if isinstance(node, ast.If) and id(node) in ids
    ]


def _literal_slice_tree(tree: ast.Module) -> ast.Module | None:
    """Copy only the module *body list* minus the exact canonical bootstrap."""
    bootstrap = _canonical_bootstrap_nodes(tree)
    if not bootstrap:
        return None
    bootstrap_ids = {id(node) for node in bootstrap}
    body = [node for node in tree.body if id(node) not in bootstrap_ids]
    return ast.Module(body=body, type_ignores=[])


def _guard_namespace_problem(
    inventory, scopes: set[str], bootstrap_ids: set[int], protected: set[str],
) -> str | None:
    """Bounded namespace guard check; only the canonical bootstrap is benign."""
    for name in ("str", "len"):
        for scope in scopes:
            if inventory.bindings(name, owner=scope):
                return f"guard builtin {name!r} is rebound/shadowed"
    for mutation in inventory.mutations():
        relevant = (
            mutation.scope_id in scopes
            or mutation.affected_scope_id in scopes
            or mutation.native
        )
        if not relevant:
            continue
        if mutation.receiver_kind == "literal_collection" and mutation.source_kind == "literal":
            # A single plain local literal mapping cannot patch guard names.
            continue
        if mutation.name in protected:
            return (
                f"mutation of guard/registry name {mutation.name!r} through "
                f"{mutation.receiver_kind}/{mutation.namespace}"
            )
        if (
            mutation.receiver_kind == "unknown"
            and not mutation.native
            and id(mutation.node) in bootstrap_ids
        ):
            continue
        if mutation.dynamic and (
            mutation.receiver_kind in {"unknown", "object"}
            or mutation.unproven is not None
        ):
            return (
                f"dynamic namespace mutation of {mutation.name or '<dynamic>'} "
                f"through {mutation.receiver_kind}/{mutation.namespace}"
            )
        if mutation.native or mutation.namespace in {
            "module_dict", "builtins", "builtins_dict", "sys.modules",
        }:
            return (
                f"native namespace mutation through "
                f"{mutation.receiver_kind}/{mutation.namespace}"
            )
        if mutation.name is None and (
            mutation.dynamic
            or mutation.unproven is not None
            or mutation.receiver_kind in {"unknown", "object"}
        ):
            return (
                f"dynamic namespace mutation may patch guards through "
                f"{mutation.receiver_kind}/{mutation.namespace}"
            )
    hard = getattr(_sql_literal_ast, "_HARD_UNPROVEN_REASONS", frozenset())
    for unproven in inventory.unproven():
        if unproven.scope_id not in scopes:
            continue
        if id(unproven.node) in bootstrap_ids:
            continue
        if unproven.reason in hard:
            return f"unproven namespace fact: {unproven.reason}"
    return None


def _builder_identity_clean(
    tree: ast.Module, name: str, functions: dict[str, list[ast.FunctionDef]],
) -> bool:
    if len(functions.get(name, [])) != 1:
        return False
    # task-257: use the literal module's shared canonical single-binding fact,
    # not just ast.Name.ctx Store / ast.alias.  BindingInventory facts cover
    # match captures (MatchAs/MatchStar/MatchMapping rest), ``except ... as``,
    # walrus/for/with/delete/import/duplicate/nested rebinds and proof-function
    # or SQL-constant overwrites.  A full-tree audit returning None must never
    # downgrade a canonical rebind into a local overlay.
    if _sql_literal_ast._critical_rebind_problem(tree, name) is not None:
        return False
    call_funcs = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == name:
            if isinstance(node.ctx, ast.Store):
                return False
            if id(node) not in call_funcs:
                return False
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name != name:
            parameters = {
                argument.arg
                for argument in [*node.args.args, *node.args.posonlyargs, *node.args.kwonlyargs]
            }
            if name in parameters:
                return False
        if isinstance(node, ast.alias) and (node.asname or node.name) == name:
            return False
    return True


def _verify_quoted_join(
    expression: ast.expr, codes_name: str, join_var: str, inventory, builder,
) -> bool:
    if not (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Attribute)
        and expression.func.attr == "join"
        and not expression.keywords
        and len(expression.args) == 1
        and isinstance(expression.func.value, ast.Constant)
        and isinstance(expression.func.value.value, str)
    ):
        return False
    generator = expression.args[0]
    if not isinstance(generator, (ast.GeneratorExp, ast.ListComp)):
        return False
    if len(generator.generators) != 1:
        return False
    clause = generator.generators[0]
    if clause.ifs or not isinstance(clause.target, ast.Name):
        return False
    if not (isinstance(clause.iter, ast.Name) and clause.iter.id == codes_name):
        return False
    code_name = clause.target.id
    element = generator.elt
    if not (
        isinstance(element, ast.JoinedStr)
        and len(element.values) == 3
        and isinstance(element.values[0], ast.Constant)
        and element.values[0].value == "'"
        and isinstance(element.values[1], ast.FormattedValue)
        and isinstance(element.values[1].value, ast.Name)
        and element.values[1].value.id == code_name
        and element.values[1].conversion == -1
        and element.values[1].format_spec is None
        and isinstance(element.values[2], ast.Constant)
        and element.values[2].value == "'"
    ):
        return False
    scope = inventory.scope_id_of(builder)
    if scope is None:
        return False
    codes_events = inventory.bindings(codes_name, owner=scope)
    if len(codes_events) != 1 or codes_events[0].kind != "param" or codes_events[0].conditional:
        return False
    join_events = inventory.bindings(join_var, owner=scope, value_only=True)
    if len(join_events) != 1 or join_events[0].conditional or join_events[0].unproven:
        return False
    if _named_mutations(inventory, join_var) or _named_mutations(inventory, codes_name):
        return False
    return not (
        inventory.ambiguity(join_var, owner=scope)
        or inventory.ambiguity(codes_name, owner=scope)
    )



def _numeric_normalizer_proof(
    tree: ast.Module,
    functions: dict[str, list[ast.FunctionDef]],
    consts: dict[str, object],
    inventory,
    name: str,
    bootstrap_ids: set[int],
) -> str | None:
    """Reuse the literal module's strict validator proof on a bounded slice.

    The original validator's strict loop/guard/append/return shape is passed
    through ``_sql_literal_ast._prove_six_digit_validator``.  The only
    transformation is the six-digit default branch, which is first proven here
    from the *original* module literal registry (never guessed or invented).
    """
    definitions = functions.get(name, [])
    if len(definitions) != 1:
        return None
    function = definitions[0]
    if (
        function.decorator_list
        or function.args.vararg
        or function.args.kwarg
        or function.args.posonlyargs
        or function.args.kwonlyargs
        or len(function.args.args) != 1
    ):
        return None
    scope = inventory.scope_id_of(function)
    if scope is None:
        return None
    problem = _guard_namespace_problem(
        inventory, {"<module>", scope}, bootstrap_ids, {"str", "len", name},
    )
    if problem is not None:
        return None
    input_name = function.args.args[0].arg
    body = [
        statement for statement in function.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    default_evidence = "no default branch"
    default_if_index: int | None = None
    default_literal: tuple[str, ...] | None = None
    for index, statement in enumerate(body):
        if not isinstance(statement, ast.If):
            continue
        if default_if_index is not None:
            return None
        if statement.orelse:
            return None
        if not (
            isinstance(statement.test, ast.UnaryOp)
            and isinstance(statement.test.op, ast.Not)
            and isinstance(statement.test.operand, ast.Name)
            and statement.test.operand.id == input_name
            and len(statement.body) == 1
            and isinstance(statement.body[0], ast.Return)
            and statement.body[0].value is not None
        ):
            return None
        default_if_index = index
        returned = statement.body[0].value
        if isinstance(returned, ast.List) and not returned.elts:
            default_evidence = "empty input defaults to empty list"
            continue
        if (
            isinstance(returned, ast.Call)
            and isinstance(returned.func, ast.Name)
            and returned.func.id in {"sorted", "list", "tuple", "set"}
            and len(returned.args) == 1
            and not returned.keywords
            and isinstance(returned.args[0], ast.Name)
        ):
            registry = returned.args[0].id
            registry_events = inventory.bindings(registry, owner=None)
            if (
                len(registry_events) != 1
                or registry_events[0].scope_id != inventory.module_scope_id
                or registry_events[0].kind not in {"assign", "ann_assign"}
                or registry_events[0].conditional
                or registry_events[0].unproven
                or registry_events[0].escape
                or _named_mutations(inventory, registry)
                or inventory.ambiguity(registry)
            ):
                return None
            value = consts.get(registry, _UNKNOWN)
            if not isinstance(value, (tuple, list, frozenset, set)):
                return None
            raw_values = list(value)
            if not all(
                isinstance(item, str) and re.fullmatch(r"[0-9]{6}", item)
                for item in raw_values
            ):
                return None
            if returned.func.id == "sorted":
                raw_values = sorted(raw_values)
            default_literal = tuple(raw_values)
            default_evidence = (
                f"empty input defaults to {returned.func.id}({registry}) literal "
                f"six-digit registry[{len(default_literal)}]"
            )
            continue
        constants = _sql_literal_ast._six_digit_constants(returned)
        if constants is None:
            return None
        default_literal = (
            tuple(constants) if isinstance(returned, (ast.Tuple, ast.List, ast.Set)) else None
        )
        default_evidence = f"empty input defaults to six-digit literals {constants!r}"
    if default_if_index is not None and default_literal is not None:
        proof_function = copy.deepcopy(function)
        proof_body = [
            statement for statement in proof_function.body
            if not (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            )
        ]
        target_if = proof_body[default_if_index]
        assert isinstance(target_if, ast.If)
        target_return = target_if.body[0]
        assert isinstance(target_return, ast.Return)
        literal = ast.Tuple(
            elts=[ast.Constant(value=value) for value in default_literal],
            ctx=ast.Load(),
        )
        ast.copy_location(literal, target_return.value)
        ast.fix_missing_locations(literal)
        target_return.value = literal
    else:
        proof_function = copy.deepcopy(function)
    slice_tree = ast.Module(body=[proof_function], type_ignores=[])
    try:
        evidence = _sql_literal_ast._prove_six_digit_validator(slice_tree, proof_function)
    except _sql_literal_ast._Refused:
        return None
    return (
        f"normalize_codes: _prove_six_digit_validator strict loop+guard+append "
        f"({'; '.join(evidence)}); {default_evidence}"
    )



def _numeric_argument_proof(
    tree: ast.Module,
    expression: ast.expr,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    *,
    functions: dict[str, list[ast.FunctionDef]],
    consts: dict[str, object],
    inventory,
    bootstrap_ids: set[int],
    project_root: Path,
    parents: dict[int, ast.AST],
    depth: int = 0,
    seen: tuple[str, ...] = (),
    strict_local: bool = False,
) -> str | None:
    """Prove an argument is normalized digits at every local source path."""
    if depth > 8:
        return None
    if isinstance(expression, ast.Call):
        if not isinstance(expression.func, ast.Name):
            return None
        name = expression.func.id
        if len(functions.get(name, [])) != 1:
            return None
        if expression.keywords or len(expression.args) != 1:
            return None
        return _numeric_normalizer_proof(
            tree, functions, consts, inventory, name, bootstrap_ids,
        )
    if not isinstance(expression, ast.Name):
        return None
    if owner is None:
        return None
    owner_parameters = {
        argument.arg
        for argument in [*owner.args.args, *owner.args.posonlyargs, *owner.args.kwonlyargs]
    }
    if expression.id in owner_parameters:
        if owner.name in seen:
            return None
        call_sites = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == owner.name
        ]
        if not call_sites:
            return None
        loads = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id == owner.name
            and isinstance(node.ctx, ast.Load)
        ]
        call_funcs = {id(call.func) for call in call_sites}
        if len(loads) != len(call_sites) or any(id(node) not in call_funcs for node in loads):
            return None
        parameter_names = [
            argument.arg
            for argument in [*owner.args.args, *owner.args.posonlyargs, *owner.args.kwonlyargs]
        ]
        position = parameter_names.index(expression.id)
        evidences: list[str] = []
        for call in call_sites:
            if call.keywords and any(keyword.arg is None for keyword in call.keywords):
                return None
            keyword = next(
                (item for item in call.keywords if item.arg == expression.id), None,
            )
            if keyword is not None:
                argument = keyword.value
            elif position < len(call.args):
                argument = call.args[position]
            else:
                return None
            caller_owner = _enclosing_function(parents, call)
            proof = _numeric_argument_proof(
                tree, argument, caller_owner,
                functions=functions, consts=consts, inventory=inventory,
                bootstrap_ids=bootstrap_ids, project_root=project_root,
                parents=parents, depth=depth + 1, seen=seen + (owner.name,),
                strict_local=False,
            )
            if proof is None:
                return None
            evidences.append(f"{call.lineno}:{ast.unparse(argument)} <- {proof}")
        return f"{owner.name}.{expression.id} all_call_sites[" + "; ".join(evidences) + "]"
    events = inventory.bindings(expression.id, owner=owner, value_only=True)
    if len(events) != 1:
        return None
    event = events[0]
    if (
        event.kind not in {"assign", "ann_assign"}
        or event.conditional
        or event.unproven
        or event.escape
    ):
        return None
    if _named_mutations(inventory, expression.id):
        return None
    if inventory.ambiguity(expression.id, owner=owner):
        return None
    node = event.node
    if isinstance(node, ast.Assign):
        if (
            len(node.targets) != 1
            or not isinstance(node.targets[0], ast.Name)
            or node.targets[0].id != expression.id
            or node.value is None
        ):
            return None
        value = node.value
    elif isinstance(node, ast.AnnAssign):
        if (
            not isinstance(node.target, ast.Name)
            or node.target.id != expression.id
            or node.value is None
        ):
            return None
        value = node.value
    else:
        return None
    if strict_local and not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and len(functions.get(value.func.id, [])) == 1
            and not value.keywords
            and len(value.args) == 1
            and isinstance(value.args[0], ast.Name)
            and value.args[0].id in owner_parameters
        ):
        return None
    proof = _numeric_argument_proof(
        tree, value, owner,
        functions=functions, consts=consts, inventory=inventory,
        bootstrap_ids=bootstrap_ids, project_root=project_root,
        parents=parents, depth=depth + 1, seen=seen,
        strict_local=strict_local,
    )
    if proof is None:
        return None
    return f"{expression.id}<-line{node.lineno}:{proof}"



def _local_update_contract_overlay(
    tree: ast.Module,
    arg_call: ast.Call,
    builder_def: ast.FunctionDef,
    owner: ast.FunctionDef | ast.AsyncFunctionDef,
    builder: str,
    *,
    module: str,
    consts: dict[str, object],
    functions: dict[str, list[ast.FunctionDef]],
    parents: dict[int, ast.AST],
    project_root: Path,
) -> _ProofOverlay | None:
    """Main-local contract for the history UPDATE builder call site.

    Requires, all structural: exact one-statement UPDATE shape on a covered
    table with bounded non-null/non-zero AND predicates and the only dynamic
    slot inside a quoted IN list; every local call site passes an argument that
    comes solely from the strict 6-digit normalizer; the original validator
    and default registry are proven without inventing values.
    """
    # task-229: the local overlay is only a bounded shape contract; a capability
    # escape anywhere in the original full tree (gc/object enumeration, star
    # imports, globals patch, reflection on a guard/builder) disqualifies it.
    audit_problem = _sql_literal_ast._capability_audit_problem(tree, builder)
    if audit_problem is not None:
        return None
    # task-257: the raw literal API already refuses a builder/proof-function
    # prototype that is rebound by match/except/import/etc.  Re-check the exact
    # same shared canonical-rebind fact here so a raw Unsupported can never be
    # washed back to ``capability_audit=clean`` by this local contract.
    if _sql_literal_ast._critical_rebind_problem(tree, builder) is not None:
        return None
    if builder_def.decorator_list or builder_def.args.vararg or builder_def.args.kwarg:
        return None
    params = [argument.arg for argument in builder_def.args.args]
    if (
        len(params) != 1
        or builder_def.args.defaults
        or builder_def.args.posonlyargs
        or builder_def.args.kwonlyargs
    ):
        return None
    if not _builder_identity_clean(tree, builder, functions):
        return None
    codes_name = params[0]
    body = [
        statement for statement in builder_def.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    if len(body) != 2:
        return None
    assignment, returned = body
    if not (
        isinstance(assignment, ast.Assign)
        and len(assignment.targets) == 1
        and isinstance(assignment.targets[0], ast.Name)
        and isinstance(returned, ast.Return)
        and returned.value is not None
    ):
        return None
    join_var = assignment.targets[0].id
    inventory = _sql_ast_bindings.BindingInventory(tree)
    if not _verify_quoted_join(assignment.value, codes_name, join_var, inventory, builder_def):
        return None
    evaluator = _sql_literal_ast._LiteralEvaluator(tree)
    rendered = _sql_literal_ast._render_symbolic_sql(evaluator, returned.value, frozenset())
    if not isinstance(rendered, str) or rendered.count("?") != 1:
        return None
    if not re.search(r"\bIN\s*\(\s*\?\s*\)", rendered, re.IGNORECASE):
        return None
    parsed = _sql_literal_ast._parse_update_base_sql(rendered)
    if parsed is None or parsed.schema != "main" or parsed.table not in COVERED_TABLES:
        return None
    operations = _dangerous_operations(rendered)
    if len(operations) != 1:
        return None
    table_op, schema_op, has_where_op, operation = operations[0]
    if (
        operation != "update"
        or table_op != parsed.table
        or schema_op not in {"", "main"}
        or not has_where_op
    ):
        return None
    upper = rendered.upper()
    where_at = upper.find("WHERE")
    if where_at < 0:
        return None
    where = rendered[where_at:]
    set_match = re.search(r"\bSET\s+([A-Za-z_]\w*)\s*=\s*NULL\b", rendered, re.IGNORECASE | re.DOTALL)
    if set_match is None:
        return None
    column = set_match.group(1)
    if parsed.table != "balance_sheet" or column != "contract_liabilities":
        return None
    set_clause = rendered[set_match.start(1): where_at]
    if not re.fullmatch(rf"{re.escape(column)}\s*=\s*NULL\s*", set_clause, re.IGNORECASE | re.DOTALL):
        return None
    if re.search(r"\bOR\b", where, re.IGNORECASE):
        return None
    if not re.search(rf"\b{re.escape(column)}\s+IS\s+NOT\s+NULL\b", where, re.IGNORECASE):
        return None
    if not re.search(rf"\b{re.escape(column)}\s*(?:<>|!=)\s*0\b", where, re.IGNORECASE):
        return None
    bootstrap_ids = _canonical_bootstrap_ids(tree)
    call_sites = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == builder
    ]
    if arg_call not in call_sites:
        return None
    site_evidence: list[str] = []
    for call in call_sites:
        if len(call.args) != 1 or call.keywords:
            return None
        call_owner = _enclosing_function(parents, call)
        if call_owner is None:
            return None
        call_owner_parameters = {
            argument.arg
            for argument in [
                *call_owner.args.args, *call_owner.args.posonlyargs,
                *call_owner.args.kwonlyargs,
            ]
        }
        strict_local = not (
            isinstance(call.args[0], ast.Name)
            and call.args[0].id in call_owner_parameters
        )
        proof = _numeric_argument_proof(
            tree, call.args[0], call_owner,
            functions=functions, consts=consts, inventory=inventory,
            bootstrap_ids=bootstrap_ids, project_root=project_root,
            parents=parents, strict_local=strict_local,
        )
        if proof is None:
            return None
        site_evidence.append(f"line{call.lineno}:{proof}")
    evidence = (
        f"main_local_update_contract: builder={module}::{builder} "
        f"literal_shape=[{rendered.strip()}] target={parsed.schema}.{parsed.table} "
        f"set_column={column} where=IN(?) AND {column} IS NOT NULL AND {column} <> 0 "
        f"no_OR=True placeholder_count=1; runtime_validated_numeric: "
        f"all_call_sites_validated=[" + "; ".join(site_evidence) + "]; "
        "sourced_caller=local builder call only; capability_audit=clean; "
        "dominating_gate=required "
        "(guard analyzer must still prove dominance; otherwise violation)"
    )
    return _ProofOverlay(
        covered=True, table=parsed.table, op="update", has_where=True,
        sql=rendered.strip(), proof="validated_literal_update",
        evidence=evidence, proof_status="proven",
        proof_owners=f"{module}::{builder}",
        coverage_kind="local_literal_update_contract",
    )



def _literal_builder_overlays(
    tree: ast.Module, path: Path, root: Path,
) -> dict[int, list[_ProofOverlay]]:
    """Wire literal / validated-IN / main-local local-builder proof results."""
    overlays: dict[int, list[_ProofOverlay]] = {}
    functions = _top_functions(tree)
    consts = _module_constants(tree)
    parents = _parents(tree)
    project_root = _proof_project_root(path, root)
    module = _proof_module_name(path, project_root)
    capability_audits: dict[str, tuple[int, str] | None] = {}
    for call in ast.walk(tree):
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr in _SQL_SINK_METHODS
        ):
            continue
        argument = _sql_argument_of_call(call)
        if not (isinstance(argument, ast.Call) and isinstance(argument.func, ast.Name)):
            continue
        builder = argument.func.id
        definitions = functions.get(builder, [])
        if len(definitions) != 1 or not _builder_identity_clean(tree, builder, functions):
            continue
        # task-229: every literal/local-overlay acceptance shares the exact
        # capability scanner used by the public literal APIs (_task234).  Audit
        # the original full tree once per builder; a capability escape anywhere
        # in the module forbids every overlay for that builder (including
        # attacks inserted before the builder/guard/main).
        if builder not in capability_audits:
            capability_audits[builder] = _sql_literal_ast._capability_audit_problem(tree, builder)
        audit_problem = capability_audits[builder]
        if audit_problem is not None:
            audit_line, audit_detail = audit_problem
            overlays.setdefault(id(call), []).append(_ProofOverlay(
                covered=False,
                evidence=f"capability_audit@{audit_line}: {audit_detail}",
                proof_status="rejected",
                coverage_kind="capability_escape",
                rejections=f"capability_audit@{audit_line}: {audit_detail}",
            ))
            continue
        owner = _enclosing_function(parents, call)
        if owner is None:
            continue
        owner_params = {
            item.arg
            for item in [*owner.args.args, *owner.args.posonlyargs, *owner.args.kwonlyargs]
        }
        supplied = {
            name: _sql_literal_ast.UnknownArgument(f"{module}::{owner.name}.{name}")
            for name in sorted(
                {
                    node.id for node in ast.walk(argument)
                    if isinstance(node, ast.Name) and node.id in owner_params
                }
            )
        }
        literal = _sql_literal_ast.evaluate_call_site_sql(
            tree, argument, owner, supplied or None,
        )
        if isinstance(literal, _sql_literal_ast.ProvenSql):
            operations = [
                operation
                for candidate in literal.candidates
                for operation in _dangerous_operations(candidate)
            ]
            if operations:
                continue
            targets: list[str] = []
            valid = True
            parsed_inserts: list[_sql_literal_ast.InsertTarget] = []
            for candidate in literal.candidates:
                parsed_insert = _sql_literal_ast.parse_insert_target(candidate)
                if not isinstance(parsed_insert, _sql_literal_ast.InsertTarget):
                    valid = False
                    break
                if parsed_insert.table not in COVERED_TABLES or parsed_insert.schema not in {None, "main"}:
                    valid = False
                    break
                targets.append(parsed_insert.table)
                parsed_inserts.append(parsed_insert)
            if valid and targets and len(set(targets)) == 1:
                table = targets[0]
                conflicts = sorted({str(item.conflict_action) for item in parsed_inserts})
                overlay = _ProofOverlay(
                    covered=True, table=table, op="insert", has_where=False,
                    sql=f"INSERT target {table} (ON CONFLICT {','.join(conflicts)})",
                    proof="literal_sql_builder",
                    evidence=(
                        f"literal_sql: builder={module}::{builder} owner={module}::{owner.name} "
                        f"candidates={len(literal.candidates)} conditions={literal.conditions} "
                        f"insert_target={table} conflict={conflicts} "
                        "dangerous_statement_ops=0 capability_audit=clean"
                    ),
                    proof_status="proven", proof_owners=f"{module}::{builder}",
                    coverage_kind="literal_insert_sql",
                )
                overlays.setdefault(id(call), []).append(overlay)
                continue
        validated = _sql_literal_ast.prove_stock_code_in_list(tree, builder)
        bootstrap_stripped = False
        if not isinstance(validated, _sql_literal_ast.StockCodeInListProof):
            slice_tree = _literal_slice_tree(tree)
            if slice_tree is not None:
                candidate = _sql_literal_ast.prove_stock_code_in_list(slice_tree, builder)
                if isinstance(candidate, _sql_literal_ast.StockCodeInListProof):
                    inventory = _sql_ast_bindings.BindingInventory(tree)
                    validator_defs = functions.get(candidate.validator, [])
                    validator_scope = (
                        inventory.scope_id_of(validator_defs[0])
                        if len(validator_defs) == 1 else None
                    )
                    builder_scope = inventory.scope_id_of(definitions[0])
                    scopes = {"<module>"}
                    if validator_scope:
                        scopes.add(validator_scope)
                    if builder_scope:
                        scopes.add(builder_scope)
                    problem = _guard_namespace_problem(
                        inventory, scopes, _canonical_bootstrap_ids(tree),
                        {"str", "len", builder, candidate.validator},
                    )
                    # The slice may only remove the exact bootstrap If; capability
                    # escapes are always audited on the original full tree.
                    full_audit = _sql_literal_ast._capability_audit_problem(tree, builder)
                    if problem is None and full_audit is None:
                        validated = candidate
                        bootstrap_stripped = True
        if isinstance(validated, _sql_literal_ast.StockCodeInListProof):
            if (
                validated.target_table not in COVERED_TABLES
                or validated.target_schema not in {"main", None}
            ):
                continue
            base_sql = consts.get(validated.base_constant) if validated.base_constant else None
            base_ops = _dangerous_operations(base_sql) if isinstance(base_sql, str) else []
            if isinstance(base_sql, str) and (not base_ops or any(
                op[0] != validated.target_table or op[3] != "update" or not op[2]
                for op in base_ops
            )):
                continue
            overlay = _ProofOverlay(
                covered=True, table=validated.target_table, op="update", has_where=True,
                sql=(
                    f"UPDATE {validated.target_schema + '.' if validated.target_schema else ''}"
                    f"{validated.target_table} base={validated.base_constant} "
                    f"narrowing=AND {validated.column} IN (validated 6-digit codes)"
                ),
                proof="validated_in_list_update",
                evidence=(
                    f"validated_literal_update: prove_stock_code_in_list({builder}) "
                    f"validator={validated.validator} parameter={validated.parameter} "
                    f"column={validated.column} separator={validated.separator!r} "
                    f"element={validated.element_template} narrowing={validated.narrowing} "
                    f"base_constant={validated.base_constant} "
                    f"target={validated.target_schema}.{validated.target_table}; "
                    f"canonical_bootstrap_stripped={bootstrap_stripped} "
                    "capability_audit=clean "
                    "(original module namespace guard clean, only exact PROJECT_ROOT "
                    "sys.path bootstrap classified); "
                    f"proof=['" + " | ".join(validated.evidence) + "']"
                ),
                proof_status="proven", proof_owners=f"{module}::{builder}",
                coverage_kind="validated_literal_update",
            )
            overlays.setdefault(id(call), []).append(overlay)
            continue
        contract = _local_update_contract_overlay(
            tree, argument, definitions[0], owner, builder,
            module=module, consts=consts, functions=functions, parents=parents,
            project_root=project_root,
        )
        if contract is not None:
            overlays.setdefault(id(call), []).append(contract)
    return overlays



def _fresh_external_fixture_target_overlays(
    tree: ast.Module, path: Path, root: Path,
) -> dict[int, list[_ProofOverlay]]:
    """Prove writes go only to fresh non-formal fixture target copies."""
    overlays: dict[int, list[_ProofOverlay]] = {}
    inventory = _sql_ast_bindings.BindingInventory(tree)
    parents = _parents(tree)
    project_root = _proof_project_root(path, root)
    module = _proof_module_name(path, project_root)
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
        scope = inventory.scope_id_of(function)
        if scope is None:
            continue
        parameters = [argument.arg for argument in function.args.args]
        if (
            len(parameters) != 2 or function.args.vararg or function.args.kwarg
            or function.args.kwonlyargs or function.decorator_list
        ):
            continue
        resolved: dict[str, ast.Assign] = {}
        for statement in function.body:
            if (
                isinstance(statement, ast.Assign)
                and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name)
                and isinstance(statement.value, ast.Call)
                and isinstance(statement.value.func, ast.Attribute)
                and statement.value.func.attr == "resolve"
                and isinstance(statement.value.func.value, ast.Name)
                and statement.value.func.value.id == statement.targets[0].id
                and statement.targets[0].id in parameters
                and not statement.value.args and not statement.value.keywords
            ):
                resolved[statement.targets[0].id] = statement
        if len(resolved) != 2:
            continue
        param_ok = True
        for name in resolved:
            events = inventory.bindings(name, owner=scope)
            if (
                len(events) != 2
                or sum(1 for event in events if event.kind == "assign") != 1
                or any(event.conditional or event.unproven or event.escape for event in events)
                or _named_mutations(inventory, name)
            ):
                param_ok = False
                break
            if any(
                isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
                and node is not resolved[name]
                and any(
                    isinstance(part, ast.Name) and part.id == name
                    and isinstance(part.ctx, ast.Store)
                    for target in (
                        node.targets if isinstance(node, ast.Assign) else [node.target]
                    )
                    for part in ast.walk(target)
                )
                for node in ast.walk(function)
            ):
                param_ok = False
                break
        if not param_ok:
            continue
        target_name = None
        exists_guard = None
        separate_guard = None
        for name in resolved:
            for statement in function.body:
                if not isinstance(statement, ast.If) or statement.orelse:
                    continue
                test = statement.test
                if (
                    isinstance(test, ast.Call)
                    and isinstance(test.func, ast.Attribute)
                    and test.func.attr == "exists"
                    and isinstance(test.func.value, ast.Name)
                    and test.func.value.id == name
                    and not test.args and not test.keywords
                    and any(isinstance(item, ast.Raise) for item in statement.body)
                ):
                    target_name = name
                    exists_guard = statement
                if (
                    isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or)
                    and len(test.values) == 2
                    and any(isinstance(item, ast.Raise) for item in statement.body)
                ):
                    separate_guard = statement
        if target_name is None or exists_guard is None or separate_guard is None:
            continue
        others = [name for name in resolved if name != target_name]
        if len(others) != 1:
            continue
        source_name = others[0]
        eq_ok = False
        parents_ok = False
        for value in separate_guard.test.values:
            if not (isinstance(value, ast.Compare) and len(value.ops) == 1):
                continue
            left = value.left
            right = value.comparators[0]
            if (
                isinstance(value.ops[0], ast.Eq)
                and isinstance(left, ast.Name) and isinstance(right, ast.Name)
                and {left.id, right.id} == {target_name, source_name}
            ):
                eq_ok = True
            if (
                isinstance(value.ops[0], ast.In)
                and isinstance(left, ast.Name) and left.id == source_name
                and isinstance(right, ast.Attribute) and right.attr == "parents"
                and isinstance(right.value, ast.Name) and right.value.id == target_name
            ):
                parents_ok = True
        if not (eq_ok and parents_ok):
            continue
        guard_lines = [exists_guard.lineno, separate_guard.lineno]
        resolve_lines = [resolved[target_name].lineno, resolved[source_name].lineno]
        if min(guard_lines) <= max(resolve_lines):
            continue
        target_files: set[str] = set()
        for statement in function.body:
            if (
                isinstance(statement, ast.Assign)
                and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name)
                and isinstance(statement.value, ast.BinOp)
                and isinstance(statement.value.op, ast.Div)
                and isinstance(statement.value.left, ast.Name)
                and statement.value.left.id == target_name
                and isinstance(statement.value.right, ast.Constant)
                and isinstance(statement.value.right.value, str)
                and statement.lineno > max(guard_lines)
            ):
                target_files.add(statement.targets[0].id)
        if not target_files:
            continue
        sink_calls: list[tuple[ast.Call, ast.With | None]] = []
        for node in ast.walk(function):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _SQL_SINK_METHODS
            ):
                continue
            current: ast.AST | None = node
            enclosing: ast.With | None = None
            while current is not None:
                current = parents.get(id(current))
                if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)) and current is not function:
                    break
                if isinstance(current, ast.With) and any(
                        isinstance(item.context_expr, ast.Call)
                        and isinstance(item.context_expr.func, ast.Attribute)
                        and item.context_expr.func.attr == "connect"
                        and isinstance(item.context_expr.func.value, ast.Name)
                        and item.context_expr.func.value.id in {"duckdb", "sqlite3"}
                        for item in current.items
                ):
                    enclosing = current
                    break
            sink_calls.append((node, enclosing))
        if not sink_calls:
            continue
        valid = True
        for sink_call, enclosing in sink_calls:
            if enclosing is None:
                valid = False
                break
            connect_call = next(
                (
                    item.context_expr for item in enclosing.items
                    if isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr == "connect"
                ),
                None,
            )
            if connect_call is None:
                valid = False
                break
            path_expression = connect_call.args[0] if len(connect_call.args) == 1 else None
            if path_expression is None or _path_key(path_expression, {}) not in target_files:
                valid = False
                break
            receiver = sink_call.func.value
            if not (
                isinstance(receiver, ast.Name)
                and any(
                    isinstance(item.optional_vars, ast.Name)
                    and item.optional_vars.id == receiver.id
                    for item in enclosing.items
                )
            ):
                valid = False
                break
        if not valid:
            continue
        evidence = (
            f"fresh_external_fixture_target: {module}::{function.name} "
            f"target={target_name} refused when equal to/in source root={source_name} "
            "and target.exists() refusal raises before writes; "
            f"fresh target files={sorted(target_files)} under target root; "
            "every SQL sink in the function uses only connections opened from those "
            "target files; source is attached READ_ONLY"
        )
        for sink_call, _enclosing in sink_calls:
            argument = _sql_argument_of_call(sink_call)
            if not (isinstance(argument, ast.Constant) and isinstance(argument.value, str)):
                continue
            for table, _schema, has_where, operation in _dangerous_operations(argument.value):
                if table not in COVERED_TABLES:
                    continue
                overlays.setdefault(id(sink_call), []).append(
                    _ProofOverlay(
                        covered=True, table=table, op=operation, has_where=has_where,
                        sql=argument.value, proof="fresh_external_fixture_target",
                        evidence=evidence, proof_status="proven",
                        proof_owners=f"{module}::{function.name}",
                        coverage_kind="fresh_external_fixture_target",
                    )
                )
    return overlays


def _collect_proof_overlays(
    tree: ast.Module, path: Path, root: Path,
) -> dict[int, list[_ProofOverlay]]:
    overlays: dict[int, list[_ProofOverlay]] = {}
    for mapping in (
        _receiver_proof_overlays(tree, path, root),
        _fresh_schema_overlays(tree, path, root),
        _cold_ddl_overlays(tree, path),
        _fresh_external_fixture_target_overlays(tree, path, root),
        _literal_builder_overlays(tree, path, root),
    ):
        for key, items in mapping.items():
            overlays.setdefault(key, []).extend(items)
    return overlays


#: Proofs that already establish a single bounded, primary-key/preserving SQL
#: statement (validated IN-list UPDATE, literal ON CONFLICT upsert, or the
#: bounded main-local update contract).  Those may be proven as single SQL
#: atomic statements under the exclusive path lock instead of demanding a
#: multi-statement transaction.
_SINGLE_STATEMENT_PROOFS = frozenset({
    "literal_sql_builder",
})


def _parameter_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    return {
        argument.arg
        for argument in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    }


class _WritePathProofs:
    """task-203: per-sink writer contract bound to real store/tx/backup paths.

    A covered write is bound to the store that opens its transaction, not to a
    file-wide name: the store must be constructed from a validated path set (or
    be a bounded caller-proven/parameter store), and the SQL receiver must be
    the connection yielded by a real canonical transaction() context in the
    sink's function or in a proven callee parameter.  Scripts that import the
    canonical _maintenance_safety.backup_tables helper (or an allowlisted full
    reload) must also prove a real backup call covering the written table before
    the write under the writer lock.  Dead helpers, harmless/empty transactions
    and empty/wrong-table backups never satisfy the contract.
    """

    def __init__(
        self, tree: ast.Module, consts: dict[str, object], aliases: dict[str, str],
        lock_analysis: _WriterLockAnalysis, dominated,
    ) -> None:
        self.tree = tree
        self.consts = consts
        self.aliases = aliases
        self.lock = lock_analysis
        self.dominated = dominated
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
            node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.parents = _parents(tree)
        self.context_bindings = lock_analysis.context_bindings
        self.cond_owners = set(lock_analysis.cond_locks)
        self.local_classes = {
            node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
        }
        self.backup_imported = self._imports_canonical_backup()
        self.local_assigns: dict[str, dict[str, list[ast.expr]]] = {}
        self.container_targets: dict[str, dict[str, list[str]]] = {}
        self.bad_stores: dict[str, set[str]] = {}
        self.bad_conns: dict[str, set[str]] = {}
        self.valid_stores: dict[str, set[str]] = {}
        self._scan_scopes()
        self.call_sites = self._call_sites()
        self.backups = self._canonical_backups()
        self.planning_literal = any(
            isinstance(node, ast.Constant) and isinstance(node.value, str) and ".planning" in node.value
            for node in ast.walk(tree)
        )
        self.backup_literal = any(
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and ("maintenance-backup" in node.value or "maintenance_backups" in node.value)
            for node in ast.walk(tree)
        )
        self.artifacts = self._copy_artifacts()
        self.guards = self._pk_guard_calls()

    # -- scope inventory --------------------------------------------------- #
    def _scope_statements(self, scope: str):
        body = self.tree.body if scope == "<module>" else self.functions[scope].body
        stack = list(body)
        while stack:
            statement = stack.pop(0)
            yield statement
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for child in ast.iter_child_nodes(statement):
                if isinstance(child, ast.stmt):
                    stack.append(child)

    def _imports_canonical_backup(self) -> bool:
        for node in ast.walk(self.tree):
            if (
                isinstance(node, ast.ImportFrom)
                and (node.module or "") in {"scripts._maintenance_safety", "_maintenance_safety"}
                and any(alias.name == "backup_tables" for alias in node.names)
            ):
                return True
        return False

    def _raw_connect(self, call: ast.Call) -> bool:
        name = _call_name(call.func, self.aliases)
        if name in {"duckdb.connect", "sqlite3.connect"}:
            read_only = any(
                keyword.arg == "read_only" and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for keyword in call.keywords
            )
            return not read_only
        return False

    def _store_constructor_paths(self, call: ast.Call) -> tuple[bool, ast.expr | None]:
        target = self.context_bindings.call_target(call.func)
        if target and target[1] == "" and target[0] in {"DuckDBStore", "SQLiteStore"}:
            paths_expr = next(
                (keyword.value for keyword in call.keywords if keyword.arg == "paths"), None,
            )
            if paths_expr is None and call.args:
                paths_expr = call.args[0]
            return True, paths_expr
        return False, None

    def _scan_scopes(self) -> None:
        scopes = ["<module>", *self.functions]
        paths: dict[str, set[str]] = {scope: set() for scope in scopes}
        for _ in range(4):
            changed = False
            for scope in scopes:
                base = set(paths.get("<module>", set())) if scope != "<module>" else set()
                if scope != "<module>":
                    base |= set(self.lock.pathset_params.get(scope, set()))
                    base |= set(self.lock.contexts.get(scope, (set(), set(), set()))[0])
                for statement in self._scope_statements(scope):
                    if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                        continue
                    if statement.value is None:
                        continue
                    targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                    valid = (
                        isinstance(statement.value, ast.Call)
                        and self.lock._is_path_source_call(statement.value)
                    ) or (
                        isinstance(statement.value, ast.Name) and statement.value.id in base
                    )
                    if valid:
                        for target in targets:
                            if isinstance(target, ast.Name) and target.id not in paths[scope]:
                                paths[scope].add(target.id)
                                changed = True
            if not changed:
                break
        self.valid_paths = paths
        for scope in scopes:
            stores = set(self.lock.contexts.get(scope, (set(), set(), set()))[2]) if scope != "<module>" else set()
            bad_stores: set[str] = set()
            bad_conns: set[str] = set()
            local_assigns: dict[str, list[ast.expr]] = {}
            containers: dict[str, list[str]] = {}
            for statement in self._scope_statements(scope):
                pairs: list[tuple[list[ast.expr], ast.expr]] = []
                if isinstance(statement, ast.Assign):
                    pairs.append((list(statement.targets), statement.value))
                elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                    pairs.append(([statement.target], statement.value))
                if isinstance(statement, (ast.With, ast.AsyncWith)):
                    for item in statement.items:
                        if (
                            isinstance(item.optional_vars, ast.Name)
                            and isinstance(item.context_expr, ast.Call)
                            and self._raw_connect(item.context_expr)
                        ):
                            bad_conns.add(item.optional_vars.id)
                for targets, value in pairs:
                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue
                        local_assigns.setdefault(target.id, []).append(value)
                        if isinstance(value, ast.Call):
                            is_store, paths_expr = self._store_constructor_paths(value)
                            if is_store:
                                if paths_expr is not None and (
                                    (isinstance(paths_expr, ast.Call) and self.lock._is_path_source_call(paths_expr))
                                    or (isinstance(paths_expr, ast.Name) and paths_expr.id in paths[scope])
                                ):
                                    stores.add(target.id)
                                else:
                                    bad_stores.add(target.id)
                            elif self._raw_connect(value):
                                bad_conns.add(target.id)
                        if isinstance(value, ast.Dict):
                            names = [
                                item.id for item in value.values
                                if isinstance(item, ast.Name) and item.id in self.functions
                            ]
                            if names:
                                containers[target.id] = names
                        elif isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                            names = [
                                item.id for item in value.elts
                                if isinstance(item, ast.Name) and item.id in self.functions
                            ]
                            if names:
                                containers[target.id] = names
            self.local_assigns[scope] = local_assigns
            self.container_targets[scope] = containers
            self.bad_stores[scope] = bad_stores
            self.bad_conns[scope] = bad_conns
            self.valid_stores[scope] = stores

    # -- call graph -------------------------------------------------------- #
    def _enclosing_scope(self, node: ast.AST) -> str:
        current = self.parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return current.name
            current = self.parents.get(id(current))
        return "<module>"

    def _container_callees(self, caller: str, name: str) -> list[str]:
        for scope in (caller, "<module>"):
            mapping = self.container_targets.get(scope, {}).get(name)
            if mapping:
                return list(dict.fromkeys(mapping))
        return []

    def _call_sites(self) -> dict[str, list[tuple[str, ast.Call, dict[str, tuple[bool, ast.expr | None]]]]]:
        sites: dict[str, list[tuple[str, ast.Call, dict[str, tuple[bool, ast.expr | None]]]]] = {
            name: [] for name in self.functions
        }
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            caller = self._enclosing_scope(node)
            callees: list[str] = []
            if isinstance(node.func, ast.Name) and node.func.id in self.functions:
                callees = [node.func.id]
            elif isinstance(node.func, ast.Subscript) and isinstance(node.func.value, ast.Name):
                callees = self._container_callees(caller, node.func.value.id)
            for callee in callees:
                names, defaults = _signature(self.functions[callee])
                sites[callee].append((caller, node, _bind_call_args(node, names, defaults)))
        return sites

    # -- receiver / transaction proof -------------------------------------- #
    def _is_local_class_instance(self, name: str, scope: str) -> bool:
        for candidate_scope in (scope, "<module>"):
            assignments = self.local_assigns.get(candidate_scope, {}).get(name, [])
            if len(assignments) == 1 and isinstance(assignments[0], ast.Call):
                constructor = assignments[0].func
                if isinstance(constructor, ast.Name) and constructor.id in self.local_classes:
                    return True
        return False

    def _is_parameter(self, name: str, function_name: str) -> bool:
        function = self.functions.get(function_name)
        return bool(function is not None and name in _parameter_names(function))

    def _store_status(self, expr: ast.expr, function_name: str) -> tuple[bool, str]:
        bad = self.bad_stores.get(function_name, set()) | self.bad_conns.get(function_name, set())
        if isinstance(expr, ast.Name):
            name = expr.id
            if name in bad:
                return False, f"{name} is not a validated store/transaction connection"
            if name in self.valid_stores.get(function_name, set()):
                return True, f"validated store {name}"
            if self._is_parameter(name, function_name):
                return True, f"parameter {name} (bounded store)"
            if name in self.local_assigns.get(function_name, {}):
                return False, f"local {name} is not constructed from validated paths"
            return False, f"{name} is not a proven validated store"
        if isinstance(expr, ast.Attribute):
            if isinstance(expr.value, ast.Name) and expr.value.id == "self":
                return True, f"bounded field store self.{expr.attr}"
            return False, f"attribute store {ast.unparse(expr)} is not proven validated"
        return False, f"store expression {ast.unparse(expr)} is not proven validated"

    def _rebound_in_with(self, with_node: ast.With | ast.AsyncWith, receiver: str, call_line: int) -> bool:
        for statement in with_node.body:
            for node in ast.walk(statement):
                if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor, ast.NamedExpr)):
                    continue
                if getattr(node, "lineno", 0) <= with_node.lineno or getattr(node, "lineno", 0) >= call_line:
                    continue
                targets: list[ast.expr] = []
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor)):
                    targets = [node.target]
                if any(
                    isinstance(target, ast.Name) and target.id == receiver
                    for target in targets
                ):
                    return True
        return False

    def _tx_binding_at(
        self, call: ast.Call, receiver: str, function_name: str,
    ) -> tuple[bool, str]:
        current: ast.AST = call
        candidates: list[tuple[ast.With | ast.AsyncWith, ast.withitem]] = []
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                break
            if isinstance(parent, (ast.With, ast.AsyncWith)):
                in_body = any(
                    call is node
                    for statement in parent.body
                    for node in ast.walk(statement)
                )
                if in_body:
                    for item in parent.items:
                        optional = item.optional_vars
                        if isinstance(optional, ast.Name) and optional.id == receiver:
                            candidates.append((parent, item))
            current = parent
        for with_node, item in candidates:
            if self._rebound_in_with(with_node, receiver, call.lineno):
                continue
            context = item.context_expr
            if (
                isinstance(context, ast.Call)
                and isinstance(context.func, ast.Attribute)
                and context.func.attr == "transaction"
            ):
                ok, detail = self._store_status(context.func.value, function_name)
                if ok:
                    return True, f"transaction()@{context.lineno}:{detail}"
                return False, f"transaction()@{context.lineno} receiver is not a validated store: {detail}"
            return False, (
                f"receiver {receiver} at line {call.lineno} is bound by non-transaction "
                f"context {ast.unparse(context)}@{getattr(context, 'lineno', 0)}"
            )
        return False, ""

    def _parameter_transaction_problems(
        self, parameter: str, function_name: str, call: ast.Call,
    ) -> list[str]:
        sites = self.call_sites.get(function_name, [])
        if not sites:
            return [
                f"missing real transaction() write scope: no in-file caller proves the "
                f"connection for {function_name}.{parameter} at line {call.lineno}"
            ]
        for caller, site_call, bound in sites:
            present, expression = bound.get(parameter, (False, None))
            if not present or expression is None:
                return [
                    f"missing real transaction() write scope: caller line {site_call.lineno} "
                    f"omits {function_name}.{parameter}"
                ]
            if not isinstance(expression, ast.Name):
                return [
                    f"missing real transaction() write scope: caller line {site_call.lineno} "
                    f"passes a non-transaction expression to {function_name}.{parameter}"
                ]
            ok, detail = self._tx_binding_at(site_call, expression.id, caller)
            if not ok:
                return [
                    f"missing real transaction() write scope: caller line {site_call.lineno} "
                    f"passes {expression.id} to {function_name}.{parameter} but it is not "
                    f"yielded by a real transaction(): {detail or 'no enclosing transaction()'}"
                ]
        return []

    def _transaction_problems(self, call: ast.Call, function_name: str) -> list[str]:
        if not isinstance(call.func, ast.Attribute):
            return []
        receiver = call.func.value
        if isinstance(receiver, ast.Name):
            bad = self.bad_stores.get(function_name, set()) | self.bad_conns.get(function_name, set())
            if receiver.id in bad:
                return [
                    f"write executor {receiver.id}.{call.func.attr} at line {call.lineno} is not "
                    "bound to a validated store/transaction connection"
                ]
            if self._is_parameter(receiver.id, function_name):
                return self._parameter_transaction_problems(receiver.id, function_name, call)
            ok, detail = self._tx_binding_at(call, receiver.id, function_name)
            if ok:
                return []
            return [
                f"missing real transaction() write scope for {receiver.id}.{call.func.attr} at "
                f"line {call.lineno} ({detail or 'receiver is not yielded by transaction()'})"
            ]
        return [
            f"missing real transaction() write scope for {ast.unparse(call.func)} at line "
            f"{call.lineno}: receiver is not a proven transaction() connection"
        ]

    # -- backup proof ------------------------------------------------------ #
    def _canonical_backups(self):
        backups = []
        for function_name, function in self.functions.items():
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                if self._enclosing_scope(node) != function_name:
                    continue
                target = self.context_bindings.call_target(node.func)
                if not target or target[0] != "backup_tables" or target[1]:
                    continue
                store_expr = node.args[0] if node.args else next(
                    (keyword.value for keyword in node.keywords if keyword.arg == "duck"), None,
                )
                tables_expr = node.args[1] if len(node.args) > 1 else next(
                    (keyword.value for keyword in node.keywords if keyword.arg == "tables"), None,
                )
                backups.append((node, function_name, store_expr, tables_expr))
        return backups

    def _eval_str_set(self, expr: ast.expr | None, scope: str, depth: int = 0) -> set[str] | None:
        if expr is None or depth > 6:
            return None
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value}
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            result: set[str] = set()
            for item in expr.elts:
                values = self._eval_str_set(item, scope, depth + 1)
                if values is None:
                    return None
                result |= values
            return result
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = self._eval_str_set(expr.left, scope, depth + 1)
            right = self._eval_str_set(expr.right, scope, depth + 1)
            if left is None or right is None:
                return None
            return left | right
        if (
            isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
            and expr.func.id in {"list", "tuple", "set", "sorted"} and expr.args
        ):
            return self._eval_str_set(expr.args[0], scope, depth + 1)
        if isinstance(expr, ast.Name):
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if assignments:
                sets = [self._eval_str_set(value, scope, depth + 1) for value in assignments]
                if all(item is not None for item in sets):
                    merged: set[str] = set()
                    for item in sets:
                        merged |= item or set()
                    return merged
            constant = self.consts.get(expr.id)
            if isinstance(constant, (list, tuple, set, frozenset)):
                return {item for item in constant if isinstance(item, str)}
            if isinstance(constant, str):
                return {constant}
        return None

    def _loop_names(self, tables_expr: ast.expr | None) -> set[str]:
        if isinstance(tables_expr, ast.Name):
            return {tables_expr.id}
        if (
            isinstance(tables_expr, ast.Call) and isinstance(tables_expr.func, ast.Name)
            and tables_expr.func.id in {"list", "tuple", "set", "sorted"}
            and tables_expr.args and isinstance(tables_expr.args[0], ast.Name)
        ):
            return {tables_expr.args[0].id}
        return set()

    def _inside_for_over(self, node: ast.AST, names: set[str]) -> bool:
        current: ast.AST = node
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return False
            if (
                isinstance(parent, ast.For)
                and isinstance(parent.iter, ast.Name)
                and parent.iter.id in names
            ):
                return True
            current = parent

    def _backup_covers(
        self, backup, table: str, anchor: ast.AST,
    ) -> tuple[bool, str]:
        call_node, backup_function, _store_expr, tables_expr = backup
        loop_names = self._loop_names(tables_expr)
        if loop_names and self._inside_for_over(anchor, loop_names):
            return True, f"backup iterates the same collection as the write ({sorted(loop_names)})"
        values = self._eval_str_set(tables_expr, backup_function)
        if values is None:
            expression = ast.unparse(tables_expr) if tables_expr is not None else "<missing>"
            return False, f"backup tables expression is not a bounded literal: {expression}"
        if table not in values:
            return False, f"backup tables {sorted(values)} do not include {table}"
        return True, f"backup tables {sorted(values)} include {table}"

    def _backup_candidates(self, call: ast.Call, function_name: str, table: str):
        covering = []
        rejected: list[str] = []
        for backup in self.backups:
            call_node, backup_function, _store_expr, _tables_expr = backup
            if backup_function == function_name:
                if call_node.lineno >= call.lineno:
                    continue
                if self._pk_node_dead(call_node):
                    rejected.append(
                        f"backup_tables@{call_node.lineno}: backup call is in a statically dead branch"
                    )
                    continue
                ok, detail = self._backup_covers(backup, table, call)
                if ok:
                    covering.append((backup, "same-function"))
                else:
                    rejected.append(f"backup_tables@{call_node.lineno}: {detail}")
        seen = {function_name}
        frontier: list[tuple[str, ast.Call]] = [(function_name, call)]
        for _hop in range(2):
            next_frontier: list[tuple[str, ast.Call]] = []
            for target_function, _target_call in frontier:
                for caller, site_call, _bound in self.call_sites.get(target_function, []):
                    if caller == "<module>" or caller not in self.functions:
                        continue
                    for backup in self.backups:
                        call_node, backup_function, _store_expr, _tables_expr = backup
                        if backup_function != caller or call_node.lineno >= site_call.lineno:
                            continue
                        if self._pk_node_dead(call_node):
                            rejected.append(
                                f"backup_tables@{call_node.lineno} in {caller}: backup call is in a statically dead branch"
                            )
                            continue
                        ok, detail = self._backup_covers(backup, table, site_call)
                        if ok:
                            covering.append((backup, f"caller {caller}@{site_call.lineno}"))
                        else:
                            rejected.append(
                                f"backup_tables@{call_node.lineno} in {caller}: {detail}"
                            )
                    if caller not in seen:
                        seen.add(caller)
                        next_frontier.append((caller, site_call))
            frontier = next_frontier
        return covering, list(dict.fromkeys(rejected))

    def _backup_problems(
        self, call: ast.Call, function_name: str, table: str, *, require_lock: bool = True,
    ) -> list[str]:
        covering, rejected = self._backup_candidates(call, function_name, table)
        if not covering:
            detail = f" ({'; '.join(rejected)})" if rejected else ""
            return [
                f"missing canonical backup_tables covering {table} before write at line "
                f"{call.lineno}{detail}"
            ]
        problems: list[str] = []
        for backup, _path in covering:
            backup_call, backup_function, store_expr, _tables_expr = backup
            store_ok, store_detail = self._store_status(store_expr, backup_function)
            if not store_ok:
                problems.append(
                    f"backup_tables@{backup_call.lineno} in {backup_function} is not bound to "
                    f"the validated store: {store_detail}"
                )
                continue
            if require_lock and not self.dominated(backup_call, backup_function) and backup_function not in self.cond_owners:
                problems.append(
                    f"backup@line {backup_call.lineno} in {backup_function} is not dominated by "
                    "the writer lock"
                )
                continue
            return []
        return problems or [
            f"missing canonical backup_tables covering {table} before write at line {call.lineno}"
        ]

    # -- public entry ------------------------------------------------------ #
    # -- custom backup artifacts (COPY parquet snapshots) ------------------ #
    def _sql_text_and_formats(
        self, expr: ast.expr | None, scope: str, depth: int = 0, *,
        strict_formats: bool = True,
    ) -> tuple[str, list[ast.expr]] | None:
        """Resolve an SQL provider expression to literal text + verified format slots.

        strict_formats=True (write cohorts / readonly payload proof): every
        FormattedValue must be a fully resolved literal/constant, a known
        placeholder-list factory (comma-join of '?'), a proven table identifier,
        or a shared-resolver-proven destination. Unknown Python names/attributes/
        f-strings return None (Unknown is never a SQL fact).
        strict_formats=False keeps the bounded COPY-artifact table/destination
        scan for legacy f-strings whose values are proved later by the artifact
        table/destination proof itself.
        """
        if expr is None or depth > 6:
            return None
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value, []
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            formats: list[ast.expr] = []
            for value in expr.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                elif isinstance(value, ast.FormattedValue):
                    resolved = self._sql_text_and_formats(
                        value.value, scope, depth + 1, strict_formats=strict_formats,
                    )
                    if resolved is not None and not resolved[1]:
                        # 完全已解析的常量 SQL 片段（如 guard/column 常量）直接内联。
                        parts.append(resolved[0])
                        continue
                    verified = self._known_placeholder_expr(value.value, scope)
                    if not verified and strict_formats:
                        verified = bool(
                            self._resolve_table_expr(value.value, scope, scope)
                        ) or bool(
                            self._destination_facts(
                                value.value, scope, self._shared_resolver_names(),
                            )[0]
                        )
                    if strict_formats and not verified:
                        return None
                    parts.append("{" + str(len(formats)) + "}")
                    formats.append(value.value)
                else:
                    return None
            return "".join(parts), formats
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = self._sql_text_and_formats(
                expr.left, scope, depth + 1, strict_formats=strict_formats,
            )
            right = self._sql_text_and_formats(
                expr.right, scope, depth + 1, strict_formats=strict_formats,
            )
            if left is not None and right is not None:
                return left[0] + right[0], [*left[1], *right[1]]
            return None
        if isinstance(expr, ast.Name):
            for candidate_scope in (scope, "<module>"):
                assignments = self.local_assigns.get(candidate_scope, {}).get(expr.id)
                if assignments:
                    if len(assignments) == 1:
                        return self._sql_text_and_formats(
                            assignments[0], candidate_scope, depth + 1,
                            strict_formats=strict_formats,
                        )
                    return None
            constant = self.consts.get(expr.id)
            if isinstance(constant, str):
                return constant, []
        return None

    def _known_placeholder_expr(self, expr: ast.expr, scope: str, depth: int = 0) -> bool:
        """Known runtime '?' placeholder-list factory (comma-join of '?' per code)."""
        if depth > 3 or not isinstance(expr, ast.Name):
            return False
        for candidate_scope in (scope, "<module>"):
            assignments = self.local_assigns.get(candidate_scope, {}).get(expr.id)
            if not assignments:
                continue
            # 同一名字可被多个分支分别赋成同形 placeholder-list（rows 的 raw/qfq
            # 循环与 indicator 备份各自生成 slots）；要求每个赋值都是已证工厂。
            return all(
                self._is_placeholder_join(value, candidate_scope, depth + 1)
                for value in assignments
            )
        return False

    def _is_placeholder_join(self, expr: ast.expr, scope: str, depth: int = 0) -> bool:
        if depth > 3:
            return False
        if isinstance(expr, ast.Name):
            return self._known_placeholder_expr(expr, scope, depth + 1)
        if not isinstance(expr, ast.Call):
            return False
        func = expr.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "join"
            and isinstance(func.value, ast.Constant)
            and isinstance(func.value.value, str)
            and "," in func.value.value
        ):
            return False
        if len(expr.args) != 1 or expr.keywords:
            return False
        argument = expr.args[0]
        if isinstance(argument, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
            return (
                isinstance(argument.elt, ast.Constant)
                and argument.elt.value == "?"
            )
        if isinstance(argument, (ast.List, ast.Tuple)):
            return bool(argument.elts) and all(
                isinstance(item, ast.Constant) and item.value == "?" for item in argument.elts
            )
        if isinstance(argument, ast.BinOp) and isinstance(argument.op, ast.Mult):
            return (
                isinstance(argument.left, ast.List)
                and len(argument.left.elts) == 1
                and isinstance(argument.left.elts[0], ast.Constant)
                and argument.left.elts[0].value == "?"
            )
        return False

    def _path_strings(self, expr: ast.expr | None, scope: str, depth: int = 0) -> list[str]:
        if expr is None or depth > 16:
            return []
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return [expr.value]
        if isinstance(expr, ast.JoinedStr):
            result: list[str] = []
            for value in expr.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    result.append(value.value)
                elif isinstance(value, ast.FormattedValue):
                    result.extend(self._path_strings(value.value, scope, depth + 1))
            return result
        if isinstance(expr, ast.BinOp):
            return [
                *self._path_strings(expr.left, scope, depth + 1),
                *self._path_strings(expr.right, scope, depth + 1),
            ]
        if isinstance(expr, ast.IfExp):
            return [
                *self._path_strings(expr.body, scope, depth + 1),
                *self._path_strings(expr.orelse, scope, depth + 1),
            ]
        if isinstance(expr, ast.Name):
            for candidate_scope in (scope, "<module>"):
                assignments = self.local_assigns.get(candidate_scope, {}).get(expr.id)
                if assignments:
                    result = []
                    for value in assignments:
                        result.extend(self._path_strings(value, candidate_scope, depth + 1))
                    return result
            constant = self.consts.get(expr.id)
            if isinstance(constant, str):
                return [constant]
            parent = self.parents.get(id(expr))
            function = None
            while parent is not None:
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    function = parent
                    break
                parent = self.parents.get(id(parent))
            if function is not None and expr.id in _parameter_names(function):
                result = []
                for caller, _site, bound in self.call_sites.get(function.name, []):
                    present, argument = bound.get(expr.id, (False, None))
                    if present and argument is not None:
                        result.extend(self._path_strings(argument, caller, depth + 1))
                if result:
                    return result
            return []
        if isinstance(expr, ast.Call):
            result = []
            result.extend(self._path_strings(expr.func, scope, depth + 1))
            for argument in expr.args:
                result.extend(self._path_strings(argument, scope, depth + 1))
            for keyword in expr.keywords:
                result.extend(self._path_strings(keyword.value, scope, depth + 1))
            return result
        if isinstance(expr, ast.Attribute):
            if expr.attr in {"as_posix", "resolve", "absolute"}:
                return self._path_strings(expr.value, scope, depth + 1)
            return [*self._path_strings(expr.value, scope, depth + 1), expr.attr]
        return []

    def _eval_str_set_value(self, expr: ast.expr, scope: str) -> set[str]:
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            result: set[str] = set()
            for element in expr.elts:
                if isinstance(element, ast.Constant) and isinstance(element.value, str):
                    result.add(element.value)
                else:
                    return set()
            return result
        if isinstance(expr, ast.Name):
            for candidate_scope in (scope, "<module>"):
                assignments = self.local_assigns.get(candidate_scope, {}).get(expr.id)
                if assignments and len(assignments) == 1:
                    return self._eval_str_set_value(assignments[0], candidate_scope)
            constant = self.consts.get(expr.id)
            if isinstance(constant, (list, tuple, set, frozenset)):
                return {item for item in constant if isinstance(item, str)}
        return set()

    def _resolve_table_expr(
        self, expr: ast.expr, scope: str, function_name: str, depth: int = 0,
    ) -> set[str]:
        if depth > 6:
            return set()
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value}
        if isinstance(expr, ast.Name):
            constant = self.consts.get(expr.id)
            if isinstance(constant, str):
                return {constant}
            assignments = self.local_assigns.get(scope, {}).get(expr.id)
            if (
                assignments and len(assignments) == 1
                and isinstance(assignments[0], ast.Constant)
                and isinstance(assignments[0].value, str)
            ):
                return {assignments[0].value}
            if assignments and len(assignments) == 1 and isinstance(assignments[0], ast.Call):
                function = self.functions.get(function_name)
                for argument in assignments[0].args:
                    if (
                        isinstance(argument, ast.Name)
                        and function is not None
                        and argument.id in _parameter_names(function)
                    ):
                        return {f"@param:{argument.id}"}
            parent = self.parents.get(id(expr))
            while parent is not None:
                if (
                    isinstance(parent, ast.For)
                    and isinstance(parent.target, ast.Name)
                    and parent.target.id == expr.id
                ):
                    values = self._eval_str_set_value(parent.iter, scope)
                    if values:
                        return values
                parent = self.parents.get(id(parent))
            if self._is_parameter(expr.id, function_name):
                tables: set[str] = set()
                for caller, _site, bound in self.call_sites.get(function_name, []):
                    present, argument = bound.get(expr.id, (False, None))
                    if present and argument is not None:
                        tables |= self._resolve_table_expr(argument, caller, caller, depth + 1)
                return tables
        return set()

    _SHARED_BACKUP_HELPERS = frozenset({
        "resolve_backup_destination", "resolve_backup_root",
        "reserve_backup_cohort", "reserve_backup_attempt",
        "reserve_custom_backup_dir", "resolve_artifact_destination",
        "select_artifact_destination",
    })

    def _shared_resolver_names(self) -> set[str]:
        names: set[str] = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "") in {
                "scripts._maintenance_safety", "_maintenance_safety",
            }:
                for item in node.names:
                    if item.name in self._SHARED_BACKUP_HELPERS:
                        names.add(item.asname or item.name)
            elif isinstance(node, ast.ImportFrom) and (node.module or "") == "scripts":
                for item in node.names:
                    if item.name == "_maintenance_safety":
                        names.add((item.asname or item.name) + ".")
            elif isinstance(node, ast.Import):
                for item in node.names:
                    if item.name in {"scripts._maintenance_safety", "_maintenance_safety"} and item.asname:
                        names.add(item.asname + ".")
        return names

    def _is_shared_resolver_call(self, call: ast.Call, shared_names: set[str]) -> bool:
        if isinstance(call.func, ast.Name):
            return call.func.id in shared_names
        if isinstance(call.func, ast.Attribute):
            root = call.func.value
            if isinstance(root, ast.Name) and root.id + "." in shared_names:
                return call.func.attr in self._SHARED_BACKUP_HELPERS
        return False

    def _destination_facts(
        self, expr: ast.expr | None, scope: str, shared_names: set[str],
        depth: int = 0, bindings: dict[str, tuple[ast.expr, str]] | None = None,
    ) -> tuple[bool, str | None]:
        """Bounded proof that a COPY destination derives from a shared resolve/reserve fact.

        A file destination is accepted only when its expression traces (through
        local assignments, parameters/callers, for-loop table values, and bounded
        path/quoting wrappers) to a call of the shared _maintenance_safety
        resolve/reserve helpers.  Marker tokens, literal path fragments and
        untraceable names are fail-closed.
        """
        bindings = bindings or {}
        if expr is None or depth > 12:
            return False, "destination expression missing or trace depth exceeded"
        if isinstance(expr, ast.Constant):
            if expr.value is None:
                # A typed/sentinel initializer such as ``backup_path: Path | None = None``
                # is not a destination value; the real assignment must still trace.
                return False, None
            if not isinstance(expr.value, str):
                return False, "destination is not a string"
            value = expr.value
            if (
                "/" in value or "\\" in value or ".." in value
                or ".planning" in value or "maintenance-backup" in value
                or "maintenance_backups" in value or "project_root" in value.lower()
                or re.match(r"^[A-Za-z]:", value)
            ):
                return False, f"literal path/marker fragment {value!r} is not a shared-resolved destination"
            return False, None
        if isinstance(expr, ast.Name):
            if expr.id in bindings:
                bound_expr, bound_scope = bindings[expr.id]
                return self._destination_facts(bound_expr, bound_scope, shared_names, depth + 1)
            for candidate_scope in (scope, "<module>"):
                assignments = self.local_assigns.get(candidate_scope, {}).get(expr.id)
                if assignments:
                    shared = False
                    for value in assignments:
                        ok, bad = self._destination_facts(value, candidate_scope, shared_names, depth + 1)
                        if bad:
                            return False, bad
                        shared = shared or ok
                    return shared, None
            constant = self.consts.get(expr.id)
            if isinstance(constant, str):
                return self._destination_facts(ast.Constant(value=constant), scope, shared_names, depth + 1)
            function = self.functions.get(scope)
            if function is not None and expr.id in _parameter_names(function):
                sites = self.call_sites.get(scope, [])
                if not sites:
                    return False, f"destination parameter {expr.id} has no in-file call site"
                shared = False
                for caller, _site, bound in sites:
                    present, argument = bound.get(expr.id, (False, None))
                    if not present or argument is None:
                        return False, f"caller omits destination parameter {expr.id}"
                    ok, bad = self._destination_facts(argument, caller, shared_names, depth + 1)
                    if bad:
                        return False, bad
                    shared = shared or ok
                return shared, None
            if self._resolve_table_expr(expr, scope, scope):
                return False, None
            return False, f"destination name {expr.id!r} is not traced to a shared resolver/reserve call"
        if isinstance(expr, ast.Attribute):
            return self._destination_facts(expr.value, scope, shared_names, depth + 1)
        if isinstance(expr, ast.BinOp):
            ok_l, bad_l = self._destination_facts(expr.left, scope, shared_names, depth + 1)
            ok_r, bad_r = self._destination_facts(expr.right, scope, shared_names, depth + 1)
            return ok_l or ok_r, bad_l or bad_r
        if isinstance(expr, ast.JoinedStr):
            shared = False
            for value in expr.values:
                if isinstance(value, ast.FormattedValue):
                    ok, bad = self._destination_facts(value.value, scope, shared_names, depth + 1)
                else:
                    ok, bad = self._destination_facts(value, scope, shared_names, depth + 1)
                if bad:
                    return False, bad
                shared = shared or ok
            return shared, None
        if isinstance(expr, ast.IfExp):
            ok_b, bad_b = self._destination_facts(expr.body, scope, shared_names, depth + 1)
            ok_o, bad_o = self._destination_facts(expr.orelse, scope, shared_names, depth + 1)
            return ok_b or ok_o, bad_b or bad_o
        if isinstance(expr, ast.Call):
            if self._is_shared_resolver_call(expr, shared_names):
                return True, None
            callee = _call_name(expr.func, self.aliases).split(".")[-1]
            if callee in {"str", "Path", "_sql_literal", "_quote", "_path_literal", "quote", "fspath"}:
                shared = False
                for argument in [*expr.args, *(keyword.value for keyword in expr.keywords)]:
                    ok, bad = self._destination_facts(argument, scope, shared_names, depth + 1)
                    if bad:
                        return False, bad
                    shared = shared or ok
                return shared, None
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "replace":
                shared = False
                ok, bad = self._destination_facts(expr.func.value, scope, shared_names, depth + 1)
                if bad:
                    return False, bad
                shared = shared or ok
                for argument in expr.args:
                    _ok, bad = self._destination_facts(argument, scope, shared_names, depth + 1)
                    if bad:
                        return False, bad
                return shared, None
            if isinstance(expr.func, ast.Name) and expr.func.id in self.functions:
                function = self.functions[expr.func.id]
                names, defaults = _signature(function)
                bound = _bind_call_args(expr, names, defaults)
                local_bindings: dict[str, tuple[ast.expr, str]] = {}
                for name, (present, argument) in bound.items():
                    if present and argument is not None:
                        local_bindings[name] = (argument, scope)
                shared = False
                returns: list[ast.Return] = []
                stack = list(function.body)
                while stack:
                    node = stack.pop()
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    if isinstance(node, ast.Return):
                        returns.append(node)
                    stack.extend(ast.iter_child_nodes(node))
                if not returns:
                    return False, f"destination helper {expr.func.id} has no return"
                for returned in returns:
                    ok, bad = self._destination_facts(
                        returned.value, expr.func.id, shared_names, depth + 1, local_bindings,
                    )
                    if bad:
                        return False, bad
                    shared = shared or ok
                return shared, None
            return False, (
                f"destination call {callee or ast.unparse(expr.func)} is not a shared "
                "resolver/reserve or bounded wrapper"
            )
        if isinstance(expr, ast.Subscript):
            return self._destination_facts(expr.value, scope, shared_names, depth + 1)
        return False, f"unsupported destination expression {type(expr).__name__}"

    def _copy_artifacts(self):
        artifacts = []
        shared_names = self._shared_resolver_names()
        for call in ast.walk(self.tree):
            if not isinstance(call, ast.Call):
                continue
            scope = self._enclosing_scope(call)
            if scope not in self.functions:
                continue
            sql_expr = call.args[0] if call.args else next(
                (keyword.value for keyword in call.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS), None,
            )
            if sql_expr is None:
                continue
            # COPY artifact extraction must keep dynamic table/{slots}/target
            # format slots so the bounded artifact proof can accept a shared
            # resolver or report the concrete destination/table rejection reason
            # (a bad literal Path must not silently collapse to zero artifacts).
            # SQL write/readonly facts elsewhere remain strict.
            resolved = self._sql_text_and_formats(
                sql_expr, scope, strict_formats=False,
            )
            if resolved is None:
                continue
            text, formats = resolved
            stripped = text.lstrip()
            if not stripped.upper().startswith("COPY"):
                continue
            match = re.match(r"COPY\s+(.*?)\s+TO\s+", stripped, re.S | re.I)
            if not match:
                continue
            source_part = match.group(1).strip()
            expanded = source_part
            predicate_text = source_part
            unresolved_source_formats: list[str] = []
            placeholder_format_indices: list[int] = []
            for index, formatted in enumerate(formats):
                token = "{" + str(index) + "}"
                if token not in source_part:
                    continue
                expanded_text = self._sql_text_and_formats(
                    formatted, scope, strict_formats=False,
                )
                if expanded_text is not None and not expanded_text[1]:
                    expanded = expanded.replace(token, expanded_text[0])
                    predicate_text = predicate_text.replace(token, expanded_text[0])
                    continue
                if self._known_placeholder_expr(formatted, scope):
                    # A verified '?'-placeholder factory is the only unresolved
                    # source slot that can keep a bounded COPY predicate alive.
                    expanded = expanded.replace(token, "?")
                    predicate_text = predicate_text.replace(token, "?")
                    placeholder_format_indices.append(index)
                    continue
                # Unknown predicate/table interpolation: keep an explicit marker
                # so the artifact proof cannot strip braces and pretend bounded.
                # Angle-bracket marker: never an identifier, so table regexes and
                # tokenizers cannot mistake an unresolved slot for a literal name.
                marker = f"<slot{index}>"
                expanded = expanded.replace(token, marker)
                predicate_text = predicate_text.replace(token, marker)
                unresolved_source_formats.append(ast.unparse(formatted))
            expanded = expanded.replace("{", " ").replace("}", " ")
            tables: set[str] = set()
            if expanded.lstrip().startswith("("):
                from_match = re.search(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_]*)", expanded, re.I)
                if from_match:
                    tables.add(from_match.group(1))
            else:
                token = expanded.strip().split()[0] if expanded.strip() else ""
                if token and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token):
                    tables.add(token)
            if not tables:
                placeholder = re.search(r"\{(\d+)\}", source_part)
                if placeholder and int(placeholder.group(1)) < len(formats):
                    tables |= self._resolve_table_expr(
                        formats[int(placeholder.group(1))], scope, scope,
                    )
            if not tables:
                continue
            dest_expr: ast.expr | None = None
            dest_match = re.search(r"\bTO\s+'?\{(\d+)\}'?", text, re.I)
            if dest_match and int(dest_match.group(1)) < len(formats):
                dest_expr = formats[int(dest_match.group(1))]
            else:
                name_match = re.search(r"\bTO\s+([A-Za-z_][A-Za-z0-9_]*)", text, re.I)
                if name_match:
                    dest_expr = ast.Name(id=name_match.group(1), ctx=ast.Load())
                else:
                    literal_match = re.search(r"\bTO\s+'([^']*)'", text, re.I)
                    if literal_match:
                        dest_expr = ast.Constant(value=literal_match.group(1))
            dest_shared, dest_bad = self._destination_facts(dest_expr, scope, shared_names)
            source_is_query = expanded.lstrip().startswith("(")
            empty_snapshot = bool(re.search(r"\bWHERE\s+FALSE\b", expanded, re.I))
            bounded_rows = (not source_is_query) or bool(
                re.search(r"\bWHERE\b|\bJOIN\b", expanded, re.I)
            ) or empty_snapshot
            artifacts.append((
                call, scope, tables,
                f"shared-resolved={dest_shared}; query={source_is_query}; bounded={bounded_rows}; "
                f"empty={empty_snapshot}; dest={ast.unparse(dest_expr)[:100] if dest_expr is not None else '<missing>'}",
                dest_shared, dest_bad, bounded_rows, empty_snapshot,
                " ".join(expanded.split()),
                {
                    "text": " ".join(predicate_text.split()),
                    "unresolved": unresolved_source_formats,
                    "placeholder_indices": placeholder_format_indices,
                    "formats": formats,
                    "dest_expr": dest_expr,
                    "dest_scope": scope,
                },
            ))
        return artifacts


    # -- task-244: call-site cohort proof ---------------------------------- #
    # 名字相交（helper 内部 `stock_code` 命中）不再算同一 cohort：必须把
    # 写入侧循环 source 与备份侧 COPY 参数各自经参数绑定落到**同一个 caller 的
    # 同一个实参表达式**，且该名字在备份之后没有被重绑定/改写。切片、别名、
    # 动态选择一律不证明（fail closed）。
    def _scope_nodes(self, scope: str) -> list[ast.AST]:
        function = self.functions.get(scope)
        body = self.tree.body if function is None else function.body
        nodes: list[ast.AST] = []
        stack = list(body)
        while stack:
            node = stack.pop(0)
            nodes.append(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            stack.extend(ast.iter_child_nodes(node))
        return nodes

    # -- task-246/249：cohort 完整性（容器别名 / 绑定方法 / 内建遮蔽 / 真实连接） -- #
    # 判据：写入侧**每一个** cohort 来源都必须由某个备份实参承担；任一来源缺
    # 备份、或备份之后该集合对象可能被改写/重绑/交给未知可调用对象，一律
    # fail closed。task-249 把别名证明扩展为：容器包装（list/tuple/dict/set）、
    # 成员下标/属性、成员迭代、绑定方法对象，以及经本地 helper 返回的别名；
    # 无法证明时给出显式 unsupported 原因，而不是仅凭变量名/形参名/文件名叫安全。
    _COHORT_READONLY_CALLS = frozenset({
        "len", "bool", "any", "all", "min", "max", "sum", "sorted", "list",
        "tuple", "set", "frozenset", "dict", "str", "repr", "print", "isinstance",
        "enumerate", "zip", "reversed", "abs", "round", "iter", "next", "hash", "id",
    })
    _COHORT_SCALAR_BUILTINS = frozenset({
        "len", "bool", "any", "all", "sum", "str", "repr", "print", "isinstance",
        "abs", "round", "hash", "id",
    })
    _COHORT_SEQUENCE_BUILTINS = frozenset({"list", "tuple", "sorted", "set", "frozenset"})
    _COHORT_MEMBER_BUILTINS = frozenset({"min", "max", "next"})
    _COHORT_ITER_BUILTINS = frozenset({"enumerate", "zip", "reversed", "iter"})
    #: 直接落在这几个方法上的调用一定改写原集合；copy/count/index 等只读方法单独
    #: 处理（返回值仍按 container/exact 追踪，不能借只读名字洗掉成员引用）。
    _COHORT_MUTATING_METHODS = frozenset({
        "append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse",
        "update", "setdefault", "popitem", "appendleft", "extendleft", "rotate",
        "__setitem__", "__delitem__", "__iadd__", "__imul__",
    })
    _COHORT_READONLY_METHODS = frozenset({
        "count", "index", "copy", "__len__", "__contains__", "__getitem__", "__iter__",
    })

    class _CohortAliasModel:
        """cohort 别名模型：exact=集合对象本身；containers=可能装着它的容器；
        bound=从集合/容器上提取的绑定方法或属性对象；names=根标识符名。"""

        __slots__ = ("exact", "containers", "bound", "names", "attrs", "native")

        def __init__(self, root: str | None = None) -> None:
            self.exact: set[str] = set()
            self.containers: set[str] = set()
            self.bound: set[str] = set()
            self.names: set[str] = set()
            # class-body field aliases (``class _H: fn = codes.append``) and
            # containers proven to be plain native list/tuple/dict objects.
            self.attrs: set[str] = set()
            self.native: set[str] = set()
            if root is not None:
                self.exact.add(root)
                self.names.add(root)

        def add_exact(self, root: str) -> bool:
            changed = root not in self.exact or root not in self.names
            self.exact.add(root)
            self.names.add(root)
            return changed

        def add_container(self, root: str) -> bool:
            changed = root not in self.containers or root not in self.names
            self.containers.add(root)
            self.names.add(root)
            return changed

        def add_bound(self, root: str) -> bool:
            changed = root not in self.bound or root not in self.names
            self.bound.add(root)
            self.names.add(root)
            return changed

    def _nodes_of_function(self, function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
        nodes: list[ast.AST] = []
        stack = list(function.body)
        while stack:
            node = stack.pop(0)
            nodes.append(node)
            stack.extend(ast.iter_child_nodes(node))
        return nodes

    def _deep_nodes(self, scope: str) -> list[ast.AST]:
        """整个 scope 的全部节点，**包含**嵌套 def / class / lambda 内部。"""
        function = self.functions.get(scope)
        if function is not None:
            return self._nodes_of_function(function)
        nodes: list[ast.AST] = []
        stack = list(self.tree.body)
        while stack:
            node = stack.pop(0)
            nodes.append(node)
            stack.extend(ast.iter_child_nodes(node))
        return nodes

    @staticmethod
    def _target_binds(target: ast.AST, names: set[str]) -> bool:
        return any(
            isinstance(node, ast.Name) and node.id in names for node in ast.walk(target)
        )

    @staticmethod
    def _bound_names(node: ast.AST) -> set[str]:
        """该语句绑定的名字（含 import / def / class / match / except / with-as）。"""
        names: set[str] = set()
        if isinstance(node, ast.Assign):
            targets: list[ast.AST] = list(node.targets)
        elif isinstance(
            node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor)
        ):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [
                item.optional_vars for item in node.items
                if item.optional_vars is not None
            ]
        elif isinstance(node, ast.Delete):
            targets = list(node.targets)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                names.add(item.asname or item.name.split(".")[0])
            return names
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            return names
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            if node.name:
                names.add(node.name)
            return names
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                names.add(node.rest)
            return names
        else:
            return names
        for target in targets:
            for item in ast.walk(target):
                if isinstance(item, ast.Name):
                    names.add(item.id)
        return names

    @staticmethod
    def _declared_names(node: ast.AST) -> set[str]:
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return set(node.names)
        return set()

    # -- task-249：容器/绑定方法/helper 返回值的别名模型 --------------------- #
    def _cohort_alias_model(
        self, scope: str, name: str, *, nodes: list[ast.AST] | None = None,
        extra_roots: set[str] | None = None,
    ) -> _CohortAliasModel:
        model = self._CohortAliasModel(name)
        for extra in extra_roots or set():
            model.exact.add(extra)
            model.containers.add(extra)
            model.names.add(extra)
        if nodes is None:
            nodes = self._deep_nodes(scope)
        for _ in range(10):
            changed = False
            for node in nodes:
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                    value = node.value
                elif isinstance(node, ast.NamedExpr) or (
                    isinstance(node, ast.AnnAssign) and node.value is not None
                ):
                    targets = [node.target]
                    value = node.value
                elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                    iter_kinds = self._expr_kind(node.iter, model, scope)
                    if "container" in iter_kinds:
                        for item in ast.walk(node.target):
                            if isinstance(item, ast.Name):
                                changed |= model.add_exact(item.id)
                                changed |= model.add_container(item.id)
                    continue
                else:
                    continue
                kinds = self._expr_kind(value, model, scope)
                if not kinds:
                    continue
                # 通过下标/属性把别名放进容器：holder[0] = indicator_codes
                for target in targets:
                    if isinstance(target, (ast.Subscript, ast.Attribute)):
                        base = target.value
                        if isinstance(base, ast.Name):
                            changed |= model.add_container(base.id)
                        else:
                            changed |= model.add_container(ast.unparse(base))
                        continue
                if isinstance(target, ast.Name):
                    parent = self.parents.get(id(node))
                    if (
                        isinstance(parent, ast.ClassDef)
                        and node in parent.body
                        and isinstance(node, ast.Assign)
                    ):
                        model.attrs.add(target.id)
                    if isinstance(value, (ast.List, ast.Tuple, ast.Dict, ast.Set)) or (
                        isinstance(value, ast.Call)
                        and isinstance(value.func, ast.Name)
                        and value.func.id in {"list", "tuple", "dict", "set", "frozenset", "sorted"}
                        and self._shadowed_builtin_kind(value.func.id, scope)[0] is None
                    ):
                        model.native.add(target.id)
                    if "bound" in kinds:
                        changed |= model.add_bound(target.id)
                    if "exact" in kinds:
                        changed |= model.add_exact(target.id)
                    if "container" in kinds:
                        changed |= model.add_container(target.id)
                    continue
                if isinstance(target, (ast.Tuple, ast.List)):
                        names = [item for item in target.elts if isinstance(item, ast.Name)]
                        if not names:
                            continue
                        if (
                            isinstance(value, (ast.Tuple, ast.List))
                            and len(value.elts) == len(target.elts)
                        ):
                            for element, target_el in zip(
                                value.elts, target.elts, strict=True,
                            ):
                                if not isinstance(target_el, ast.Name):
                                    continue
                                el_kinds = self._expr_kind(element, model, scope)
                                if "bound" in el_kinds:
                                    changed |= model.add_bound(target_el.id)
                                if "exact" in el_kinds:
                                    changed |= model.add_exact(target_el.id)
                                if "container" in el_kinds:
                                    changed |= model.add_container(target_el.id)
                        else:
                            for item in names:
                                if "bound" in kinds:
                                    changed |= model.add_bound(item.id)
                                if "exact" in kinds:
                                    changed |= model.add_exact(item.id)
                                if "container" in kinds:
                                    changed |= model.add_container(item.id)
                        continue
            if not changed:
                break
        return model

    def _cohort_aliases(self, scope: str, name: str) -> set[str]:
        """兼容旧接口：返回可能承载/引用该集合的根名字集合（含容器/绑定方法）。"""
        return set(self._cohort_alias_model(scope, name).names)

    def _expr_kind(
        self, expr: ast.expr | None, model: _CohortAliasModel, scope: str,
        bindings: dict[str, set[str]] | None = None, depth: int = 0,
    ) -> set[str]:
        """表达式可能承载的 cohort 角色：exact / container / bound。"""
        if expr is None or depth > 8:
            return set()
        if isinstance(expr, ast.Name):
            if bindings is not None and expr.id in bindings:
                return set(bindings[expr.id])
            kinds: set[str] = set()
            if expr.id in model.exact:
                kinds.add("exact")
            if expr.id in model.containers:
                kinds.add("container")
            if expr.id in model.bound:
                kinds.add("bound")
            return kinds
        if isinstance(expr, ast.Starred):
            return self._expr_kind(expr.value, model, scope, bindings, depth + 1)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            if any(self._expr_kind(item, model, scope, bindings, depth + 1) for item in expr.elts):
                return {"container"}
            return set()
        if isinstance(expr, ast.Dict):
            values = [item for item in (*expr.keys, *expr.values) if item is not None]
            if any(self._expr_kind(item, model, scope, bindings, depth + 1) for item in values):
                return {"container"}
            return set()
        if isinstance(expr, ast.Subscript):
            base_kinds = self._expr_kind(expr.value, model, scope, bindings, depth + 1)
            if "container" in base_kinds or "bound" in base_kinds:
                return {"exact", "container"}
            if "exact" in base_kinds:
                # 索引 cohort 本身得到元素，不是集合对象；但若 base 同时是容器，
                # 上面的 container 分支已 fail closed。
                return set()
            return set()
        if isinstance(expr, ast.Attribute):
            base_kinds = self._expr_kind(expr.value, model, scope, bindings, depth + 1)
            kinds = {"bound"} if base_kinds else set()
            if expr.attr in model.attrs:
                kinds.add("bound")
            return kinds
        if isinstance(expr, ast.Call):
            return self._call_result_kinds(expr, model, scope, bindings, depth + 1)
        if isinstance(expr, ast.IfExp):
            return (
                self._expr_kind(expr.body, model, scope, bindings, depth + 1)
                | self._expr_kind(expr.orelse, model, scope, bindings, depth + 1)
            )
        if isinstance(expr, ast.BoolOp):
            kinds = set()
            for value in expr.values:
                kinds |= self._expr_kind(value, model, scope, bindings, depth + 1)
            return kinds
        if isinstance(expr, ast.NamedExpr):
            return self._expr_kind(expr.value, model, scope, bindings, depth + 1)
        if isinstance(expr, ast.Lambda):
            body_kinds = self._expr_kind(expr.body, model, scope, bindings, depth + 1)
            default_kinds: set[str] = set()
            for default in [*expr.args.defaults, *expr.args.kw_defaults]:
                if default is not None:
                    default_kinds |= self._expr_kind(
                        default, model, scope, bindings, depth + 1,
                    )
            kinds = set(body_kinds) | default_kinds
            if body_kinds:
                kinds |= {"exact", "container"}
            if default_kinds:
                # A lambda whose defaults capture a bound method/cohort holds the
                # original cohort capability; calling/forwarding it is not safe
                # merely because its body does not name the root.
                kinds.add("bound")
            return kinds
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            # 推导式结果只含元素；只有元素表达式本身承载 cohort/容器（或迭代的是
            # 一个装着 cohort 的容器，其目标名由 fixpoint 加入 model）时才把结果
            # 当容器。迭代 cohort 根得到的是标量元素，不能把结果误判为别名
            # （如 ", ".join("?" for _ in codes)）。
            kinds: set[str] = set()
            if isinstance(expr, ast.DictComp):
                kinds |= self._expr_kind(expr.key, model, scope, bindings, depth + 1)
                kinds |= self._expr_kind(expr.value, model, scope, bindings, depth + 1)
            else:
                kinds |= self._expr_kind(expr.elt, model, scope, bindings, depth + 1)
            return {"container"} if kinds else set()
        return set()

    def _function_return_kinds(
        self, function: ast.FunctionDef | ast.AsyncFunctionDef, call: ast.Call,
        model: _CohortAliasModel, scope: str, outer_bindings: dict[str, set[str]] | None,
        depth: int,
    ) -> set[str]:
        ordered = [*function.args.posonlyargs, *function.args.args]
        local_bindings: dict[str, set[str]] = {}
        for parameter in [*ordered, *function.args.kwonlyargs]:
            local_bindings[parameter.arg] = set()
        for index, argument in enumerate(call.args):
            if isinstance(argument, ast.Starred):
                kinds = self._expr_kind(argument.value, model, scope, outer_bindings, depth + 1)
                for parameter in [*ordered, *function.args.kwonlyargs]:
                    if not local_bindings.get(parameter.arg):
                        local_bindings[parameter.arg] = set(kinds)
                continue
            if index < len(ordered):
                local_bindings[ordered[index].arg] = self._expr_kind(
                    argument, model, scope, outer_bindings, depth + 1,
                )
        for keyword in call.keywords:
            if keyword.arg is None:
                kinds = self._expr_kind(keyword.value, model, scope, outer_bindings, depth + 1) if keyword.value is not None else set()
                for parameter in [*ordered, *function.args.kwonlyargs]:
                    if not local_bindings.get(parameter.arg):
                        local_bindings[parameter.arg] = set(kinds)
            elif keyword.arg in local_bindings:
                local_bindings[keyword.arg] = self._expr_kind(
                    keyword.value, model, scope, outer_bindings, depth + 1,
                )
        nodes = self._nodes_of_function(function)
        for node in nodes:
            if isinstance(node, ast.Assign):
                kinds = self._expr_kind(node.value, model, scope, local_bindings, depth + 1)
                for target in node.targets:
                    for item in ast.walk(target):
                        if isinstance(item, ast.Name):
                            local_bindings[item.id] = set(kinds)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                kinds = self._expr_kind(node.value, model, scope, local_bindings, depth + 1)
                if isinstance(node.target, ast.Name):
                    local_bindings[node.target.id] = set(kinds)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                kinds = self._expr_kind(node.iter, model, scope, local_bindings, depth + 1)
                if "container" in kinds:
                    for item in ast.walk(node.target):
                        if isinstance(item, ast.Name):
                            local_bindings[item.id] = {"exact", "container"}
            elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
                local_bindings[node.target.id] = self._expr_kind(
                    node.value, model, scope, local_bindings, depth + 1,
                )
        result: set[str] = set()
        for node in nodes:
            if not isinstance(node, ast.Return) or node.value is None:
                continue
            result |= self._expr_kind(node.value, model, scope, local_bindings, depth + 1)
        return result

    def _call_result_kinds(
        self, call: ast.Call, model: _CohortAliasModel, scope: str,
        bindings: dict[str, set[str]] | None = None, depth: int = 0,
    ) -> set[str]:
        if depth > 7:
            return {"exact", "container"} if any(
                self._expr_kind(arg, model, scope, bindings, depth + 1)
                for arg in [*call.args, *(kw.value for kw in call.keywords if kw.value is not None)]
            ) else set()
        func = call.func
        arguments = [*call.args, *(kw.value for kw in call.keywords if kw.value is not None)]
        argument_kinds = [self._expr_kind(arg, model, scope, bindings, depth + 1) for arg in arguments]
        if isinstance(func, ast.Attribute):
            receiver_kinds = self._expr_kind(func.value, model, scope, bindings, depth + 1)
            attr = func.attr
            if attr in {"count", "index", "__len__", "__contains__"}:
                return set()
            if attr == "copy":
                if "container" in receiver_kinds:
                    return {"container"}
                return set()
            if attr == "__iter__":
                return {"container"} if "container" in receiver_kinds else set()
            if attr == "__getitem__":
                return {"exact", "container"} if "container" in receiver_kinds else set()
            if attr in self._COHORT_MUTATING_METHODS:
                return set()
            if attr in _SQL_SINK_METHODS:
                return set()
            if receiver_kinds:
                # 包装对象/别名上的未知方法（如 getindex）：结果按可能返回原
                # cohort 或容器处理（Unknown fail closed）。
                return {"exact", "container"}
            if any(argument_kinds):
                return {"exact", "container"}
            return set()
        if isinstance(func, ast.Name):
            name = func.id
            if name in model.bound:
                return set()
            shadow_kind, target_node = self._shadowed_builtin_kind(name, scope)
            if shadow_kind is None:
                if name in self._COHORT_SCALAR_BUILTINS:
                    return set()
                if name in self._COHORT_SEQUENCE_BUILTINS:
                    if not call.args:
                        return set()
                    first_kinds = argument_kinds[0] if argument_kinds else set()
                    if "container" in first_kinds:
                        return {"container"}
                    return set()
                if name in self._COHORT_MEMBER_BUILTINS or name in self._COHORT_ITER_BUILTINS:
                    if any("container" in kinds for kinds in argument_kinds):
                        if name in self._COHORT_MEMBER_BUILTINS:
                            return {"exact", "container"}
                        return {"container"}
                    return set()
                if name == "dict":
                    if any("container" in kinds for kinds in argument_kinds):
                        return {"container"}
                    return set()
                if name == "getattr":
                    if call.args and self._expr_kind(call.args[0], model, scope, bindings, depth + 1):
                        return {"bound", "exact", "container"}
                    return set()
                if name in self.local_classes:
                    # 本地类实例若构造实参含 cohort：它是可能装着 cohort 的包装
                    # 对象（container），不是 cohort 本身；成员经 .getindex 等未知
                    # 方法取出时再按潜在别名处理。
                    return {"container"} if any(argument_kinds) else set()
                target = self.functions.get(name)
                if target is not None:
                    return self._function_return_kinds(
                        target, call, model, scope, bindings, depth + 1,
                    )
                if any(argument_kinds):
                    return {"exact", "container"}
                return set()
            if shadow_kind == "function" and target_node is not None:
                return self._function_return_kinds(
                    target_node, call, model, scope, bindings, depth + 1,
                )
            if name in self.local_classes:
                return {"container"} if any(argument_kinds) else set()
            # 被 import/赋值/参数遮蔽的内建：结果未知，任何别名实参都 fail closed。
            if any(argument_kinds):
                return {"exact", "container"}
            return set()
        if any(argument_kinds):
            return {"exact", "container"}
        return set()

    def _shadowed_builtin_kind(
        self, name: str, scope: str,
    ) -> tuple[str | None, ast.FunctionDef | ast.AsyncFunctionDef | None]:
        """返回 (None=未被遮蔽可当内建, function=本地 FunctionDef, shadowed=其它遮蔽)。"""
        bindings: list[tuple[str, ast.AST]] = []
        for statement in self._scope_statements("<module>"):
            if name not in self._bound_names(statement):
                continue
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bindings.append(("function", statement))
            elif isinstance(statement, ast.ClassDef):
                bindings.append(("class", statement))
            elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                bindings.append(("import", statement))
            else:
                bindings.append(("other", statement))
        if scope != "<module>" and scope in self.functions:
            function = self.functions.get(scope)
            if function is not None and name in _parameter_names(function):
                bindings.append(("param", function))
            for statement in self._scope_statements(scope):
                if name not in self._bound_names(statement):
                    continue
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    bindings.append(("function", statement))
                elif isinstance(statement, ast.ClassDef):
                    bindings.append(("class", statement))
                elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                    bindings.append(("import", statement))
                else:
                    bindings.append(("other", statement))
        if not bindings:
            return None, None
        if all(kind == "function" for kind, _node in bindings):
            target = bindings[-1][1]
            assert isinstance(target, (ast.FunctionDef, ast.AsyncFunctionDef))
            return "function", target
        return "shadowed", None

    def _local_class_node(self, name: str) -> ast.ClassDef | None:
        matches = [
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.ClassDef) and node.name == name
        ]
        if len(matches) != 1:
            return None
        return matches[0]

    def _passes_alias(
        self, expr: ast.AST, model: _CohortAliasModel, scope: str,
        bindings: dict[str, set[str]] | None = None,
    ) -> bool:
        """该表达式是否把集合对象/容器/绑定方法交了出去。"""
        if isinstance(expr, ast.Starred):
            return self._passes_alias(expr.value, model, scope, bindings)
        if isinstance(expr, (ast.expr, ast.AST)):
            return bool(self._expr_kind(expr, model, scope, bindings))
        return False

    def _call_passes_alias(
        self, node: ast.Call, model: _CohortAliasModel, scope: str,
    ) -> bool:
        return any(
            self._passes_alias(argument, model, scope) for argument in node.args
        ) or any(
            self._passes_alias(keyword.value, model, scope) for keyword in node.keywords
        )

    def _receiver_is_native_collection(
        self, expr: ast.expr, model: _CohortAliasModel, scope: str,
    ) -> bool:
        """Native list/tuple/dict object proven to be the original collection/container."""
        if isinstance(expr, ast.Name):
            if expr.id in model.native:
                return True
            return (
                expr.id in model.exact
                and expr.id not in model.containers
                and expr.id not in model.bound
            )
        if isinstance(expr, (ast.List, ast.Tuple, ast.Dict, ast.Set)):
            return True
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id in {"list", "tuple", "dict", "set", "frozenset", "sorted"}
        ):
            return self._shadowed_builtin_kind(expr.func.id, scope)[0] is None
        return False

    def _single_local_method(
        self, attr: str,
    ) -> tuple[ast.ClassDef, ast.FunctionDef | ast.AsyncFunctionDef] | None:
        matches: list[tuple[ast.ClassDef, ast.FunctionDef | ast.AsyncFunctionDef]] = []
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == attr
                ):
                    matches.append((node, item))
        if len(matches) != 1:
            return None
        return matches[0]

    def _method_may_mutate_body(
        self, class_node: ast.ClassDef, method: ast.FunctionDef | ast.AsyncFunctionDef,
        model: _CohortAliasModel, caller_kinds: set[str], depth: int,
    ) -> bool:
        """Conservative bounded (max depth 4) body proof for a wrapper method."""
        if depth > 4:
            return True
        if method.args.vararg is not None or method.args.kwarg is not None:
            return True
        ordered = [*method.args.posonlyargs, *method.args.args]
        if not ordered or ordered[0].arg not in {"self", "cls"}:
            return True
        scope_name = f"<method:{class_node.name}.{method.name}@{method.lineno}>"
        nodes = self._nodes_of_function(method)
        local_model = self._cohort_alias_model(
            scope_name, ordered[0].arg, nodes=nodes,
            extra_roots=set(model.names),
        )
        if "bound" in caller_kinds:
            local_model.add_bound(ordered[0].arg)
        if "exact" in caller_kinds:
            local_model.add_exact(ordered[0].arg)
        if "container" in caller_kinds:
            local_model.add_container(ordered[0].arg)
        for node in nodes:
            if self._declared_names(node) & local_model.names:
                return True
            if isinstance(node, ast.AugAssign) and self._target_binds(node.target, local_model.names):
                return True
            if isinstance(node, ast.Delete) and any(
                self._target_binds(item, local_model.names) for item in node.targets
            ):
                return True
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, (ast.Subscript, ast.Attribute)) and self._target_binds(
                        target, local_model.names,
                    ):
                        return True
            if isinstance(node, ast.Call):
                if self._call_mutates_alias(node, local_model, scope_name):
                    return True
                if self._call_passes_alias(node, local_model, scope_name) and not self._callee_readonly(
                    node, local_model, depth + 1, scope_name,
                ):
                    return True
        return False

    def _call_mutates_alias(
        self, node: ast.Call, model: _CohortAliasModel, scope: str,
    ) -> bool:
        """receiver.method(...) / 绑定方法别名调用是否改写 cohort。"""
        func = node.func
        if isinstance(func, ast.Lambda):
            return bool(self._expr_kind(func, model, scope))
        if isinstance(func, ast.Attribute):
            kinds = self._expr_kind(func.value, model, scope)
            attr_kinds = self._expr_kind(func, model, scope)
            if func.attr in self._COHORT_MUTATING_METHODS:
                return bool(attr_kinds)
            if func.attr in self._COHORT_READONLY_METHODS:
                if not attr_kinds:
                    return False
                if self._receiver_is_native_collection(func.value, model, scope):
                    return False
                pair = self._single_local_method(func.attr)
                if pair is None:
                    # A wrapper/unknown receiver cannot borrow a readonly method
                    # name (copy/count/index) as a blanket safety ticket.
                    return True
                return self._method_may_mutate_body(
                    pair[0], pair[1], model, kinds or {"container"}, 0,
                )
            if "exact" in kinds:
                return True
            if "bound" in kinds:
                return True
            if "container" in kinds:
                pair = self._single_local_method(func.attr)
                if pair is None:
                    return True
                return self._method_may_mutate_body(
                    pair[0], pair[1], model, kinds, 0,
                )
            # class-body field / attribute holding a bound cohort method.
            return "bound" in attr_kinds
        if isinstance(func, ast.Name):
            # 参数已按实参角色（exact/container/bound）绑定；被调用即可能带走原
            # cohort 能力（bound method 调用、包装对象 __call__ 或调用别名）。
            return bool(self._expr_kind(func, model, scope))
        if isinstance(func, (ast.Subscript, ast.Call)):
            # 下标取出的成员或链式返回的绑定方法再调用：结果角色非空即 fail closed。
            return bool(self._expr_kind(func, model, scope))
        return False

    def _sql_sink_payload_readonly(
        self, node: ast.Call, model: _CohortAliasModel, scope: str,
    ) -> bool:
        """SQL sink 的绑定参数只有在三条同时证出时才算只读，否则 Unsupported。

        1. SQL 实参是可解析的字面 SQL（const / f-string / 单次赋值的名字）；
        2. receiver 是真正由已验证 store/path 打开的事务连接（或
           write_connection），并且参数位置只作为绑定参数容器（第二个位置实参
           或 parameters/params/args）。_strict_connection_status 拒绝任意形参
           名（除非全部 in-file 调用点都能绑到已验证 store）、拒绝任意 self.attr；
        3. 集合只出现在参数容器位置，既不在 SQL 实参里也不在 receiver 里。
        """
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in _SQL_SINK_METHODS:
            return False
        sql_expr: ast.expr | None = None
        payload: list[ast.expr] = []
        for index, argument in enumerate(node.args):
            if index == 0:
                sql_expr = argument
            elif index == 1:
                payload.append(argument)
            else:
                # execute(sql, params) 只证明第二个位置参数是绑定容器；更多位置
                # 实参（可能是 receiver/方法重载）不可证明只读。
                return False
        for keyword in node.keywords:
            if keyword.arg in _SQL_ARGUMENT_KEYWORDS:
                if sql_expr is not None:
                    return False
                sql_expr = keyword.value
            elif keyword.arg in {"parameters", "params", "args"}:
                payload.append(keyword.value)
            else:
                return False
        if sql_expr is None or len(payload) != 1:
            return False
        if self._sql_text_and_formats(sql_expr, scope) is None:
            return False
        if self._passes_alias(sql_expr, model, scope) or self._passes_alias(func.value, model, scope):
            return False
        ok, _detail = self._strict_connection_status(
            func.value, scope, node, allow_write=True,
        )
        if not ok:
            return False
        return any(self._passes_alias(item, model, scope) for item in payload)

    def _callee_readonly(
        self, node: ast.Call, model: _CohortAliasModel, depth: int, scope: str,
    ) -> bool:
        """把集合交给该调用是否可证明只读；未知一律 False（fail closed）。"""
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr in _SQL_SINK_METHODS:
                return self._sql_sink_payload_readonly(node, model, scope)
            receiver_kinds = self._expr_kind(func.value, model, scope)
            if not receiver_kinds:
                return False
            if func.attr in self._COHORT_MUTATING_METHODS:
                return False
            native = self._receiver_is_native_collection(func.value, model, scope)
            if native:
                # Directly proven native list/tuple/dict: only the known readonly
                # method names are safe; any other method stays fail-closed.
                return func.attr in self._COHORT_READONLY_METHODS
            pair = self._single_local_method(func.attr)
            if pair is None:
                return False
            class_node, method = pair
            if self._method_may_mutate_body(class_node, method, model, receiver_kinds, depth):
                return False
            # Arguments carrying the cohort must also be proven non-mutating by
            # the wrapper method body (same check as the local-function path).
            method_scope = f"<method:{class_node.name}.{method.name}@{method.lineno}>"
            ordered = [*method.args.posonlyargs, *method.args.args]
            parameters = _parameter_names(method)
            arg_offset = 1 if ordered and ordered[0].arg in {"self", "cls"} else 0
            if method.args.vararg is not None or method.args.kwarg is not None:
                return False
            for index, argument in enumerate(node.args):
                if not self._passes_alias(argument, model, scope):
                    continue
                if isinstance(argument, ast.Starred):
                    return False
                position = index + arg_offset
                if position >= len(ordered):
                    return False
                if self._param_may_mutate(
                    method_scope, ordered[position].arg, depth + 1, method, model,
                    self._expr_kind(argument, model, scope),
                ):
                    return False
            for keyword in node.keywords:
                if keyword.arg is None or keyword.arg not in parameters:
                    return False
                if self._passes_alias(keyword.value, model, scope) and self._param_may_mutate(
                    method_scope, keyword.arg, depth + 1, method, model,
                    self._expr_kind(keyword.value, model, scope),
                ):
                    return False
            return True
        if not isinstance(func, ast.Name):
            return False
        name = func.id
        if name in model.bound:
            return False
        shadow_kind, target = self._shadowed_builtin_kind(name, scope)
        if shadow_kind is None:
            if name in self._COHORT_READONLY_CALLS:
                return True
            target = self.functions.get(name)
            if target is None:
                return False
            target_scope = name
        arg_offset = 0
        if shadow_kind == "function" and target is not None:
            target_scope = (
                name if target in self.functions.values()
                else f"<nested:{name}@{getattr(target, 'lineno', 0)}>"
            )
        else:
            # 本地类构造：仅当 __init__ 有显式 caller 实参、无基类干扰且函数体
            # 不改写/不转交这些实参时才可证明构造本身只读。
            class_node = self._local_class_node(name)
            if class_node is None or class_node.bases:
                return False
            init = next(
                (
                    item for item in class_node.body
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == "__init__"
                ),
                None,
            )
            if init is None:
                return False
            init_ordered = [*init.args.posonlyargs, *init.args.args]
            if not init_ordered or init_ordered[0].arg not in {"self", "cls"}:
                return False
            target = init
            target_scope = f"<class:{name}@{class_node.lineno}>"
            arg_offset = 1
        # 显式 caller 实参：把集合交进去时，只有被调函数可证明不改写/不转交
        # 未知才算只读。缺失/多出的绑定一律 fail closed。
        parameters = _parameter_names(target)
        ordered = [*target.args.posonlyargs, *target.args.args]
        has_varargs = target.args.vararg is not None or target.args.kwarg is not None
        for index, argument in enumerate(node.args):
            if not self._passes_alias(argument, model, scope):
                continue
            if isinstance(argument, ast.Starred) or has_varargs:
                return False
            position = index + arg_offset
            if position >= len(ordered):
                return False
            if self._param_may_mutate(
                target_scope, ordered[position].arg, depth + 1, target, model,
                self._expr_kind(argument, model, scope),
            ):
                return False
        for keyword in node.keywords:
            if keyword.arg is None or keyword.arg not in parameters:
                return False
            if arg_offset and keyword.arg in {"self", "cls"}:
                return False
            if self._passes_alias(keyword.value, model, scope) and self._param_may_mutate(
                target_scope, keyword.arg, depth + 1, target, model,
                self._expr_kind(keyword.value, model, scope),
            ):
                return False
        return True

    def _param_may_mutate(
        self, scope: str, pname: str, depth: int,
        function_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None,
        caller_model: _CohortAliasModel | None = None,
        argument_kinds: set[str] | None = None,
    ) -> bool:
        """被调函数体内是否可能改写该形参指向的集合对象（无法证明即 True）。"""
        if depth > 4:
            return True
        function = function_node or self.functions.get(scope)
        if function is None:
            return True
        nodes = self._nodes_of_function(function)
        model = self._cohort_alias_model(
            scope, pname, nodes=nodes,
            extra_roots=set(caller_model.names) if caller_model is not None else None,
        )
        # 把调用点实际实参角色绑到形参名：bound method 参数被调用/转发/返回时
        # 必须按原 cohort 能力处理，不能只看函数体内是否出现 model.bound 名字。
        if argument_kinds:
            if "bound" in argument_kinds:
                model.add_bound(pname)
            if "exact" in argument_kinds:
                model.add_exact(pname)
            if "container" in argument_kinds:
                model.add_container(pname)
        # 闭合引用：嵌套 def/lambda 捕获形参或别名名字时，无论是否立即调用都按
        # capability 逃逸处理（避免"无病 body 的闭包"绕过）。
        for nested in nodes:
            if not isinstance(nested, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if nested is function:
                continue
            captured = {
                item.id for item in ast.walk(nested)
                if isinstance(item, ast.Name) and item.id in model.names
            }
            if captured:
                return True
        for node in nodes:
            if self._declared_names(node) & model.names:
                return True
            # 返回别名/容器/绑定方法（或返回捕获别名的闭包）都会让调用方在
            # 函数体外继续持有原 cohort 能力；标量元素/真 copy 返回值不算。
            if (
                isinstance(node, ast.Return)
                and node.value is not None
                and self._expr_kind(node.value, model, scope)
            ):
                return True
            if isinstance(node, ast.AugAssign) and self._target_binds(node.target, model.names):
                return True
            if isinstance(node, ast.Delete) and any(
                self._target_binds(item, model.names) for item in node.targets
            ):
                return True
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, (ast.Subscript, ast.Attribute)) and self._target_binds(
                        target, model.names,
                    ):
                        # 包装对象 __init__ 里 self.attr = codes 只是保存引用，
                        # 不是改写 codes 本身；之后 self.attr 上的 mutation 仍由
                        # Call 分支（model.containers 含 self）捕获。
                        if (
                            isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id == "self"
                            and scope.startswith("<class:")
                        ):
                            continue
                        return True
            if isinstance(node, ast.Call):
                if self._call_mutates_alias(node, model, scope):
                    return True
                if self._call_passes_alias(node, model, scope) and not self._callee_readonly(
                    node, model, depth, scope,
                ):
                    return True
        return False

    def _nested_callables(self, scope: str) -> dict[str, ast.AST]:
        nested: dict[str, ast.AST] = {}
        for node in self._deep_nodes(scope):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                nested.setdefault(node.name, node)
        return nested

    def _capturing_callables(
        self, scope: str, model: _CohortAliasModel,
    ) -> set[str]:
        """Nested defs / assigned lambdas whose defaults or bodies capture the cohort."""
        callables: dict[str, ast.AST] = {}
        for node in self._deep_nodes(scope):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                callables.setdefault(node.name, node)
            elif (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Lambda)
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        callables.setdefault(target.id, node.value)
        return {
            name for name, node in callables.items()
            if any(
                isinstance(item, ast.Name) and item.id in model.names
                for item in ast.walk(node)
            )
        }

    def _loop_bindings(self, scope: str) -> dict[str, list[ast.expr]]:
        """scope 内（含嵌套）所有 for / 推导式目标名 → 对应可迭代对象表达式。"""
        bindings: dict[str, list[ast.expr]] = {}
        for node in self._deep_nodes(scope):
            if isinstance(node, (ast.For, ast.AsyncFor)):
                iterable: ast.expr = node.iter
                target = node.target
            elif isinstance(node, ast.comprehension):
                iterable = node.iter
                target = node.target
            else:
                continue
            for item in ast.walk(target):
                if isinstance(item, ast.Name):
                    bindings.setdefault(item.id, []).append(iterable)
        return bindings

    def _alias_preserving_binding(
        self, node: ast.AST, model: _CohortAliasModel, scope: str,
    ) -> bool:
        """创建别名/容器/绑定方法对象本身不算改写；真正的风险由之后的使用捕获。"""
        value: ast.expr | None = None
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            targets = [node.target]
            value = node.iter
        else:
            return False
        if value is None:
            return False
        if not self._expr_kind(value, model, scope):
            return False
        for target in targets:
            if isinstance(target, ast.Name):
                continue
            if isinstance(target, (ast.Tuple, ast.List)) and all(
                isinstance(item, ast.Name) for item in target.elts
            ):
                continue
            return False
        return True

    def _cohort_rebound(self, scope: str, name: str, after_line: int) -> bool:
        """after_line 之后该集合是否可能被重绑、改写或交给不可证明只读的可调用对象。

        覆盖：容器包装别名、成员下标/属性、成员迭代、绑定方法对象、经本地 helper
        返回的别名、index/subscript 赋值、item 删除、AugAssign、import/def/class/
        match/except/with-as 重绑、global/nonlocal 声明（含嵌套 def/class/lambda
        内部）、以及捕获该集合的嵌套函数被调用。
        """
        model = self._cohort_alias_model(scope, name)
        nested = self._nested_callables(scope)
        capturing = self._capturing_callables(scope, model)
        for node in self._deep_nodes(scope):
            if getattr(node, "lineno", 0) <= after_line:
                continue
            if self._declared_names(node) & model.names:
                return True
            if self._bound_names(node) & model.names and not self._alias_preserving_binding(
                node, model, scope,
            ):
                return True
            if isinstance(node, ast.Call):
                if self._call_mutates_alias(node, model, scope):
                    return True
                if self._call_passes_alias(node, model, scope) and not self._callee_readonly(
                    node, model, 0, scope,
                ):
                    return True
                if isinstance(node.func, ast.Name) and node.func.id in nested:
                    captured = nested[node.func.id]
                    if any(
                        isinstance(item, ast.Name) and item.id in model.names
                        for item in ast.walk(captured)
                    ):
                        return True
                if capturing and any(
                    isinstance(item, ast.Name) and item.id in capturing
                    for item in ast.walk(node)
                ):
                    # Forwarding a nested def/lambda that captured the cohort (for
                    # example via a default bound method) lets an unknown wrapper
                    # invoke or return it; fail closed regardless of call shape.
                    return True
        return False

    # -- task-249：SQL payload receiver 必须真是已验证 store/path 的连接 -------- #
    def _paths_expr_proven(
        self, expr: ast.expr | None, scope: str, depth: int = 0,
    ) -> bool:
        if expr is None or depth > 5:
            return False
        if isinstance(expr, ast.Call):
            return self.lock._is_path_source_call(expr)
        if isinstance(expr, ast.Name):
            if expr.id in self.valid_paths.get(scope, set()):
                return True
            if scope != "<module>" and expr.id in self.valid_paths.get("<module>", set()):
                return True
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            return bool(assignments) and all(
                self._paths_expr_proven(value, scope, depth + 1) for value in assignments
            )
        return False

    def _strict_store_status(
        self, expr: ast.expr, scope: str, depth: int = 0,
    ) -> tuple[bool, str]:
        """比旧 _store_status 严格：不因形参名/self.attr 自动信任。

        形参只有在全部 in-file 调用点都绑定到已验证 store/path（或已验证事务
        连接）时才算合法；没有 in-file caller 的 external 参数一律 unknown
        fail closed。self.attr 在 payload 只读证明中不接受自动信任。
        """
        if depth > 6:
            return False, "unsupported: store provenance depth exceeded"
        if isinstance(expr, ast.Name):
            name = expr.id
            bad = self.bad_stores.get(scope, set()) | self.bad_conns.get(scope, set())
            if name in bad:
                return False, f"{name} is not a validated store/transaction connection"
            if name in self.valid_stores.get(scope, set()):
                return True, f"validated store {name}"
            if self._is_parameter(name, scope):
                sites = self.call_sites.get(scope, [])
                if not sites:
                    return False, (
                        f"unsupported: parameter {name} of {scope} has no in-file caller "
                        "proving a validated store/path (external/unknown caller is not trusted)"
                    )
                for caller, site_call, bound in sites:
                    present, argument = bound.get(name, (False, None))
                    if not present or argument is None:
                        return False, (
                            f"unsupported: caller line {getattr(site_call, 'lineno', 0)} "
                            f"omits {scope}.{name}"
                        )
                    ok, detail = self._strict_store_status(argument, caller, depth + 1)
                    if not ok:
                        return False, (
                            f"caller line {getattr(site_call, 'lineno', 0)} argument for "
                            f"{scope}.{name} is not a validated store/path: {detail}"
                        )
                return True, f"parameter {name} proven from all in-file callers"
            assignments = self.local_assigns.get(scope, {}).get(name, [])
            if assignments:
                if all(
                    self._strict_store_status(value, scope, depth + 1)[0]
                    for value in assignments
                ):
                    return True, f"local {name} constructed from validated store/path"
                return False, f"local {name} is not constructed from validated store/path"
            return False, f"{name} is not a proven validated store"
        if isinstance(expr, ast.Call):
            is_store, paths_expr = self._store_constructor_paths(expr)
            if is_store and paths_expr is not None and self._paths_expr_proven(
                paths_expr, scope, depth,
            ):
                return True, f"store constructor with validated paths at line {getattr(expr, 'lineno', 0)}"
            return False, f"store expression call {ast.unparse(expr)} is not a proven validated store"
        if isinstance(expr, ast.Attribute):
            return False, (
                f"unsupported: attribute store {ast.unparse(expr)} is not payload-proven; "
                "only caller-bound validated stores or their transaction()/write_connection() "
                "connections are accepted"
            )
        return False, f"store expression {ast.unparse(expr)} is not proven validated"

    def _strict_tx_binding_at(
        self, call: ast.Call, receiver: str, scope: str, depth: int, *,
        allow_write: bool = False,
    ) -> tuple[bool, str]:
        current: ast.AST = call
        candidates: list[tuple[ast.With | ast.AsyncWith, ast.withitem]] = []
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                break
            if isinstance(parent, (ast.With, ast.AsyncWith)):
                in_body = any(
                    call is node
                    for statement in parent.body
                    for node in ast.walk(statement)
                )
                if in_body:
                    for item in parent.items:
                        optional = item.optional_vars
                        if isinstance(optional, ast.Name) and optional.id == receiver:
                            candidates.append((parent, item))
            current = parent
        for with_node, item in candidates:
            if self._rebound_in_with(with_node, receiver, call.lineno):
                continue
            context = item.context_expr
            if (
                isinstance(context, ast.Call)
                and isinstance(context.func, ast.Attribute)
                and (
                    context.func.attr == "transaction"
                    or (allow_write and context.func.attr == "write_connection")
                )
            ):
                ok, detail = self._strict_store_status(context.func.value, scope, depth + 1)
                if ok:
                    return True, f"{context.func.attr}()@{context.lineno}:{detail}"
                return False, (
                    f"{context.func.attr}()@{context.lineno} receiver is not a validated store: {detail}"
                )
            return False, (
                f"receiver {receiver} at line {call.lineno} is bound by non-transaction "
                f"context {ast.unparse(context)}@{getattr(context, 'lineno', 0)}"
            )
        return False, (
            f"receiver {receiver} is not yielded by a real transaction()/write_connection() "
            "of a validated store"
        )

    def _strict_connection_status(
        self, expr: ast.expr, scope: str, call: ast.Call | None = None,
        depth: int = 0, *, allow_write: bool = False,
    ) -> tuple[bool, str]:
        if depth > 6:
            return False, "unsupported: connection provenance depth exceeded"
        if isinstance(expr, ast.Name):
            name = expr.id
            bad = self.bad_stores.get(scope, set()) | self.bad_conns.get(scope, set())
            if name in bad:
                return False, f"{name} is not a validated store/transaction connection"
            if name in self.valid_stores.get(scope, set()):
                return True, f"validated store {name}"
            if self._is_parameter(name, scope):
                sites = self.call_sites.get(scope, [])
                if not sites:
                    return False, (
                        f"unsupported: parameter {name} of {scope} has no in-file caller "
                        "proving a validated store/path connection (external/unknown caller is not trusted)"
                    )
                for caller, site_call, bound in sites:
                    present, argument = bound.get(name, (False, None))
                    if not present or argument is None:
                        return False, (
                            f"unsupported: caller line {getattr(site_call, 'lineno', 0)} "
                            f"omits {scope}.{name}"
                        )
                    ok, detail = self._strict_connection_status(
                        argument, caller, site_call, depth + 1, allow_write=allow_write,
                    )
                    if not ok:
                        return False, (
                            f"caller line {getattr(site_call, 'lineno', 0)} argument for "
                            f"{scope}.{name} is not a proven connection: {detail}"
                        )
                return True, f"parameter {name} proven from all in-file callers"
            if call is not None:
                ok, detail = self._strict_tx_binding_at(
                    call, name, scope, depth, allow_write=allow_write,
                )
                if ok:
                    return True, detail
                return False, detail
            return False, f"{name} is not a proven validated store/transaction connection"
        if isinstance(expr, ast.Attribute):
            return False, (
                f"unsupported: receiver {ast.unparse(expr)} is not a payload-proven "
                "store/transaction connection (self/attribute receivers are not auto-trusted)"
            )
        if isinstance(expr, ast.Call):
            ok, detail = self._strict_store_status(expr, scope, depth)
            if ok:
                return True, detail
            return False, f"receiver call {ast.unparse(expr)} is not a proven connection: {detail}"
        return False, f"receiver {ast.unparse(expr)} is not a proven validated store/connection"

    @staticmethod
    def _cohort_argument_ok(expr: ast.expr) -> bool:
        """caller 侧实参只接受整体集合名字或有界字面量（拒绝切片/调用/三元）。"""
        if isinstance(expr, ast.Name):
            return True
        if isinstance(expr, (ast.List, ast.Tuple)):
            return (
                all(isinstance(item, ast.Constant) for item in expr.elts)
                and len(expr.elts) <= 4096
            )
        return False

    def _cohort_sources(
        self, expr: ast.expr | None, scope: str, depth: int = 0,
    ) -> list[tuple[str, ast.Call | None, ast.expr]] | None:
        """把 helper 侧 cohort 表达式解析到 caller 侧实参；无法证明返回 None。"""
        if expr is None or depth > 6:
            return None
        if isinstance(expr, ast.Name):
            function = self.functions.get(scope)
            if function is not None and expr.id in _parameter_names(function):
                sites = self.call_sites.get(scope, [])
                if not sites:
                    return None
                resolved: list[tuple[str, ast.Call | None, ast.expr]] = []
                for caller, site, bound in sites:
                    present, argument = bound.get(expr.id, (False, None))
                    if not present or argument is None:
                        return None
                    if not self._cohort_argument_ok(argument):
                        # 调用点直接传未遮蔽的 list()/tuple()/sorted() 真 copy：
                        # 归一化到其源表达式再比对；shadow 或未知动态工厂一律拒绝。
                        if not (
                            isinstance(argument, ast.Call)
                            and isinstance(argument.func, ast.Name)
                            and argument.func.id in {"list", "tuple", "sorted"}
                            and len(argument.args) == 1
                            and not argument.keywords
                            and self._shadowed_builtin_kind(argument.func.id, caller)[0] is None
                        ):
                            return None
                        deeper = self._cohort_sources(argument, caller, depth + 1)
                        if deeper is None:
                            return None
                        # 保持调用点行号：copy 参数在 helper 调用点求值，不能用
                        # helper 定义处（artifact_call）的行号误判备份后重绑定。
                        resolved.extend(
                            (source_scope, site if source_site is None else source_site, source_arg)
                            for source_scope, source_site, source_arg in deeper
                        )
                        continue
                    caller_function = self.functions.get(caller)
                    if (
                        isinstance(argument, ast.Name)
                        and caller_function is not None
                        and argument.id in _parameter_names(caller_function)
                    ):
                        deeper = self._cohort_sources(argument, caller, depth + 1)
                        if deeper is None:
                            return None
                        resolved.extend(deeper)
                        continue
                    resolved.append((caller, site, argument))
                return resolved or None
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if (
                len(assignments) == 1
                and isinstance(assignments[0], ast.Name)
                and not self._cohort_rebound(scope, expr.id, getattr(assignments[0], "lineno", 0))
            ):
                deeper = self._cohort_sources(assignments[0], scope, depth + 1)
                if deeper is not None:
                    return deeper
            # 同作用域本地名本身就是可比对的实参表达式（稳定性由 _cohort_aligned
            # 的重绑定检查负责）；未绑定/未知全局名不证明。
            bound_names = set(self.local_assigns.get(scope, {})) | set(
                self.local_assigns.get("<module>", {})
            )
            if expr.id in bound_names:
                return [(scope, None, expr)]
            return None
        if isinstance(expr, (ast.ListComp, ast.GeneratorExp)):
            if len(expr.generators) != 1:
                return None
            generator = expr.generators[0]
            if generator.ifs or not isinstance(generator.target, ast.Name):
                return None
            if not (isinstance(expr.elt, ast.Name) and expr.elt.id == generator.target.id):
                return None
            return self._cohort_sources(generator.iter, scope, depth + 1)
        if isinstance(expr, ast.Call):
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id in {"list", "tuple", "sorted"}
                and len(expr.args) == 1
                and not expr.keywords
            ):
                # 内建 copy 工厂必须未被 module/local def/import/assign/param 遮蔽；
                # shadowed sorted/list 可返回子集/扩集，绝不回退到其源实参。
                if self._shadowed_builtin_kind(expr.func.id, scope)[0] is not None:
                    return None
                return self._cohort_sources(expr.args[0], scope, depth + 1)
            return None
        if isinstance(expr, (ast.List, ast.Tuple)) and self._cohort_argument_ok(expr):
            return [(scope, None, expr)]
        return None

    def _payload_arguments(self, call: ast.Call) -> list[ast.expr]:
        return [*call.args[1:], *[
            keyword.value for keyword in call.keywords
            if keyword.arg in {"parameters", "params", "args"}
        ]]

    def _payload_param_exprs(self, call: ast.Call, function_name: str) -> list[ast.expr]:
        """把 SQL 绑定参数展开成与 ? 位置对应的表达式列表。

        只有单个 list/tuple 参数且元素数与 SQL 占位符一致时才展开（典型
        conn.execute(sql, [multiplier, stock_code])）；否则保留原表达式（如
        list(sort_codes) / 列表推导 / 单个字面 tuple），交由 _cohort_sources
        解析，不凭参数个数猜 cohort。
        """
        payload = self._payload_arguments(call)
        if len(payload) != 1:
            return payload
        item = payload[0]
        if not isinstance(item, (ast.List, ast.Tuple)):
            return payload
        sql = self._write_sql_text(call, function_name)
        placeholders = len(re.findall(r"\?|\{\d+\}", sql))
        if len(item.elts) == placeholders and placeholders > 0:
            if all(isinstance(element, ast.Constant) for element in item.elts):
                return [item]
            return list(item.elts)
        return payload

    def _cohort_sql_parameter_indices(
        self, call: ast.Call, function_name: str, param_count: int,
    ) -> set[int] | None:
        """按 bounded UPDATE/CTE 语句证明选出真正受有限 stock_code 谓词约束的参数位。

        OR/UNION/JOIN/常量真值/非有限 CTE/投影或 join key 不匹配一律返回 None
        （调用方按 unsupported fail closed）；SET 标量位与其它占位符不计入 cohort。
        """
        sql = self._write_sql_text(call, function_name)
        if not sql:
            return None
        problem, selected, _is_cte = _bounded_cohort_write_sql(sql)
        if problem is not None or not selected:
            return None
        if any(index >= param_count for index in selected):
            return None
        return selected

    def _cte_update_problem(self, sql: str) -> str | None:
        """Bounded WITH/CTE + UPDATE ... FROM cohort proof.

        真实 rows 形状：
          WITH w AS (... FROM price_daily_raw WHERE stock_code IN ({0})
                     ... GROUP BY p.stock_code)
          UPDATE indicator_snapshot AS s SET avg_volume = w.avg_v
          FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL
        只接受：真实 indicator_snapshot 目标、唯一 FROM 且恰好使用某个已定义 CTE、
        该 CTE 投影含 stock_code 且其查询链存在顶层 AND 的有限参数谓词、外层 WHERE
        为顶层 AND 且含目标/来源 stock_code 等价 join。OR/UNION/JOIN/多来源/常量
        真值/重复 CTE/缺失投影一律 unsupported，绝不靠字符串存在性放行。
        """
        if not sql:
            return None
        problem, _selected, is_cte = _bounded_cohort_write_sql(sql)
        if is_cte:
            return problem
        if problem is not None and re.search(r"\bWITH\b", sql, re.I):
            return problem
        return None

    def _write_cohort_sources(
        self, call: ast.Call, function_name: str,
    ) -> list[tuple[str, ast.Call | None, ast.expr]] | None:
        params = self._payload_param_exprs(call, function_name)
        if not params:
            return None
        sql = self._write_sql_text(call, function_name)
        cte_problem = self._cte_update_problem(sql)
        if cte_problem is not None:
            return None
        selected_indices = self._cohort_sql_parameter_indices(
            call, function_name, len(params),
        )
        # 不再把全部实参（SET 的 scalar / period / 未知表达式）当 stock_code
        # cohort；无法从 literal SQL / f-string 槽位定位 stock_code/IN 参数位置
        # 时，包括 WITH/CTE 在内一律 unsupported（fail closed）。
        if selected_indices is None:
            return None
        selected = [params[index] for index in sorted(selected_indices)]
        if not selected:
            return None
        # 循环来源只按「具体 SQL 参数位」绑定：写入实参中出现的循环变量若位于
        # SET 标量位（如 multiplier/factor/period）不纳入 cohort；位于
        # stock_code/IN 谓词位的每个 code 来源（含第二、第三个 IN 参数）全部纳入。
        loop_bindings = self._loop_bindings(function_name)
        selected_names = {
            item.id for argument in selected for item in ast.walk(argument)
            if isinstance(item, ast.Name)
        }
        enclosing_by_name: dict[str, list[ast.expr]] = {}
        node: ast.AST | None = call
        while node is not None:
            parent = self.parents.get(id(node))
            if parent is None:
                break
            if isinstance(parent, (ast.For, ast.AsyncFor)):
                target_names = {
                    item.id for item in ast.walk(parent.target) if isinstance(item, ast.Name)
                }
                for name in target_names & selected_names:
                    enclosing_by_name.setdefault(name, []).append(parent.iter)
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                break
            node = parent
        resolved: list[tuple[str, ast.Call | None, ast.expr]] = []
        for argument in selected:
            if isinstance(argument, ast.Name) and argument.id in enclosing_by_name:
                for iterable in enclosing_by_name[argument.id]:
                    sources = self._cohort_sources(iterable, function_name)
                    if sources is None:
                        return None
                    resolved.extend(sources)
                continue
            if isinstance(argument, ast.Name) and argument.id in loop_bindings:
                for iterable in loop_bindings[argument.id]:
                    sources = self._cohort_sources(iterable, function_name)
                    if sources is None:
                        return None
                    resolved.extend(sources)
                continue
            sources = self._cohort_sources(argument, function_name)
            if sources is None:
                return None
            resolved.extend(sources)
        return resolved or None

    def _copy_cohort_sources(
        self, artifact_call: ast.Call, artifact_scope: str,
    ) -> list[tuple[str, ast.Call | None, ast.expr]] | None:
        params = self._payload_arguments(artifact_call)
        if not params:
            return None
        resolved: list[tuple[str, ast.Call | None, ast.expr]] = []
        for argument in params:
            sources = self._cohort_sources(argument, artifact_scope)
            if sources is None:
                return None
            resolved.extend(sources)
        return resolved or None

    def _cohort_aligned(
        self, call: ast.Call, function_name: str,
        artifact_call: ast.Call, artifact_scope: str,
    ) -> tuple[bool, str]:
        write_sources = self._write_cohort_sources(call, function_name)
        if not write_sources:
            return False, (
                "write cohort is not provable from real call-site arguments "
                "(unsupported: fail closed; SQL stock_code/IN predicate or CTE join "
                "cohort is unproven)"
            )
        artifact_sources = self._copy_cohort_sources(artifact_call, artifact_scope)
        if not artifact_sources:
            return False, (
                "backup cohort is not provable from real call-site arguments "
                "(unsupported: fail closed; shadowed/dynamic copy factory or unknown "
                "backup argument is not a cohort proof)"
            )
        # all-pair：写入侧**每一个**来源都必须由一个备份实参承担；任一来源缺备份
        # （例如 IN (?, ?) 的第二个 cohort）即拒绝，不能靠任一交集放行。
        for write_scope, write_site, write_arg in write_sources:
            write_text = ast.unparse(write_arg)
            covered = False
            for art_scope, art_site, art_arg in artifact_sources:
                if art_scope != write_scope or ast.unparse(art_arg) != write_text:
                    continue
                art_line = art_site.lineno if art_site is not None else artifact_call.lineno
                write_line = write_site.lineno if write_site is not None else call.lineno
                if art_line >= write_line:
                    continue
                if isinstance(write_arg, ast.Name) and self._cohort_rebound(
                    write_scope, write_arg.id, art_line,
                ):
                    continue
                covered = True
                break
            if not covered:
                return False, (
                    "write cohort source "
                    f"{write_text!r} in {write_scope} is not carried by any proven backup "
                    "cohort (all-pair: subset / alias mutation / unproven extra source "
                    "is unsupported)"
                )
        return True, ""

    def _sources_carried_by(
        self, write_sources, candidate_sources, call: ast.Call, artifact_call: ast.Call,
    ) -> tuple[bool, str]:
        """all-pair: every writer cohort source must be carried by candidate_sources."""
        for write_scope, write_site, write_arg in write_sources:
            write_text = ast.unparse(write_arg)
            covered = False
            for cand_scope, cand_site, cand_arg in candidate_sources:
                if cand_scope != write_scope or ast.unparse(cand_arg) != write_text:
                    continue
                cand_line = cand_site.lineno if cand_site is not None else artifact_call.lineno
                write_line = write_site.lineno if write_site is not None else call.lineno
                if cand_line >= write_line:
                    continue
                if isinstance(write_arg, ast.Name) and self._cohort_rebound(
                    write_scope, write_arg.id, cand_line,
                ):
                    continue
                covered = True
                break
            if not covered:
                return False, (
                    f"source {write_text!r} in {write_scope} is not carried by a proven "
                    "bounded argument before the write (all-pair: subset/alias mutation/"
                    "unproven extra source is unsupported)"
                )
        return True, ""

    def _placeholder_iter_expr(
        self, value: ast.expr, scope: str, depth: int = 0,
    ) -> ast.expr | None:
        """The collection expression a verified '?'-placeholder join iterates over."""
        if depth > 3 or not isinstance(value, ast.Call):
            return None
        func = value.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "join"
            and isinstance(func.value, ast.Constant)
            and isinstance(func.value.value, str)
            and "," in func.value.value
            and len(value.args) == 1
            and not value.keywords
        ):
            return None
        argument = value.args[0]
        if not isinstance(argument, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
            return None
        if len(argument.generators) != 1 or argument.generators[0].ifs:
            return None
        if not (
            isinstance(argument.elt, ast.Constant) and argument.elt.value == "?"
        ):
            return None
        return argument.generators[0].iter

    def _placeholder_source_sources(
        self, formatted: ast.expr, scope: str, artifact_call: ast.Call,
    ) -> list[tuple[str, ast.Call | None, ast.expr]] | None:
        """Resolve a COPY source '?'-slot factory to the caller cohort it consumes."""
        iter_expr: ast.expr | None = None
        if isinstance(formatted, ast.Name):
            candidates: list[tuple[int, ast.expr]] = []
            for statement in self._scope_statements(scope):
                if isinstance(statement, ast.Assign):
                    targets = list(statement.targets)
                elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                    targets = [statement.target]
                else:
                    continue
                if any(
                    isinstance(target, ast.Name) and target.id == formatted.id
                    for target in targets
                ):
                    candidates.append((statement.lineno, statement.value))
            before = [
                item for item in candidates if item[0] < artifact_call.lineno
            ]
            if not before:
                return None
            _line, value = max(before, key=lambda item: item[0])
            if not self._is_placeholder_join(value, scope):
                return None
            iter_expr = self._placeholder_iter_expr(value, scope)
        elif self._is_placeholder_join(formatted, scope):
            iter_expr = self._placeholder_iter_expr(formatted, scope)
        if iter_expr is None:
            return None
        return self._cohort_sources(iter_expr, scope)

    def _copy_predicate_aligned(
        self, call: ast.Call, function_name: str, facts: dict[str, object],
        copy_meta: dict[str, object], artifact_call: ast.Call, artifact_scope: str,
    ) -> tuple[bool, str]:
        """Prove the COPY predicate consumes exactly the writer's finite cohort."""
        write_sources = self._write_cohort_sources(call, function_name)
        if not write_sources:
            return False, (
                "write cohort is not provable from real call-site arguments "
                "(SQL stock_code/IN predicate or CTE join cohort is unproven)"
            )
        artifact_sources = self._copy_cohort_sources(artifact_call, artifact_scope)
        if not artifact_sources:
            return False, (
                "backup payload cohort is not provable from real call-site arguments"
            )
        ok, reason = self._sources_carried_by(
            write_sources, artifact_sources, call, artifact_call,
        )
        if not ok:
            return False, "backup payload does not consume the writer cohort: " + reason
        literal_codes = facts.get("literal_codes")
        if literal_codes is not None:
            writer_codes: set[str] = set()
            for _scope, _site, argument in write_sources:
                if not (
                    isinstance(argument, (ast.List, ast.Tuple))
                    and argument.elts
                    and all(
                        isinstance(element, ast.Constant)
                        and isinstance(element.value, str)
                        and re.fullmatch(r"[0-9]{6}", element.value)
                        for element in argument.elts
                    )
                ):
                    return False, (
                        "COPY uses a constant stock_code code set, but the writer cohort "
                        "is not an equal literal code set (unsupported: no free fallback)"
                    )
                writer_codes.update(element.value for element in argument.elts)
            if writer_codes != literal_codes:
                return False, (
                    f"COPY constant code set {sorted(literal_codes)!r} is not equal to "
                    f"the writer literal cohort {sorted(writer_codes)!r}"
                )
            return True, ""
        placeholder_indices = list(copy_meta.get("placeholder_indices") or [])
        finite = set(facts.get("finite") or set())
        if placeholder_indices:
            if len(placeholder_indices) != len(finite):
                return False, (
                    "COPY mixes symbolic {slots} placeholders with raw placeholders; "
                    "only verified '?' factories consuming one cohort are proven"
                )
            formats = list(copy_meta.get("formats") or [])
            slot_sources: list[tuple[str, ast.Call | None, ast.expr]] = []
            for index in placeholder_indices:
                if not isinstance(index, int) or index >= len(formats):
                    return False, "COPY placeholder index is not resolved to a source expression"
                formatted = formats[index]
                sources = self._placeholder_source_sources(
                    formatted, artifact_scope, artifact_call,
                )
                if not sources:
                    return False, (
                        f"COPY placeholder source {ast.unparse(formatted)!r} is not a "
                        "proven bounded '?' factory over one cohort collection"
                    )
                slot_sources.extend(sources)
            ok, reason = self._sources_carried_by(
                write_sources, slot_sources, call, artifact_call,
            )
            if not ok:
                return False, (
                    "COPY {slots} placeholder collection does not consume the writer "
                    "cohort: " + reason
                )
            return True, ""
        if len(finite) != 1:
            return False, (
                "COPY predicate has multiple raw placeholders not tied to one verified "
                "'?' factory over the cohort"
            )
        payload = self._payload_arguments(artifact_call)
        if len(payload) != 1:
            return False, "COPY raw placeholder requires exactly one payload argument expression"
        return True, ""

    def _write_sql_text(self, call: ast.Call, function_name: str) -> str:
        sql_expr = call.args[0] if call.args else next(
            (keyword.value for keyword in call.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS), None,
        )
        if sql_expr is None:
            return ""
        resolved = self._sql_text_and_formats(sql_expr, function_name)
        if resolved is not None:
            return resolved[0]
        return ""


    # -- task-260: runtime primary-key backup coverage guards -------------- #
    #: Tables whose UPDATE is proven by the canonical runtime guard
    #: _maintenance_safety.require_update_backup_coverage.  Key tuples are the
    #: literal facts of _UPDATE_BACKUP_TABLES; any mismatch fails closed.
    _PK_TABLES: dict[str, tuple[str, ...]] = {
        "price_daily_raw": ("stock_code", "trade_date"),
        "price_daily_qfq": ("stock_code", "trade_date"),
        "indicator_snapshot": ("stock_code", "report_date"),
    }
    _PK_GUARD_ARGS: tuple[str, ...] = (
        "conn", "table", "update_sql", "params", "primary_key",
        "backup_path", "backup_dir", "paths",
    )

    def _pk_guard_calls(self):
        guards = []
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            if self.context_bindings.call_target(node.func) != (
                "require_update_backup_coverage", "",
            ):
                continue
            scope = self._enclosing_scope(node)
            if scope not in self.functions:
                continue
            bound = _bind_call_args(node, list(self._PK_GUARD_ARGS), {})
            args: dict[str, ast.expr] = {}
            for name in self._PK_GUARD_ARGS:
                present, value = bound.get(name, (False, None))
                if not present or value is None:
                    break
                args[name] = value
            else:
                guards.append({"call": node, "scope": scope, "args": args})
        return guards

    def _pk_return_statements(self, function):
        returns = []
        stack = list(function.body)
        while stack:
            node = stack.pop(0)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(node, ast.Return):
                returns.append(node)
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    stack.append(child)
        return returns

    def _pk_table_values(self, expr, scope, depth=0, seen=frozenset()):
        if expr is None or depth > 6:
            return set()
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value}
        if (
            isinstance(expr, (ast.Tuple, ast.List))
            and expr.elts
            and all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in expr.elts)
        ):
            return {item.value for item in expr.elts}
        if isinstance(expr, ast.Attribute) and expr.attr == "table":
            # x100 plan.table / TablePlan(table=...): resolve the literal table
            # universe constructed in this module (build_plan -> build_table_plan).
            result = set()
            for node in ast.walk(self.tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "TablePlan"
                ):
                    owner = self._enclosing_scope(node)
                    for keyword in node.keywords:
                        if keyword.arg == "table":
                            result |= self._pk_table_values(keyword.value, owner, depth + 1, seen)
                    if node.args:
                        result |= self._pk_table_values(node.args[0], owner, depth + 1, seen)
            return result
        if isinstance(expr, ast.IfExp):
            return (
                self._pk_table_values(expr.body, scope, depth + 1, seen)
                | self._pk_table_values(expr.orelse, scope, depth + 1, seen)
            )
        if isinstance(expr, ast.Name):
            current = expr
            while True:
                parent = self.parents.get(id(current))
                if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    break
                if isinstance(parent, (ast.For, ast.AsyncFor)) and any(
                    isinstance(item, ast.Name) and item.id == expr.id
                    for item in ast.walk(parent.target)
                ):
                    return self._pk_table_values(parent.iter, scope, depth + 1, seen | {expr.id})
                if isinstance(parent, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                    for generator in parent.generators:
                        if any(
                            isinstance(item, ast.Name) and item.id == expr.id
                            for item in ast.walk(generator.target)
                        ):
                            return self._pk_table_values(
                                generator.iter, scope, depth + 1, seen | {expr.id},
                            )
                current = parent
            if expr.id in seen:
                return set()
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if assignments:
                result = set()
                for value in assignments:
                    result |= self._pk_table_values(value, scope, depth + 1, seen | {expr.id})
                return result
            constant = self.consts.get(expr.id)
            if isinstance(constant, str):
                return {constant}
            if isinstance(constant, (list, tuple, set, frozenset)):
                values = {item for item in constant if isinstance(item, str)}
                if values and len(values) == len(constant):
                    return values
            if self._is_parameter(expr.id, scope):
                sites = self.call_sites.get(scope, [])
                if not sites:
                    return set()
                result = set()
                for caller, _site, bound in sites:
                    present, argument = bound.get(expr.id, (False, None))
                    if not present or argument is None:
                        return set()
                    result |= self._pk_table_values(argument, caller, depth + 1, seen | {expr.id})
                return result
            return set()
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            function = self.functions.get(expr.func.id)
            if function is not None:
                returns = self._pk_return_statements(function)
                if returns and all(
                    isinstance(item.value, ast.Constant) and isinstance(item.value.value, str)
                    for item in returns
                ):
                    return {item.value.value for item in returns}
            return set()
        return set()

    def _pk_leaf_values(self, expr, scope, depth=0, seen=frozenset()):
        if expr is None or depth > 6:
            return set()
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value}
        if isinstance(expr, ast.Name):
            if expr.id in seen:
                return set()
            constant = self.consts.get(expr.id)
            if isinstance(constant, str):
                return {constant}
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if assignments:
                result = set()
                for value in assignments:
                    result |= self._pk_leaf_values(value, scope, depth + 1, seen | {expr.id})
                return result
            return self._pk_table_values(expr, scope, depth + 1, seen)
        if isinstance(expr, ast.JoinedStr):
            parts: list[set[str]] = []
            for value in expr.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append({value.value})
                    continue
                if isinstance(value, ast.FormattedValue):
                    values = (
                        self._pk_leaf_values(value.value, scope, depth + 1, seen)
                        | self._pk_table_values(value.value, scope, depth + 1, seen)
                    )
                    if not values:
                        return set()
                    parts.append(values)
                    continue
                return set()
            result = {""}
            for part in parts:
                result = {prefix + item for prefix in result for item in part}
            return result
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = self._pk_leaf_values(expr.left, scope, depth + 1, seen)
            right = self._pk_leaf_values(expr.right, scope, depth + 1, seen)
            return {a + b for a in left for b in right}
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            function = self.functions.get(expr.func.id)
            if function is not None:
                results: set[str] = set()
                for item in self._pk_return_statements(function):
                    if item.value is not None:
                        results |= self._pk_leaf_values(item.value, function.name, depth + 1, seen)
                if results:
                    return results
            return self._pk_table_values(expr, scope, depth + 1, seen)
        return set()

    def _pk_is_local_dir_factory(self, call, depth=0):
        if depth > 2 or not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
            return False
        function = self.functions.get(call.func.id)
        if function is None:
            return False
        shared = self._shared_resolver_names()
        for item in self._pk_return_statements(function):
            if item.value is None:
                continue
            if isinstance(item.value, ast.Call):
                if self._is_shared_resolver_call(item.value, shared):
                    return True
                if self._pk_is_local_dir_factory(item.value, depth + 1):
                    return True
        return False

    def _pk_dest_dir_token(self, expr, scope, depth=0):
        if expr is None or depth > 10:
            return set()
        if isinstance(expr, ast.Name):
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if assignments:
                result = set()
                for value in assignments:
                    if isinstance(value, ast.Call) and (
                        self._is_shared_resolver_call(value, self._shared_resolver_names())
                        or self._pk_is_local_dir_factory(value)
                    ):
                        result.add(expr.id)
                    else:
                        result |= self._pk_dest_dir_token(value, scope, depth + 1)
                return result
            if self._is_parameter(expr.id, scope):
                result = set()
                for caller, _site, bound in self.call_sites.get(scope, []):
                    present, argument = bound.get(expr.id, (False, None))
                    if not present or argument is None:
                        return set()
                    result |= self._pk_dest_dir_token(argument, caller, depth + 1)
                return result
            return set()
        if isinstance(expr, ast.Call):
            callee = _call_name(expr.func, self.aliases).split(".")[-1]
            if callee in {"str", "Path", "_sql_literal", "_quote", "_path_literal", "quote", "fspath"}:
                result = set()
                for argument in [*expr.args, *(keyword.value for keyword in expr.keywords)]:
                    result |= self._pk_dest_dir_token(argument, scope, depth + 1)
                return result
            if isinstance(expr.func, ast.Attribute) and expr.func.attr in {"replace", "resolve", "as_posix", "absolute"}:
                return self._pk_dest_dir_token(expr.func.value, scope, depth + 1)
            if isinstance(expr.func, ast.Name) and expr.func.id in self.functions:
                function = self.functions[expr.func.id]
                names, defaults = _signature(function)
                bound = _bind_call_args(expr, names, defaults)
                result = set()
                for _param, (present, argument) in bound.items():
                    if present and argument is not None:
                        result |= self._pk_dest_dir_token(argument, scope, depth + 1)
                return result
            return set()
        if isinstance(expr, ast.BinOp):
            return self._pk_dest_dir_token(expr.left, scope, depth + 1)
        if isinstance(expr, ast.Attribute):
            return self._pk_dest_dir_token(expr.value, scope, depth + 1)
        if isinstance(expr, ast.IfExp):
            return (
                self._pk_dest_dir_token(expr.body, scope, depth + 1)
                | self._pk_dest_dir_token(expr.orelse, scope, depth + 1)
            )
        return set()

    def _pk_shared_dir(self, expr, scope):
        ok, bad = self._destination_facts(expr, scope, self._shared_resolver_names())
        return ok and bad is None

    def _pk_paths_proven(self, expr, scope, depth=0):
        if expr is None or depth > 6:
            return False
        if self._paths_expr_proven(expr, scope):
            return True
        if isinstance(expr, ast.Name):
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if assignments:
                return all(
                    self._pk_paths_proven(value, scope, depth + 1)
                    for value in assignments
                )
            if self._is_parameter(expr.id, scope):
                sites = self.call_sites.get(scope, [])
                if not sites:
                    return False
                for caller, _site, bound in sites:
                    present, argument = bound.get(expr.id, (False, None))
                    if not present or argument is None:
                        return False
                    if not self._pk_paths_proven(argument, caller, depth + 1):
                        return False
                return True
        return False

    def _pk_assigned_names_between(self, scope, start_line, end_line, names):
        function = self.functions.get(scope)
        if function is None or not names:
            return set()
        changed: set[str] = set()
        stack = list(function.body)
        while stack:
            node = stack.pop()
            lineno = getattr(node, "lineno", 0)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in names:
                    changed.add(node.name)
                continue
            if start_line < lineno <= end_line:
                targets: list[ast.expr] = []
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For)):
                    targets = [node.target]
                elif isinstance(node, ast.With):
                    targets = [
                        item.optional_vars for item in node.items
                        if item.optional_vars is not None
                    ]
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    targets = [
                        ast.Name(id=item.asname or item.name.split(".")[0])
                        for item in node.names
                    ]
                for target in targets:
                    for child in ast.walk(target):
                        if isinstance(child, ast.Name) and child.id in names:
                            changed.add(child.id)
            stack.extend(ast.iter_child_nodes(node))
        return changed

    def _pk_expr_aliases_value(self, value, aliases):
        if isinstance(value, ast.Name):
            return value.id in aliases
        if isinstance(value, (ast.Attribute, ast.Subscript)):
            return bool(
                {node.id for node in ast.walk(value.value) if isinstance(node, ast.Name)} & aliases
            )
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            return any(self._pk_expr_aliases_value(item, aliases) for item in value.elts)
        if isinstance(value, ast.IfExp):
            return (
                self._pk_expr_aliases_value(value.body, aliases)
                or self._pk_expr_aliases_value(value.orelse, aliases)
            )
        if isinstance(value, ast.BoolOp):
            return any(self._pk_expr_aliases_value(item, aliases) for item in value.values)
        return False

    def _pk_mutable_aliases(self, scope, names):
        """Aliases/bound-mutators of guard params inside the writer scope."""
        aliases = set(names)
        bound_mutators: set[str] = set()
        mutating = self._COHORT_MUTATING_METHODS
        for _ in range(8):
            changed = False
            for node in self._pk_function_nodes(scope):
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                    value = node.value
                elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
                    targets = [node.target]
                    value = node.value
                else:
                    continue
                if value is None:
                    continue
                value_names = {
                    item.id for item in ast.walk(value) if isinstance(item, ast.Name)
                }
                if (
                    isinstance(value, ast.Attribute)
                    and value.attr in mutating
                    and value_names & aliases
                ):
                    for target in targets:
                        for item in ast.walk(target):
                            if isinstance(item, ast.Name) and item.id not in bound_mutators:
                                bound_mutators.add(item.id)
                                changed = True
                if self._pk_expr_aliases_value(value, aliases):
                    for target in targets:
                        for item in ast.walk(target):
                            if isinstance(item, ast.Name) and item.id not in aliases:
                                aliases.add(item.id)
                                changed = True
            if not changed:
                break
        return aliases, bound_mutators

    def _pk_module_lambda_names(self):
        """Module-level assigned lambdas/aliases that can mutate a passed cohort."""
        def module_statements(nodes):
            for node in nodes:
                yield node
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.stmt):
                        yield from module_statements([child])

        entries: list[tuple[list[ast.expr], ast.expr]] = []
        for node in module_statements(self.tree.body):
            if isinstance(node, ast.Assign):
                entries.append((list(node.targets), node.value))
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                entries.append(([node.target], node.value))
        lambdas: set[str] = set()
        for targets, value in entries:
            if isinstance(value, ast.Lambda):
                for target in targets:
                    lambdas.update(_coverage_target_names(target))
        for _ in range(4):
            changed = False
            for targets, value in entries:
                if isinstance(value, ast.Name) and value.id in lambdas:
                    for target in targets:
                        for name in _coverage_target_names(target):
                            if name not in lambdas:
                                lambdas.add(name)
                                changed = True
            if not changed:
                break
        return lambdas

    def _pk_nested_mutator_names(self, scope, aliases, names):
        """Nested local defs that can mutate the guarded cohort (task-270 C4)."""
        function = self.functions.get(scope)
        if function is None:
            return set()
        watched = set(aliases) | set(names)
        nested = [
            (node.name, node) for node in ast.walk(function)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not function
        ]
        lambdas = [
            (assignment.targets[0].id, assignment.value)
            for assignment in ast.walk(function)
            if isinstance(assignment, ast.Assign)
            and len(assignment.targets) == 1
            and isinstance(assignment.targets[0], ast.Name)
            and isinstance(assignment.value, ast.Lambda)
        ]
        nested_items = nested + lambdas
        nested_names = {name for name, _node in nested_items}
        mutating: set[str] = set()

        def body_mutates(node):
            params = {
                argument.arg for argument in [
                    *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                ]
            }
            local = set(watched) | params
            for _ in range(4):
                changed = False
                for item in ast.walk(node):
                    if isinstance(item, ast.Assign):
                        targets = list(item.targets)
                        value = item.value
                    elif isinstance(item, (ast.AnnAssign, ast.NamedExpr)):
                        targets = [item.target]
                        value = item.value
                    else:
                        continue
                    if value is None:
                        continue
                    if any(
                        isinstance(name, ast.Name) and name.id in local
                        for name in ast.walk(value)
                    ):
                        for target in targets:
                            for name in ast.walk(target):
                                if isinstance(name, ast.Name) and name.id not in local:
                                    local.add(name.id)
                                    changed = True
                if not changed:
                    break
            for item in ast.walk(node):
                if isinstance(item, ast.Call):
                    func = item.func
                    if isinstance(func, ast.Attribute) and func.attr in self._COHORT_MUTATING_METHODS:
                        receiver = {
                            name.id for name in ast.walk(func.value)
                            if isinstance(name, ast.Name)
                        }
                        if receiver & local:
                            return True
                    elif isinstance(func, ast.Name) and func.id in mutating:
                        return True
                    elif isinstance(func, ast.Name) and func.id in nested_names:
                        continue
                if isinstance(item, ast.AugAssign) and {
                    name.id for name in ast.walk(item.target)
                    if isinstance(name, ast.Name)
                } & local:
                    return True
                if isinstance(item, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                    targets = list(item.targets) if isinstance(item, ast.Assign) else [item.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            if target.id in params or target.id in watched:
                                return True
                        elif {
                            name.id for name in ast.walk(target)
                            if isinstance(name, ast.Name)
                        } & local:
                            return True
                if isinstance(item, ast.Delete) and {
                    name.id for name in ast.walk(item)
                    if isinstance(name, ast.Name)
                } & local:
                    return True
            return False

        changed = True
        while changed:
            changed = False
            for name, node in nested_items:
                if name in mutating:
                    continue
                if body_mutates(node):
                    mutating.add(name)
                    changed = True
        return mutating

    def _pk_names_mutated_between(self, scope, start_line, end_line, names, *, exclude=()):
        """Detect rebinding and in-place mutation (pop/insert/clear/extend/subscript/alias)."""
        function = self.functions.get(scope)
        if function is None or not names:
            return set()
        aliases, bound_mutators = self._pk_mutable_aliases(scope, names)
        nested_mutators = self._pk_nested_mutator_names(scope, aliases, names)
        module_lambdas = self._pk_module_lambda_names()
        mutating = self._COHORT_MUTATING_METHODS
        excluded_ids: set[int] = set()
        for root in exclude:
            if root is not None:
                excluded_ids.update(id(node) for node in ast.walk(root))
        changed: set[str] = set()
        for node in self._pk_function_nodes(scope):
            if id(node) in excluded_ids:
                continue
            lineno = getattr(node, "lineno", 0)
            if not (start_line < lineno <= end_line):
                continue
            if isinstance(node, ast.Name) and node.id in nested_mutators:
                changed |= aliases & names or {node.id}
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in aliases or node.name in nested_mutators:
                    changed |= aliases & names or {node.name}
                continue
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(
                node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor),
            ):
                targets = [node.target]
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                targets = [
                    item.optional_vars for item in node.items
                    if item.optional_vars is not None
                ]
            elif isinstance(node, ast.Delete):
                targets = list(node.targets)
            for target in targets:
                target_names = {
                    item.id for item in ast.walk(target) if isinstance(item, ast.Name)
                }
                if isinstance(node, ast.AugAssign):
                    hit = target_names & aliases
                    if hit:
                        changed |= hit & names or hit
                    continue
                if isinstance(target, ast.Name):
                    if target.id in names:
                        changed.add(target.id)
                elif target_names & aliases:
                    changed |= target_names & names or (target_names & aliases)
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id in module_lambdas:
                    names_in_call = {
                        item.id
                        for argument in [*node.args, *(keyword.value for keyword in node.keywords)]
                        for item in ast.walk(argument)
                        if isinstance(item, ast.Name)
                    }
                    hit = names_in_call & aliases
                    if hit:
                        changed |= hit & names or (hit & aliases)
                elif isinstance(func, ast.Attribute) and func.attr in mutating:
                    receiver_names = {
                        item.id for item in ast.walk(func.value) if isinstance(item, ast.Name)
                    }
                    hit = receiver_names & aliases
                    if hit:
                        changed |= hit & names or (hit & aliases)
                elif isinstance(func, ast.Name) and func.id in bound_mutators:
                    changed |= aliases & names or {func.id}
                elif isinstance(func, ast.Name) and func.id in self.functions:
                    names_in_call = {
                        item.id
                        for argument in [*node.args, *(keyword.value for keyword in node.keywords)]
                        for item in ast.walk(argument)
                        if isinstance(item, ast.Name)
                    }
                    hit = names_in_call & aliases
                    if hit:
                        changed |= hit & names or (hit & aliases)
        return changed

    @staticmethod
    def _pk_expr_names(expr):
        if expr is None:
            return set()
        return {
            node.id for node in ast.walk(expr)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }

    def _pk_write_sql_expr(self, call):
        if call.args:
            return call.args[0]
        return next(
            (keyword.value for keyword in call.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS),
            None,
        )

    def _pk_write_params_expr(self, call):
        payload = self._payload_arguments(call)
        if len(payload) != 1:
            return None
        return payload[0]

    def _pk_sql_texts(self, expr, scope, depth=0):
        resolved = self._sql_text_and_formats(expr, scope)
        if resolved is not None:
            return {resolved[0]}
        if isinstance(expr, ast.Name):
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if assignments:
                result: set[str] = set()
                for value in assignments:
                    texts = self._pk_sql_texts(value, scope, depth + 1)
                    if not texts:
                        return set()
                    result |= texts
                return result
            constant = self.consts.get(expr.id)
            if isinstance(constant, str):
                return {constant}
        return set()

    def _pk_normalize_param_expr(self, expr, scope, depth=0):
        if depth > 4:
            return expr
        if (
            isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
            and expr.func.id in {"list", "tuple", "sorted"}
            and len(expr.args) == 1 and not expr.keywords
            and self._shadowed_builtin_kind(expr.func.id, scope)[0] is None
        ):
            return self._pk_normalize_param_expr(expr.args[0], scope, depth + 1)
        return expr

    def _pk_enclosing_loops(self, node, name):
        loops = set()
        current = node
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                break
            if isinstance(parent, (ast.For, ast.AsyncFor)) and any(
                isinstance(item, ast.Name) and item.id == name
                for item in ast.walk(parent.target)
            ):
                loops.add(id(parent))
            current = parent
        return loops

    def _pk_sql_matches(self, guard, call, function_name, *, check_stability=True):
        guard_expr = guard["args"]["update_sql"]
        write_expr = self._pk_write_sql_expr(call)
        if write_expr is None:
            return False, "write call has no SQL argument"
        g_texts = {" ".join(item.split()) for item in self._pk_sql_texts(guard_expr, guard["scope"])}
        w_texts = {" ".join(item.split()) for item in self._pk_sql_texts(write_expr, function_name)}
        if g_texts and w_texts:
            if g_texts != w_texts:
                return False, (
                    "guard update_sql text differs from the actual write SQL "
                    f"({ast.unparse(guard_expr)[:80]})"
                )
        elif ast.unparse(guard_expr) != ast.unparse(write_expr):
            return False, (
                f"guard update_sql {ast.unparse(guard_expr)[:80]} is not the write SQL "
                f"{ast.unparse(write_expr)[:80]}"
            )
        if check_stability:
            names = self._pk_expr_names(guard_expr) | self._pk_expr_names(write_expr)
            changed = self._pk_assigned_names_between(
                function_name, guard["call"].lineno, call.lineno, names,
            )
            if changed:
                return False, f"SQL binding changed between guard and write: {sorted(changed)}"
        return True, ""

    def _pk_guard_params_match(self, guard, call, function_name, table):
        write_expr = self._pk_write_params_expr(call)
        if write_expr is None:
            return False, "write call does not carry exactly one bound parameter expression"
        guard_expr = guard["args"]["params"]
        g_norm = self._pk_normalize_param_expr(guard_expr, guard["scope"])
        w_norm = self._pk_normalize_param_expr(write_expr, function_name)
        if ast.unparse(g_norm) != ast.unparse(w_norm):
            return False, (
                f"guard params {ast.unparse(guard_expr)} do not match write params "
                f"{ast.unparse(write_expr)}"
            )
        names = self._pk_expr_names(guard_expr) | self._pk_expr_names(write_expr)
        changed = self._pk_names_mutated_between(
            function_name, guard["call"].lineno, call.lineno, names, exclude=[call],
        )
        if changed:
            return False, f"write params cohort mutated between guard and write: {sorted(changed)}"
        for name in names:
            guard_loops = self._pk_enclosing_loops(guard["call"], name)
            write_loops = self._pk_enclosing_loops(call, name)
            if guard_loops and not guard_loops <= write_loops:
                return False, f"guard uses loop-bound {name} outside the write's loop"
        return True, ""

    def _pk_pairing_shape(self, call, function_name):
        if not (isinstance(call.func, ast.Attribute) and call.func.attr in _SQL_SINK_METHODS):
            return None
        if len(call.args) != 2 or call.keywords:
            return None
        target_a, target_b = call.args
        if not (isinstance(target_a, ast.Name) and isinstance(target_b, ast.Name)):
            return None
        current: ast.AST = call
        write_for = None
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                break
            if isinstance(parent, ast.For):
                write_for = parent
                break
            current = parent
        if write_for is None:
            return None
        if not isinstance(write_for.target, (ast.Tuple, ast.List)) or len(write_for.target.elts) != 2:
            return None
        names = write_for.target.elts
        if not all(isinstance(item, ast.Name) for item in names):
            return None
        if not (names[0].id == target_a.id and names[1].id == target_b.id):
            return None
        if not isinstance(write_for.iter, ast.Name):
            return None
        list_name = write_for.iter.id
        assignments = self.local_assigns.get(function_name, {}).get(list_name, [])
        if len(assignments) != 1 or not isinstance(assignments[0], ast.List) or assignments[0].elts:
            return None
        appends = []
        other_uses = []
        for node in self._pk_function_nodes(function_name):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == list_name:
                if node.func.attr == "append":
                    appends.append(node)
                else:
                    other_uses.append(node)
            elif isinstance(node, ast.Name) and node.id == list_name and isinstance(node.ctx, ast.Load):
                # allowed only as append receiver or write_for.iter
                pass
        if not appends:
            return None
        # every Name use of list_name must be initial store, an append receiver, or write_for.iter
        for node in self._pk_function_nodes(function_name):
            if isinstance(node, ast.Name) and node.id == list_name and isinstance(node.ctx, ast.Load):
                if isinstance(self.parents.get(id(node)), ast.Attribute) and self.parents[id(node)].attr == "append":
                    continue
                if self.parents.get(id(node)) is write_for and write_for.iter is node:
                    continue
                other_uses.append(node)
        return {
            "write_for": write_for, "write_targets": (target_a.id, target_b.id),
            "list_name": list_name, "assignments": assignments,
            "appends": appends, "other_uses": other_uses,
        }

    def _pk_function_nodes(self, scope):
        function = self.functions.get(scope)
        if function is None:
            return []
        nodes = []
        stack = list(function.body)
        while stack:
            node = stack.pop(0)
            nodes.append(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            stack.extend(ast.iter_child_nodes(node))
        return nodes

    def _pk_enclosing_for(self, node):
        current = node
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return None
            if isinstance(parent, ast.For):
                return parent
            current = parent

    def _pk_pairing_problem(self, guard, call, function_name, table, shape):
        list_name = shape["list_name"]
        if shape["other_uses"]:
            return False, (
                f"guarded list {list_name!r} has untrusted mutation/alias use "
                f"({len(shape['other_uses'])} sites); pair coverage is ambiguous"
            )
        write_for = shape["write_for"]
        guard_for = self._pk_enclosing_for(guard["call"])
        if guard_for is None:
            return False, (
                "coverage guard must run for every loop plan item before the write loop"
            )
        if not (
            isinstance(guard_for.iter, ast.Attribute) and guard_for.iter.attr == "items"
        ):
            return False, (
                "coverage guard loop must iterate plan.items (not a slice/filtered subset)"
            )
        if guard_for is write_for or guard_for.lineno >= write_for.lineno:
            return False, "coverage guards must run before the write loop"
        if self.parents.get(id(guard_for)) is not self.parents.get(id(write_for)):
            return False, (
                "coverage guard loop and write loop are not in the same transaction block"
            )
        guard_line = guard["call"].lineno
        append_ok = False
        for append in shape["appends"]:
            append_for = self._pk_enclosing_for(append)
            if append_for is not guard_for:
                return False, (
                    "guarded pair is appended outside the guard loop (unguarded write item)"
                )
            if append.lineno <= guard_line:
                return False, "guarded pair is appended before its coverage guard"
            if len(append.args) != 1 or append.keywords:
                return False, "guarded append must carry exactly one (sql, params) pair"
            pair = append.args[0]
            if not (isinstance(pair, (ast.Tuple, ast.List)) and len(pair.elts) == 2):
                return False, "guarded append must pair (sql, params)"
            if ast.unparse(pair.elts[0]) != ast.unparse(guard["args"]["update_sql"]):
                return False, "guarded list sql differs from the guarded update_sql"
            if ast.unparse(pair.elts[1]) != ast.unparse(guard["args"]["params"]):
                return False, "guarded list params differ from the guard params cohort"
            changed = self._pk_names_mutated_between(
                function_name, guard_line, append.lineno,
                self._pk_expr_names(guard["args"]["params"]), exclude=[append],
            )
            if changed:
                return False, (
                    f"guard params mutated before guarded append: {sorted(changed)}"
                )
            append_ok = True
        if not append_ok:
            return False, "guard loop never appends its (sql, params) pair to the write list"
        write_mutated = self._pk_names_mutated_between(
            function_name, write_for.lineno, call.lineno,
            set(shape["write_targets"]), exclude=[call],
        )
        if write_mutated:
            return False, (
                f"write loop mutates guarded pair {sorted(write_mutated)} after the guard"
            )
        return True, ""

    def _pk_owner_and_child(self, node):
        current = node
        while True:
            parent = self.parents.get(id(current))
            if parent is None:
                return None, None
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return parent, current
            if isinstance(parent, ast.If) and (
                any(current is child for child in parent.body)
                or any(current is child for child in parent.orelse)
            ):
                return parent, current
            if isinstance(parent, (ast.For, ast.AsyncFor)) and (
                any(current is child for child in parent.body)
                or any(current is child for child in parent.orelse)
            ):
                return parent, current
            if isinstance(parent, (ast.With, ast.AsyncWith)) and any(
                current is child for child in parent.body
            ):
                return parent, current
            if isinstance(parent, ast.Try):
                for child_list in (parent.body, parent.orelse, parent.finalbody):
                    if any(current is child for child in child_list):
                        return parent, current
                if any(current is child for handler in parent.handlers for child in handler.body):
                    return parent, current
            if isinstance(parent, ast.ExceptHandler) and any(
                current is child for child in parent.body
            ):
                return parent, current
            current = parent

    def _pk_guard_dominates(self, guard, call, function_name):
        if guard["scope"] != function_name:
            return False, (
                f"coverage guard in {guard['scope']} does not dominate write in {function_name}"
            )
        if guard["call"].lineno >= call.lineno:
            return False, "coverage guard is not before the write"
        if self._pk_node_dead(guard["call"]):
            return False, "coverage guard is in a statically dead branch"
        write_owner, write_child = self._pk_owner_and_child(call)
        guard_owner, guard_child = self._pk_owner_and_child(guard["call"])
        while True:
            if guard_owner is write_owner:
                if guard_child.lineno >= write_child.lineno:
                    return False, "coverage guard does not precede the write in its block"
                if self._pk_terminating_between(
                    guard_owner, guard_child.lineno, write_child.lineno,
                ):
                    return False, "control flow leaves the block between guard and write"
                return True, ""
            if isinstance(guard_owner, ast.If):
                in_body = any(guard_child is child for child in guard_owner.body)
                in_else = any(guard_child is child for child in guard_owner.orelse)
                if in_body or in_else:
                    other = guard_owner.orelse if in_body else guard_owner.body
                    test = _const_value(guard_owner.test, self.consts)
                    if test is not _UNKNOWN:
                        truthy = bool(test)
                        if (in_body and not truthy) or (in_else and truthy):
                            return False, "coverage guard is in a dead branch"
                    if other and not self._pk_block_terminates(other):
                        return False, (
                            "coverage guard is conditional and the other branch can reach the write"
                        )
                    guard_owner, guard_child = self._pk_owner_and_child(guard_owner)
                    continue
            return False, (
                f"coverage guard is not in the write's dominating block "
                f"({type(guard_owner).__name__})"
            )

    def _pk_terminating_between(self, owner, start_line, end_line):
        if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = owner.body
        elif isinstance(owner, (ast.If, ast.For)):
            body = [*owner.body, *owner.orelse]
        elif isinstance(owner, ast.With):
            body = owner.body
        elif isinstance(owner, ast.Try):
            body = [
                *owner.body, *owner.orelse, *owner.finalbody,
                *(child for handler in owner.handlers for child in handler.body),
            ]
        else:
            body = []
        return any(
            start_line < getattr(statement, "lineno", 0) <= end_line
            and isinstance(statement, (ast.Raise, ast.Return, ast.Continue, ast.Break))
            for statement in body
        )

    def _pk_block_terminates(self, statements):
        for statement in statements:
            if isinstance(statement, (ast.Raise, ast.Return, ast.Continue, ast.Break)):
                return True
            if (
                isinstance(statement, ast.If)
                and statement.orelse
                and self._pk_block_terminates(statement.body)
                and self._pk_block_terminates(statement.orelse)
            ):
                return True
            if (
                isinstance(statement, ast.Try)
                and statement.finalbody
                and self._pk_block_terminates(statement.finalbody)
            ):
                return True
        return False

    def _pk_node_dead(self, node):
        current = node
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return False
            if isinstance(parent, ast.If):
                test = _const_value(parent.test, self.consts)
                if test is not _UNKNOWN:
                    truthy = bool(test)
                    if any(current is child for child in parent.body) and not truthy:
                        return True
                    if any(current is child for child in parent.orelse) and truthy:
                        return True
            if isinstance(parent, ast.While):
                test = _const_value(parent.test, self.consts)
                if test is not _UNKNOWN and not bool(test) and any(current is child for child in parent.body):
                    return True
            current = parent

    def _pk_artifact_dir_tokens(self, artifact):
        copy_meta = artifact[9]
        dest_expr = copy_meta.get("dest_expr")
        if dest_expr is None:
            return set()
        return self._pk_dest_dir_token(dest_expr, copy_meta.get("dest_scope") or artifact[1])

    def _pk_dir_tokens_match(self, dir_expr, dir_scope, artifact, table):
        guard_tokens = self._pk_dest_dir_token(dir_expr, dir_scope)
        artifact_tokens = self._pk_artifact_dir_tokens(artifact)
        if not guard_tokens or not artifact_tokens:
            return False, (
                f"guard backup_dir {ast.unparse(dir_expr)} or COPY destination cannot be "
                "traced to the shared backup cohort directory"
            )
        if not (guard_tokens & artifact_tokens):
            return False, (
                f"guard backup_dir {ast.unparse(dir_expr)} ({sorted(guard_tokens)}) is not "
                f"the COPY destination directory ({sorted(artifact_tokens)})"
            )
        return True, ""

    def _pk_paths_ok(
        self, dir_expr, dir_scope, path_expr, path_scope, paths_expr, paths_scope, table,
    ):
        if not self._pk_shared_dir(dir_expr, dir_scope):
            return False, (
                f"backup_dir {ast.unparse(dir_expr)} is not a shared backup/reserve destination"
            )
        if not self._pk_paths_proven(paths_expr, paths_scope):
            return False, (
                f"paths argument {ast.unparse(paths_expr)} is not a proven validated DatabasePathSet"
            )
        if not (isinstance(path_expr, ast.BinOp) and isinstance(path_expr.op, ast.Div)):
            return False, (
                f"backup_path {ast.unparse(path_expr)} is not backup_dir / '{table}.parquet'"
            )
        left = path_expr.left
        if ast.unparse(left) != ast.unparse(dir_expr):
            return False, (
                f"backup_path base {ast.unparse(left)} does not match backup_dir "
                f"{ast.unparse(dir_expr)}"
            )
        leaf = self._pk_leaf_values(path_expr.right, path_scope)
        expected = f"{table}.parquet"
        if expected not in leaf:
            return False, (
                f"backup_path leaf is not the canonical '{expected}' (got {sorted(leaf)!r})"
            )
        return True, ""

    def _pk_restore_pair(self, artifact, call, function_name, table):
        artifact_call, artifact_scope, _tables, _note, _ds, _db, _bounded, _empty, artifact_sql, _meta = artifact
        write_expr = self._pk_write_sql_expr(call)
        if write_expr is None:
            return False
        texts = self._pk_sql_texts(write_expr, function_name)
        if not texts:
            return False
        normalized = [" ".join(text.lower().split()) for text in texts]
        if not all("from read_parquet" in text for text in normalized):
            return False
        return "join read_parquet" in " ".join(artifact_sql.lower().split())

    def _pk_guard_matches_write(self, guard, call, function_name, table):
        tables = self._pk_table_values(guard["args"]["table"], guard["scope"])
        if not tables:
            return False, (
                f"guard table {ast.unparse(guard['args']['table'])} is not a bounded literal table"
            )
        if table not in tables:
            return False, (
                f"guard table set {sorted(tables)} does not cover write table {table!r}"
            )
        if any(item not in self._PK_TABLES for item in tables):
            return False, f"guard table set {sorted(tables)} is not covered by the coverage helper"
        expected_pk = self._PK_TABLES[table]
        pk_expr = guard["args"]["primary_key"]
        if not (
            isinstance(pk_expr, (ast.Tuple, ast.List))
            and all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in pk_expr.elts)
        ):
            return False, f"guard primary_key {ast.unparse(pk_expr)} is not a literal column tuple"
        actual_pk = tuple(item.value for item in pk_expr.elts)
        if actual_pk != expected_pk:
            return False, (
                f"guard primary_key {actual_pk} does not match {table} key {expected_pk}"
            )
        for other in tables:
            if other != table and self._PK_TABLES[other] != actual_pk:
                return False, (
                    f"guard table set {sorted(tables)} mixes tables with different primary keys"
                )
        if guard["scope"] != function_name:
            return False, (
                f"guard in {guard['scope']} does not cover write in {function_name}"
            )
        conn_expr = guard["args"]["conn"]
        receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
        if receiver is None or ast.unparse(conn_expr) != ast.unparse(receiver):
            return False, (
                f"guard conn {ast.unparse(conn_expr)} is not the write receiver "
                f"{ast.unparse(receiver) if receiver is not None else '<missing>'}"
            )
        conn_names = self._pk_expr_names(conn_expr)
        changed = self._pk_assigned_names_between(
            function_name, guard["call"].lineno, call.lineno, conn_names,
        )
        if changed:
            return False, f"write connection binding changed between guard and write: {sorted(changed)}"
        pairing = self._pk_pairing_shape(call, function_name)
        ok, reason = self._pk_sql_matches(
            guard, call, function_name, check_stability=pairing is None,
        )
        if not ok:
            return False, reason
        if pairing is not None:
            return self._pk_pairing_problem(guard, call, function_name, table, pairing)
        ok, reason = self._pk_guard_params_match(guard, call, function_name, table)
        if not ok:
            return False, reason
        return self._pk_guard_dominates(guard, call, function_name)

    def _pk_module_assignments(self, name):
        values = []
        for statement in self.tree.body:
            if isinstance(statement, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == name for t in statement.targets):
                    values.append(statement.value)
            elif (
                isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and statement.target.id == name
                and statement.value is not None
            ):
                values.append(statement.value)
        return values

    def _pk_contextvar_evidence(self, cv_name):
        assignments = self._pk_module_assignments(cv_name)
        if len(assignments) != 1:
            return None
        definition = assignments[0]
        if not (isinstance(definition, ast.Call) and isinstance(definition.func, ast.Name) and definition.func.id == "ContextVar"):
            return None
        default_ok = any(
            keyword.arg == "default"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is None
            for keyword in definition.keywords
        )
        if not default_ok and len(definition.args) > 1:
            default_ok = isinstance(definition.args[1], ast.Constant) and definition.args[1].value is None
        if not default_ok:
            return None
        imported = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "contextvars"
            and any(item.name == "ContextVar" for item in node.names)
            for node in ast.walk(self.tree)
        )
        if not imported:
            return None
        set_sites = []
        reset_sites = []
        for node in ast.walk(self.tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == cv_name
            ):
                if node.func.attr == "set":
                    set_sites.append(node)
                elif node.func.attr == "reset":
                    reset_sites.append(node)
        if len(set_sites) != 1 or len(reset_sites) != 1:
            return None
        set_call = set_sites[0]
        reset_call = reset_sites[0]
        bind_fn = self._enclosing_scope(set_call)
        reset_fn = self._enclosing_scope(reset_call)
        if bind_fn not in self.functions or reset_fn not in self.functions:
            return None
        if len(set_call.args) != 1 or set_call.keywords:
            return None
        payload = set_call.args[0]
        if not (isinstance(payload, (ast.Tuple, ast.List)) and len(payload.elts) == 4):
            return None
        if [item.id for item in payload.elts if isinstance(item, ast.Name)] != [
            "conn", "backup_dir", "backup_path", "paths",
        ]:
            return None
        bind_params = _parameter_names(self.functions[bind_fn])
        if not {"conn", "backup_dir", "backup_path", "paths"} <= set(bind_params):
            return None
        returns = self._pk_return_statements(self.functions[bind_fn])
        if len(returns) != 1 or returns[0].value is not set_call:
            return None
        reset_params = list(_parameter_names(self.functions[reset_fn]))
        if len(reset_call.args) != 1 or reset_call.keywords:
            return None
        token_arg = reset_call.args[0]
        if not (
            isinstance(token_arg, ast.Name)
            and reset_params
            and token_arg.id == reset_params[0]
        ):
            return None
        return {
            "cv": cv_name,
            "bind_fn": bind_fn,
            "reset_fn": reset_fn,
            "reset_params": reset_params,
        }

    def _pk_cv_get_var(self, scope, name):
        assignments = self.local_assigns.get(scope, {}).get(name, [])
        if len(assignments) != 1:
            return None
        value = assignments[0]
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "get"
            and isinstance(value.func.value, ast.Name)
            and not value.args
            and not value.keywords
        ):
            return value.func.value.id
        return None

    def _pk_helper_coverage_args(self, guard, helper_fn):
        args = guard["args"]
        path_expr = args["backup_path"]
        if not (
            isinstance(path_expr, ast.Subscript)
            and isinstance(path_expr.value, ast.Name)
        ):
            return {"mode": "direct"}
        base = path_expr.value.id
        index_names = {
            "backup_dir": 0, "backup_path": 1, "paths": 2,
        }
        for key, expected_index in index_names.items():
            expr = args[key]
            if not (
                isinstance(expr, ast.Subscript)
                and isinstance(expr.value, ast.Name)
                and expr.value.id == base
                and isinstance(expr.slice, ast.Constant)
                and expr.slice.value == expected_index
            ):
                return None
        assignments = self.local_assigns.get(helper_fn, {}).get(base, [])
        if not assignments:
            return None
        tuples = []
        for value in assignments:
            candidate = value
            if (
                isinstance(value, ast.IfExp)
                and isinstance(value.orelse, ast.Constant)
                and value.orelse.value is None
            ):
                candidate = value.body
            if not (isinstance(candidate, (ast.Tuple, ast.List)) and len(candidate.elts) == 3):
                continue
            tuples.append(candidate)
        if not tuples:
            return None
        has_binding = False
        has_explicit = False
        cv_name = None
        helper_params = _parameter_names(self.functions[helper_fn])
        for item in tuples:
            elements = item.elts
            if all(
                isinstance(element, ast.Subscript)
                and isinstance(element.value, ast.Name)
                and isinstance(element.slice, ast.Constant)
                and isinstance(element.slice.value, int)
                for element in elements
            ):
                bases = {element.value.id for element in elements}
                indices = tuple(element.slice.value for element in elements)
                if len(bases) != 1 or indices != (1, 2, 3):
                    return None
                binding_var = next(iter(bases))
                observed_cv = self._pk_cv_get_var(helper_fn, binding_var)
                if observed_cv is None:
                    return None
                if cv_name is not None and cv_name != observed_cv:
                    return None
                cv_name = observed_cv
                has_binding = True
                continue
            # explicit branch: (resolved_dir, Path(backup_indicator_path), paths)
            if not (
                isinstance(elements[2], ast.Name)
                and elements[2].id == "paths"
                and "paths" in helper_params
            ):
                return None
            explicit_names = {
                node.id
                for node in [*ast.walk(elements[0]), *ast.walk(elements[1])]
                if isinstance(node, ast.Name)
            }
            if "backup_indicator_path" not in explicit_names:
                return None
            if not (explicit_names & {"backup_dir", "resolved_dir", "backup_indicator_path"}):
                return None
            has_explicit = True
        if not has_binding and not has_explicit:
            return None
        if has_binding and cv_name is None:
            return None
        return {
            "mode": "binding" if has_binding else "explicit",
            "has_binding": has_binding,
            "has_explicit": has_explicit,
            "cv": cv_name,
        }

    def _pk_scope_helper_ok(self, scope_fn, cv_info):
        function = self.functions.get(scope_fn)
        if function is None:
            return False, f"scope helper {scope_fn} is not a top-level function"
        decorators = [ast.unparse(item) for item in function.decorator_list]
        if not any(item.endswith("contextmanager") for item in decorators):
            return False, f"scope helper {scope_fn} is not a contextmanager"
        bind_calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == cv_info["bind_fn"]
        ]
        if len(bind_calls) != 1:
            return False, f"scope helper {scope_fn} must bind token exactly once"
        bind_call = bind_calls[0]
        parent = self.parents.get(id(bind_call))
        if not (isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name)):
            return False, f"scope helper {scope_fn} token binding is not a direct assignment"
        token_name = parent.targets[0].id
        if not any(parent in [statement] for statement in function.body):
            return False, f"scope helper {scope_fn} token assignment is not top-level"
        reset_calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == cv_info["reset_fn"]
        ]
        if len(reset_calls) != 1:
            return False, f"scope helper {scope_fn} must reset its token exactly once"
        reset_call = reset_calls[0]
        if not (
            len(reset_call.args) == 1
            and isinstance(reset_call.args[0], ast.Name)
            and reset_call.args[0].id == token_name
        ):
            return False, f"scope helper {scope_fn} resets a different token"
        for statement in function.body:
            if isinstance(statement, ast.Try):
                has_yield = any(isinstance(node, ast.Yield) for node in ast.walk(statement))
                in_finally = any(reset_call is node for node in ast.walk(statement))
                if has_yield and in_finally and any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == cv_info["reset_fn"]
                    for final_statement in statement.finalbody
                    for node in ast.walk(final_statement)
                ):
                    return True, ""
        return False, f"scope helper {scope_fn} does not reset token in finally around yield"

    def _pk_with_ancestors(self, node):
        result = set()
        current = node
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return result
            if isinstance(parent, (ast.With, ast.AsyncWith)):
                result.add(id(parent))
            current = parent

    def _pk_bind_values(self, caller, conn_expr, dir_expr, path_expr, paths_expr, artifact, table):
        if dir_expr is None or path_expr is None or paths_expr is None:
            return False, "binding omits backup_dir/backup_path/paths"
        ok, reason = self._pk_paths_ok(
            dir_expr, caller, path_expr, caller, paths_expr, caller, table,
        )
        if not ok:
            return False, reason
        ok, reason = self._pk_dir_tokens_match(dir_expr, caller, artifact, table)
        if not ok:
            return False, reason
        return True, ""

    def _pk_explicit_candidate(self, caller, bound, artifact, table):
        bip_present, bip_expr = bound.get("backup_indicator_path", (False, None))
        if not bip_present or bip_expr is None or (
            isinstance(bip_expr, ast.Constant) and bip_expr.value is None
        ):
            return None
        paths_present, paths_expr = bound.get("paths", (False, None))
        if not paths_present or paths_expr is None:
            return False, "explicit backup_indicator_path requires validated paths"
        dir_present, dir_expr = bound.get("backup_dir", (False, None))
        if not dir_present or dir_expr is None or (
            isinstance(dir_expr, ast.Constant) and dir_expr.value is None
        ):
            dir_expr = None
        # Resolve canonical path expression (allow a local alias).
        path_expr = bip_expr
        seen = set()
        while isinstance(path_expr, ast.Name) and path_expr.id not in seen:
            seen.add(path_expr.id)
            assignments = self.local_assigns.get(caller, {}).get(path_expr.id, [])
            if len(assignments) != 1:
                break
            path_expr = assignments[0]
        if not (isinstance(path_expr, ast.BinOp) and isinstance(path_expr.op, ast.Div)):
            return False, "explicit backup_indicator_path is not a canonical backup_dir / table.parquet"
        if dir_expr is None:
            dir_expr = path_expr.left
        ok, reason = self._pk_bind_values(
            caller, None, dir_expr, path_expr, paths_expr, artifact, table,
        )
        if not ok:
            return False, f"explicit backup path: {reason}"
        return True, ""

    def _pk_direct_bind_candidates(self, caller, site_call, cv_info, artifact, table):
        bind_fn = cv_info["bind_fn"]
        reset_fn = cv_info["reset_fn"]
        function = self.functions.get(caller)
        if function is None:
            return [], "caller is not a local function"
        bind_calls = []
        stack = list(function.body)
        while stack:
            node = stack.pop(0)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == bind_fn
                and node.lineno < site_call.lineno
            ):
                bind_calls.append((node.targets[0].id, node.value, node))
            stack.extend(ast.iter_child_nodes(node))
        if not bind_calls:
            return [], "no direct ContextVar token binding before the helper call"
        results = []
        reasons = []
        for token_name, bind_call, _assign_node in bind_calls:
            # token must be reset in a finally around the helper call, using this token.
            reset_ok = False
            current: ast.AST = site_call
            while True:
                parent = self.parents.get(id(current))
                if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    break
                if isinstance(parent, ast.Try) and any(
                    bind_call is node for statement in parent.body for node in ast.walk(statement)
                ):
                    if any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == reset_fn
                        and len(node.args) == 1
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id == token_name
                        for statement in parent.finalbody
                        for node in ast.walk(statement)
                    ):
                        other_resets = [
                            node for statement in parent.finalbody for node in ast.walk(statement)
                            if isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Name)
                            and node.func.id == reset_fn
                            and not (
                                len(node.args) == 1
                                and isinstance(node.args[0], ast.Name)
                                and node.args[0].id == token_name
                            )
                        ]
                        if not other_resets:
                            reset_ok = True
                    break
                current = parent
            if not reset_ok:
                reasons.append(f"token {token_name} is not reset in finally around the helper call")
                continue
            withs = self._pk_with_ancestors(site_call) & self._pk_with_ancestors(bind_call)
            if not withs:
                reasons.append("token bind and helper call are not in the same transaction scope")
                continue
            names, defaults = _signature(self.functions[bind_fn])
            bound = _bind_call_args(bind_call, names, defaults)
            if not all(
                bound.get(key, (False, None))[0] and bound[key][1] is not None
                for key in ("conn", "backup_dir", "backup_path", "paths")
            ):
                reasons.append("bind call omits conn/backup_dir/backup_path/paths")
                continue
            ok, reason = self._pk_bind_values(
                caller, bound["conn"][1], bound["backup_dir"][1],
                bound["backup_path"][1], bound["paths"][1], artifact, table,
            )
            if not ok:
                reasons.append(reason)
                continue
            results.append({
                "dir_expr": bound["backup_dir"][1],
                "path_expr": bound["backup_path"][1],
                "paths_expr": bound["paths"][1],
                "conn_expr": bound["conn"][1],
                "scope": caller,
                "source": "token",
            })
        return results, "; ".join(reasons)

    def _pk_scope_candidates(self, caller, site_call, cv_info, artifact, table):
        results = []
        reasons = []
        current: ast.AST = site_call
        with_nodes = []
        while True:
            parent = self.parents.get(id(current))
            if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                break
            if isinstance(parent, (ast.With, ast.AsyncWith)):
                with_nodes.append(parent)
            current = parent
        for with_node in with_nodes:
            in_body = any(
                site_call is node for statement in with_node.body for node in ast.walk(statement)
            )
            if not in_body:
                continue
            for item in with_node.items:
                context = item.context_expr
                if not (
                    isinstance(context, ast.Call)
                    and isinstance(context.func, ast.Name)
                    and context.func.id in self.functions
                ):
                    continue
                scope_fn = context.func.id
                ok, reason = self._pk_scope_helper_ok(scope_fn, cv_info)
                if not ok:
                    if any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == cv_info["bind_fn"]
                        for node in ast.walk(self.functions[scope_fn])
                    ):
                        reasons.append(reason)
                    continue
                names, defaults = _signature(self.functions[scope_fn])
                bound = _bind_call_args(context, names, defaults)
                if not all(
                    bound.get(key, (False, None))[0] and bound[key][1] is not None
                    for key in ("conn", "backup_dir", "backup_path", "paths")
                ):
                    reasons.append(f"{scope_fn} call omits conn/backup_dir/backup_path/paths")
                    continue
                ok, reason = self._pk_bind_values(
                    caller, bound["conn"][1], bound["backup_dir"][1],
                    bound["backup_path"][1], bound["paths"][1], artifact, table,
                )
                if not ok:
                    reasons.append(reason)
                    continue
                results.append({
                    "dir_expr": bound["backup_dir"][1],
                    "path_expr": bound["backup_path"][1],
                    "paths_expr": bound["paths"][1],
                    "conn_expr": bound["conn"][1],
                    "scope": caller,
                    "source": "scope",
                })
        return results, "; ".join(reasons)

    def _pk_indicator_binding_problem(self, guard, call, function_name, table, artifact):
        helper_fn = function_name
        shape = self._pk_helper_coverage_args(guard, helper_fn)
        if shape is None:
            return False, "coverage guard backup_dir/backup_path/paths do not resolve through coverage_args"
        if shape.get("mode") == "direct":
            return False, "unexpected direct mode"
        cv_info = None
        if shape.get("has_binding"):
            cv_info = self._pk_contextvar_evidence(shape["cv"])
            if cv_info is None:
                return False, (
                    f"guard binding ContextVar {shape['cv']} is not a structurally valid "
                    "bind/reset token flow"
                )
        calls = self.call_sites.get(helper_fn, [])
        if not calls:
            return False, f"helper {helper_fn} has no in-file caller proving its backup context"
        reasons = []
        active = []
        for caller, site_call, bound in calls:
            present, bip_expr = bound.get("backup_indicator_path", (False, None))
            explicit = (
                present and bip_expr is not None
                and not (isinstance(bip_expr, ast.Constant) and bip_expr.value is None)
            )
            if explicit:
                if not shape.get("has_explicit"):
                    reasons.append(
                        f"caller line {site_call.lineno} provides explicit path but the helper "
                        "guard does not consume it"
                    )
                    continue
                ok, reason = self._pk_explicit_candidate(caller, bound, artifact, table)
                if ok is None:
                    reasons.append(
                        f"caller line {site_call.lineno} provides no explicit backup path"
                    )
                elif not ok:
                    reasons.append(reason)
                else:
                    paths_expr = bound.get("paths", (False, None))[1]
                    ok, reason = self._pk_paths_identity_ok(
                        paths_expr, caller, call, function_name,
                    )
                    if not ok:
                        reasons.append(reason)
                        continue
                    active.append("explicit")
                continue
            if not shape.get("has_binding") or cv_info is None:
                reasons.append(
                    f"caller line {site_call.lineno} has no explicit backup path and the helper "
                    "guard has no ContextVar binding branch"
                )
                continue
            site_bound = bound.get("conn", (False, None))
            if not (site_bound[0] and site_bound[1] is not None):
                reasons.append(f"caller line {site_call.lineno} omits the helper conn")
                continue
            candidates, reason = self._pk_scope_candidates(
                caller, site_call, cv_info, artifact, table,
            )
            token_candidates, token_reason = self._pk_direct_bind_candidates(
                caller, site_call, cv_info, artifact, table,
            )
            candidates.extend(token_candidates)
            if not candidates:
                reasons.append(
                    reason or token_reason or "no active ContextVar binding for this call"
                )
                continue
            for candidate in candidates:
                if ast.unparse(candidate["conn_expr"]) != ast.unparse(site_bound[1]):
                    reasons.append(
                        "binding conn differs from the helper call conn (different connection)"
                    )
                    continue
                conn_ok, conn_reason = self._pk_conn_has_transaction(caller, site_call, bound)
                if not conn_ok:
                    reasons.append(conn_reason)
                    continue
                tok_ok, tok_reason = self._pk_paths_identity_ok(
                    candidate["paths_expr"], candidate["scope"], call, function_name,
                )
                if not tok_ok:
                    reasons.append(tok_reason)
                    continue
                active.append(candidate["source"])
        if reasons:
            return False, "; ".join(dict.fromkeys(reasons))
        if not active:
            return False, "no proven ContextVar or explicit backup binding reaches the write"
        return True, ""

    def _pk_conn_has_transaction(self, caller, site_call, bound):
        conn_present, conn_expr = bound.get("conn", (False, None))
        if not conn_present or not isinstance(conn_expr, ast.Name):
            return False, "helper call conn is not a named transaction connection"
        ok, detail = self._strict_tx_binding_at(site_call, conn_expr.id, caller, 0)
        if ok:
            return True, ""
        return False, f"helper call conn is not a real transaction(): {detail}"


    def _pk_path_token(self, expr, scope, depth=0):
        if expr is None or depth > 8:
            return set()
        if isinstance(expr, ast.Name):
            if self._is_parameter(expr.id, scope):
                result = set()
                for caller, _site, bound in self.call_sites.get(scope, []):
                    present, argument = bound.get(expr.id, (False, None))
                    if not present or argument is None:
                        return set()
                    result |= self._pk_path_token(argument, caller, depth + 1)
                return result
            assignments = self.local_assigns.get(scope, {}).get(expr.id, [])
            if self._paths_expr_proven(expr, scope):
                return {expr.id}
            if len(assignments) == 1 and isinstance(assignments[0], ast.Name):
                return self._pk_path_token(assignments[0], scope, depth + 1)
            return set()
        if isinstance(expr, ast.Call):
            if self.lock._is_path_source_call(expr):
                return {ast.unparse(expr)}
            if isinstance(expr.func, ast.Name) and expr.func.id in self.functions:
                return set()
            for argument in [*expr.args, *(keyword.value for keyword in expr.keywords)]:
                tokens = self._pk_path_token(argument, scope, depth + 1)
                if tokens:
                    return tokens
            return set()
        if isinstance(expr, ast.Attribute) and expr.attr in {"resolve", "absolute", "as_posix"}:
            return self._pk_path_token(expr.value, scope, depth + 1)
        return set()

    def _pk_conn_paths_tokens(self, conn_expr, scope, node, depth=0):
        if conn_expr is None or depth > 8:
            return set()
        if isinstance(conn_expr, ast.Name):
            if self._is_parameter(conn_expr.id, scope):
                result = set()
                for caller, site_call, bound in self.call_sites.get(scope, []):
                    present, argument = bound.get(conn_expr.id, (False, None))
                    if not present or argument is None:
                        return set()
                    result |= self._pk_conn_paths_tokens(argument, caller, site_call, depth + 1)
                return result
            current = node
            while current is not None:
                parent = self.parents.get(id(current))
                if parent is None or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    break
                if isinstance(parent, (ast.With, ast.AsyncWith)):
                    for item in parent.items:
                        optional = item.optional_vars
                        if isinstance(optional, ast.Name) and optional.id == conn_expr.id:
                            context = item.context_expr
                            if (
                                isinstance(context, ast.Call)
                                and isinstance(context.func, ast.Attribute)
                                and context.func.attr in _PROTECTED_DB_METHODS
                            ):
                                return self._pk_store_paths_tokens(
                                    context.func.value, scope, depth + 1,
                                )
                current = parent
            return set()
        if isinstance(conn_expr, ast.Call):
            return self._pk_store_paths_tokens(conn_expr, scope, depth + 1)
        return set()

    def _pk_store_paths_tokens(self, store_expr, scope, depth=0):
        if store_expr is None or depth > 8:
            return set()
        if isinstance(store_expr, ast.Name):
            if self._is_parameter(store_expr.id, scope):
                result = set()
                for caller, _site, bound in self.call_sites.get(scope, []):
                    present, argument = bound.get(store_expr.id, (False, None))
                    if not present or argument is None:
                        return set()
                    result |= self._pk_store_paths_tokens(argument, caller, depth + 1)
                return result
            assignments = self.local_assigns.get(scope, {}).get(store_expr.id, [])
            result = set()
            for value in assignments:
                result |= self._pk_store_paths_tokens(value, scope, depth + 1)
            return result
        if isinstance(store_expr, ast.Call):
            is_store, paths_expr = self._store_constructor_paths(store_expr)
            if is_store and paths_expr is not None:
                return self._pk_path_token(paths_expr, scope, depth + 1)
        return set()

    def _pk_write_paths_tokens(self, call, function_name):
        receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
        if receiver is None:
            return set()
        return self._pk_conn_paths_tokens(receiver, function_name, call, 0)

    def _pk_paths_identity_ok(self, paths_expr, paths_scope, call, function_name):
        guard_tokens = self._pk_path_token(paths_expr, paths_scope)
        write_tokens = self._pk_write_paths_tokens(call, function_name)
        if not guard_tokens or not write_tokens:
            return False, (
                f"guard paths {ast.unparse(paths_expr)} or write store paths cannot be "
                "traced to the same validated database path root"
            )
        if not (guard_tokens & write_tokens):
            return False, (
                f"guard paths {ast.unparse(paths_expr)} ({sorted(guard_tokens)}) is not the "
                f"write store's validated paths ({sorted(write_tokens)})"
            )
        return True, ""
    def _pk_guard_paths_problem(self, guard, call, function_name, table, artifact):
        shape = self._pk_helper_coverage_args(guard, function_name)
        if shape is None:
            return False, "coverage guard path arguments are ambiguous"
        if shape.get("mode") == "direct":
            dir_expr = guard["args"]["backup_dir"]
            path_expr = guard["args"]["backup_path"]
            paths_expr = guard["args"]["paths"]
            scope = guard["scope"]
            ok, reason = self._pk_paths_ok(
                dir_expr, scope, path_expr, scope, paths_expr, scope, table,
            )
            if not ok:
                return False, reason
            ok, reason = self._pk_dir_tokens_match(dir_expr, scope, artifact, table)
            if not ok:
                return False, reason
            ok, reason = self._pk_paths_identity_ok(paths_expr, scope, call, function_name)
            if not ok:
                return False, reason
            return True, ""
        return self._pk_indicator_binding_problem(guard, call, function_name, table, artifact)

    def _pk_artifact_guard_problem(self, call, function_name, table, artifact):
        if table not in self._PK_TABLES:
            return None
        if self._pk_restore_pair(artifact, call, function_name, table):
            return None
        candidates = [guard for guard in self.guards if guard["scope"] == function_name]
        reasons = []
        for guard in candidates:
            ok, reason = self._pk_guard_matches_write(guard, call, function_name, table)
            if not ok:
                reasons.append(f"guard@{guard['call'].lineno}: {reason}")
                continue
            ok, reason = self._pk_guard_paths_problem(guard, call, function_name, table, artifact)
            if not ok:
                reasons.append(f"guard@{guard['call'].lineno}: {reason}")
                continue
            return None
        if not candidates:
            return (
                f"unsupported: {table} write at line {call.lineno} has a COPY artifact but "
                "no canonical require_update_backup_coverage guard in the writer scope "
                "(COPY alone is not runtime primary-key coverage)"
            )
        detail = "; ".join(dict.fromkeys(reasons)) or "no structured guard matches this write"
        return (
            f"unsupported: {table} write at line {call.lineno} is not covered by a proven "
            f"coverage guard: {detail}"
        )

    def _artifact_problems(
        self, call: ast.Call, function_name: str, table: str,
    ) -> tuple[bool, list[str]]:
        details: list[str] = []
        write_sql = self._write_sql_text(call, function_name)
        for artifact in self.artifacts:
            (artifact_call, artifact_scope, tables, _note, dest_shared, dest_bad,
             bounded_rows, empty_snapshot, artifact_sql, copy_meta) = artifact
            symbolic = [item for item in tables if item.startswith("@param:")]
            symbolic_match = False
            if symbolic and table not in tables:
                for pname in [item.split(":", 1)[1] for item in symbolic]:
                    for art_caller, art_site, art_bound in self.call_sites.get(artifact_scope, []):
                        present, art_arg = art_bound.get(pname, (False, None))
                        if not present or art_arg is None:
                            continue
                        arg_text = ast.unparse(art_arg)
                        for sink_caller, sink_site, sink_bound in self.call_sites.get(function_name, []):
                            if sink_caller != art_caller or art_site.lineno >= sink_site.lineno:
                                continue
                            if any(
                                present2 and argument is not None
                                and ast.unparse(argument) == arg_text
                                for present2, argument in sink_bound.values()
                            ):
                                symbolic_match = True
                                break
                        if symbolic_match:
                            break
                    if symbolic_match:
                        break
            # The old raw/qfq-only indicator exemption is deliberately gone:
            # an optional indicator_snapshot write needs its own table snapshot
            # (same bounded predicate/cohort) or an explicit derived-recompute
            # proof; raw/qfq backups never stand in for it.
            if table not in tables and not symbolic_match:
                continue
            if table == "indicator_snapshot" and not write_sql:
                # F4：写侧 SQL 未解析（未知插值/未知整句）时，indicator 备份无法
                # 证明与写 cohort 同界；未知 SQL 不是 backup/cohort proof。
                details.append(
                    f"unsupported: indicator_snapshot write SQL at line {call.lineno} is "
                    "not a proven literal/verified-format statement (unresolved "
                    "interpolation or unknown SQL cannot be covered by a bounded "
                    "backup artifact; write cohort is unproven)"
                )
                continue
            artifact_line = artifact_call.lineno
            if empty_snapshot:
                details.append(
                    f"artifact COPY@{artifact_line} in {artifact_scope} is an empty "
                    "WHERE FALSE snapshot and cannot cover a write"
                )
                continue
            if not bounded_rows:
                details.append(
                    f"artifact COPY@{artifact_line} in {artifact_scope} is not row-bounded "
                    "(query COPY without WHERE)"
                )
                continue
            if dest_bad is not None or not dest_shared:
                details.append(
                    f"artifact COPY@{artifact_line} in {artifact_scope} destination is not a "
                    "bounded shared resolve/reserve fact: "
                    + (dest_bad or "no shared resolver/reserve in destination trace")
                )
                continue
            if table == "indicator_snapshot":
                # Every indicator write must prove its backup artifact covers the
                # rows the write can actually change.  This is unconditional: a
                # write predicate without 'avg_volume IS NOT NULL' is not a free
                # pass, and a backup with an extra avg-null filter cannot cover
                # NULL rows the write now touches.
                if tables != {"indicator_snapshot"}:
                    details.append(
                        f"unsupported: artifact COPY@{artifact_line} in {artifact_scope} "
                        f"tables {sorted(tables)!r} are not exactly ['indicator_snapshot']; "
                        "indicator write coverage requires a single-table bounded snapshot "
                        "of the written table"
                    )
                    continue
                unresolved = list(copy_meta.get("unresolved") or [])
                if unresolved:
                    details.append(
                        f"unsupported: artifact COPY@{artifact_line} in {artifact_scope} "
                        f"source predicate has unresolved interpolation slot(s) {unresolved!r}; "
                        "braces cannot be stripped to claim a bounded row predicate"
                    )
                    continue
                facts, predicate_problem = _copy_select_predicate_facts(
                    str(copy_meta.get("text", "")),
                )
                if predicate_problem is not None or facts is None:
                    details.append(
                        f"unsupported: artifact COPY@{artifact_line} in {artifact_scope} "
                        f"row predicate is not a proven indicator snapshot predicate: "
                        f"{predicate_problem}"
                    )
                    continue
                writer_avg = _cohort_sql_has_avg_not_null(write_sql)
                artifact_avg = bool(facts.get("avg_not_null"))
                if artifact_avg != writer_avg:
                    details.append(
                        f"unsupported: artifact COPY@{artifact_line} in {artifact_scope} "
                        f"avg_volume row constraint "
                        f"({'IS NOT NULL' if artifact_avg else 'not filtered'}) does not match "
                        f"the write predicate ({'IS NOT NULL' if writer_avg else 'not filtered'}); "
                        "backup rows are not proven to cover the actually written old rows"
                    )
                    continue
                cohort_ok, cohort_reason = self._cohort_aligned(
                    call, function_name, artifact_call, artifact_scope,
                )
                if not cohort_ok:
                    details.append(
                        f"artifact COPY@{artifact_line} in {artifact_scope} cohort "
                        f"is not proven identical to the write cohort: {cohort_reason}"
                    )
                    continue
                pred_ok, pred_reason = self._copy_predicate_aligned(
                    call, function_name, facts, copy_meta,
                    artifact_call, artifact_scope,
                )
                if not pred_ok:
                    details.append(
                        f"unsupported: artifact COPY@{artifact_line} in {artifact_scope} "
                        f"predicate coverage is not proven identical to the written cohort: "
                        f"{pred_reason}"
                    )
                    continue
            order_ok = False
            if artifact_scope == function_name and artifact_call.lineno < call.lineno:
                order_ok = True
            else:
                # artifact and sink in the same caller function (e.g. backup loop then update loop)
                for caller, sink_site, _bound in self.call_sites.get(function_name, []):
                    if caller == artifact_scope and artifact_call.lineno < sink_site.lineno:
                        order_ok = True
                        break
                if not order_ok:
                    # artifact helper called from the sink's caller before the sink call
                    for caller, art_site, _bound in self.call_sites.get(artifact_scope, []):
                        if caller not in self.functions:
                            continue
                        if caller == function_name and art_site.lineno < call.lineno:
                            order_ok = True
                            break
                        for caller2, sink_site, _bound2 in self.call_sites.get(function_name, []):
                            if caller2 == caller and art_site.lineno < sink_site.lineno:
                                order_ok = True
                                break
                        if order_ok:
                            break
            if not order_ok:
                details.append(f"artifact COPY@{artifact_call.lineno} in {artifact_scope} is not before the write")
                continue
            if not self.dominated(artifact_call, artifact_scope) and artifact_scope not in self.cond_owners:
                details.append(
                    f"artifact COPY@{artifact_call.lineno} in {artifact_scope} is not dominated by the writer lock"
                )
                continue
            if table in self._PK_TABLES:
                guard_problem = self._pk_artifact_guard_problem(
                    call, function_name, table, artifact,
                )
                if guard_problem:
                    details.append(guard_problem)
                    continue
            return True, []
        if not details:
            details.append(
                f"unsupported: artifact_state.valid_candidate=false; no COPY artifact "
                f"candidate proves a bounded row predicate covering table {table!r} before "
                f"the write (candidates={len(self.artifacts)}; dynamic/unresolved/other-table "
                "copies are not coverage)"
            )
        return False, details

    def _backup_required(
        self, table: str, proof: str, cli_has: bool, allowlisted: bool,
    ) -> bool:
        if proof in _LOCK_EXEMPT_PROOFS or proof == "literal_sql_builder":
            return False
        if allowlisted or self.backup_imported:
            return True
        return bool(cli_has and table in (MAIN_TABLES | COVERED_EXTRA_TABLES))

    def backup_scope_note(
        self, table: str, proof: str, cli_has: bool, allowlisted: bool,
    ) -> str:
        """Make an uncovered row-backup duty explicit instead of silently 'safe'.

        SQLite tables are covered for destructive-DELETE detection
        (``SQLITE_DANGEROUS_TABLES``) but are outside the DuckDB
        ``backup_tables``/COPY artifact duty handled here.  Their row snapshots
        (JSON dump + read-back equality) are not statically proven by Main; the
        report must say so explicitly rather than imply a backup proof.
        """
        if not cli_has or allowlisted or self.backup_imported:
            return ""
        if proof in _LOCK_EXEMPT_PROOFS or proof == "literal_sql_builder":
            return ""
        if table in SQLITE_DANGEROUS_TABLES and table not in (MAIN_TABLES | COVERED_EXTRA_TABLES):
            return (
                "row_backup=not-statically-proven (SQLite table outside DuckDB backup duty; "
                "shape/read-back runtime tests are the evidence scope)"
            )
        return ""


    def contract_problems(
        self, call: ast.Call, function: ast.FunctionDef | ast.AsyncFunctionDef | None,
        table: str, operation: str, proof: str, allowlisted: bool, cli_has: bool,
    ) -> list[str]:
        if not (cli_has or allowlisted or self.backup_imported):
            return []
        function_name = function.name if function is not None else "<module>"
        if proof in _LOCK_EXEMPT_PROOFS:
            return []
        problems: list[str] = []
        if proof not in _SINGLE_STATEMENT_PROOFS:
            problems.extend(self._transaction_problems(call, function_name))
        if self._backup_required(table, proof, cli_has, allowlisted):
            canonical_issues = self._backup_problems(
                call, function_name, table, require_lock=cli_has,
            )
            artifact_ok, artifact_details = self._artifact_problems(call, function_name, table)
            if self.backup_imported:
                # Canonical backup_tables is the declared backup duty.  Its missing-table,
                # wrong-store, lock or path errors must never be erased by an alternate
                # COPY artifact or coverage guard: the canonical snapshot contract still
                # failed.  A clean canonical backup keeps the baseline proof unchanged.
                backup_issues = canonical_issues
            elif artifact_ok:
                backup_issues = []
            else:
                detail = "; ".join(artifact_details)
                backup_issues = [
                    f"missing proven backup (canonical backup_tables or bounded COPY artifact) "
                    f"covering {table} before write at line {call.lineno}"
                    + (f" ({detail})" if detail else ""),
                ]
            problems.extend(backup_issues)
        return list(dict.fromkeys(item for item in problems if item))



def _relative_key(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _indirect_sink_findings(
    tree: ast.Module, path: Path, consts: dict[str, object], aliases: dict[str, str],
    proofs: _WritePathProofs, covered_ids: set[int], existing_lines: set[int],
) -> list[DeleteFinding]:
    """task-203/F4: bounded indirect SQL sink resolution.

    Resolves getattr with a literal sink attribute, literal list/dict containers
    of bound sink methods with literal subscripts, local callable parameters fed
    with a sink bound method by in-file callers, bound-method aliases and
    functools.partial (including sql=/query= keywords).  Unknown receivers,
    mutable/dynamic handlers, budget or cycle exhaustion and unprovable SQL fail
    closed as explicit <dynamic> findings instead of zero findings; a literal
    SQL payload that is proven non-destructive stays silent.
    """
    findings: list[DeleteFinding] = []
    emitted: set[tuple[int, str, str, str]] = set()
    scope_names = ["<module>", *proofs.functions]
    local_assigns = proofs.local_assigns
    call_sites = proofs.call_sites
    parents = proofs.parents
    max_sites = 128

    def _enclosing_call_scope(node: ast.AST) -> str:
        current = parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return current.name
            current = parents.get(id(current))
        return "<module>"

    def _literal_strings(expr: ast.expr | None, scope: str, depth: int = 0) -> list[str] | None:
        if expr is None or depth > 8:
            return None
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return [expr.value]
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for value in expr.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                else:
                    return None
            return ["".join(parts)]
        if isinstance(expr, ast.Name):
            assignments = local_assigns.get(scope, {}).get(expr.id)
            if assignments:
                values: list[str] = []
                for value in assignments:
                    resolved = _literal_strings(value, scope, depth + 1)
                    if resolved is None:
                        return None
                    values.extend(resolved)
                return values
            constant = consts.get(expr.id)
            if isinstance(constant, str):
                return [constant]
            return None
        resolved = _const_value(expr, consts)
        if isinstance(resolved, str):
            return [resolved]
        return None

    def _is_getattr(call_expr: ast.expr) -> bool:
        return isinstance(call_expr, ast.Call) and _call_name(call_expr.func, aliases) == "getattr"

    def _partial_call(call_expr: ast.expr) -> bool:
        if not isinstance(call_expr, ast.Call):
            return False
        name = _call_name(call_expr.func, aliases)
        return name.rsplit(".", 1)[-1] == "partial" and name.endswith("partial")

    def _resolve_sink(
        expr: ast.expr | None, scope: str, seen: frozenset[str] = frozenset(), depth: int = 0,
    ) -> tuple[str, str, ast.expr | None] | None:
        """Return ('sink'|'dynamic', note, pre_bound_sql_expr) or None."""
        if expr is None:
            return None
        if depth > 6:
            return ("dynamic", "alias resolution cycle/depth budget exhausted", None)
        if isinstance(expr, ast.Attribute) and expr.attr in _SQL_SINK_METHODS:
            if isinstance(expr.value, ast.Name) and proofs._is_local_class_instance(expr.value.id, scope):
                return None
            return ("sink", ast.unparse(expr), None)
        if isinstance(expr, ast.Call):
            if _is_getattr(expr):
                if (
                    len(expr.args) == 2 and isinstance(expr.args[1], ast.Constant)
                    and isinstance(expr.args[1].value, str)
                    and expr.args[1].value in _SQL_SINK_METHODS
                ):
                    return ("sink", f"getattr({ast.unparse(expr.args[0])}, {expr.args[1].value!r})", None)
                return ("dynamic", f"getattr without a literal sink attribute: {ast.unparse(expr)}", None)
            if _partial_call(expr):
                if not expr.args:
                    return ("dynamic", f"partial without a target: {ast.unparse(expr)}", None)
                target = _resolve_sink(expr.args[0], scope, seen, depth + 1)
                if target is None:
                    return ("dynamic", f"partial target not a proven SQL sink: {ast.unparse(expr.args[0])}", None)
                if target[0] == "dynamic":
                    return target
                pre_sql: ast.expr | None = None
                if len(expr.args) > 1:
                    pre_sql = expr.args[1]
                else:
                    pre_sql = next(
                        (keyword.value for keyword in expr.keywords if keyword.arg in _SQL_ARGUMENT_KEYWORDS),
                        None,
                    )
                return ("sink", target[1] + " via partial", pre_sql)
        if isinstance(expr, ast.Name):
            for lookup_scope in (scope, "<module>"):
                assignments = local_assigns.get(lookup_scope, {}).get(expr.id)
                if not assignments:
                    continue
                if expr.id in seen:
                    return ("dynamic", f"alias cycle for {expr.id}", None)
                if len(assignments) != 1:
                    return ("dynamic", f"mutable/rebound alias {expr.id}", None)
                return _resolve_sink(assignments[0], lookup_scope, seen | {expr.id}, depth + 1)
        return None

    # container inventory with literal keys/indices and mutation tracking
    containers: dict[str, dict[str, tuple[dict[object, tuple[str, str, ast.expr | None] | None], bool]]] = {
        scope: {} for scope in scope_names
    }
    for scope in scope_names:
        assign_counts: dict[str, int] = {}
        mutated: set[str] = set()
        statements = list(proofs._scope_statements(scope))
        for statement in statements:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(statement, ast.Assign):
                targets, value = list(statement.targets), statement.value
            elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                targets, value = [statement.target], statement.value
            for target in targets:
                if isinstance(target, ast.Name):
                    assign_counts[target.id] = assign_counts.get(target.id, 0) + 1
                elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    mutated.add(target.value.id)
            for node in ast.walk(statement):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {
                        "append", "extend", "insert", "update", "pop", "clear", "remove",
                        "setdefault", "__setitem__", "__delitem__",
                    }
                    and isinstance(node.func.value, ast.Name)
                ):
                    mutated.add(node.func.value.id)
        for statement in statements:
            if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                continue
            target = statement.targets[0] if isinstance(statement, ast.Assign) else statement.target
            value = statement.value
            if not isinstance(target, ast.Name) or value is None:
                continue
            entries: dict[object, tuple[str, str, ast.expr | None] | None] = {}
            if isinstance(value, (ast.List, ast.Tuple)):
                for index, element in enumerate(value.elts):
                    entries[index] = _resolve_sink(element, scope)
            elif isinstance(value, ast.Dict):
                for key, element in zip(value.keys, value.values, strict=True):
                    if key is None:
                        continue
                    if isinstance(key, ast.Constant):
                        entries[key.value] = _resolve_sink(element, scope)
                    else:
                        entries[f"<dynamic:{ast.unparse(key)}>"] = ("dynamic", "dynamic container key", None)
            else:
                continue
            has_sink = any(
                item is not None and item[0] in {"sink", "dynamic"}
                for item in entries.values()
            )
            if not has_sink:
                continue
            is_mutable = (
                assign_counts.get(target.id, 0) != 1 or target.id in mutated
            )
            containers[scope][target.id] = (entries, is_mutable)

    def _emit(
        call: ast.Call, function_name: str, sql_texts: list[str] | None, note: str,
    ) -> None:
        if sql_texts is None:
            key = (id(call), "<dynamic>", "delete", ast.unparse(call))
            if key in emitted:
                return
            emitted.add(key)
            findings.append(DeleteFinding(
                path=path, line=call.lineno, table="<dynamic>",
                function=function_name, sql=ast.unparse(call),
                has_where=False, has_guard=False, allowlisted=False,
                module_call=function_name == "<module>", op="delete",
                evidence=f"indirect_sink:{note}; unknown SQL/callee is rejected",
            ))
            return
        for sql in sql_texts:
            for table, schema, has_where, operation in _dangerous_operations(sql):
                key = (id(call), table, operation, sql)
                if key in emitted:
                    continue
                emitted.add(key)
                findings.append(DeleteFinding(
                    path=path, line=call.lineno, table=table, function=function_name,
                    sql=sql.strip(), has_where=has_where, has_guard=False,
                    allowlisted=False, schema=schema,
                    module_call=function_name == "<module>", op=operation,
                    evidence=f"indirect_sink:{note}",
                ))

    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        if id(call) in covered_ids or call.lineno in existing_lines:
            continue
        function_name = _enclosing_call_scope(call)
        scope = function_name
        sql_expr = _sql_argument_of_call(call)
        handlers: list[tuple[str, str, ast.expr | None, str]] = []
        # 1. getattr(...)(...) direct
        if _is_getattr(call.func):
            getattr_call = call.func
            if (
                len(getattr_call.args) == 2 and isinstance(getattr_call.args[1], ast.Constant)
                and isinstance(getattr_call.args[1].value, str)
                and getattr_call.args[1].value in _SQL_SINK_METHODS
            ):
                handlers.append(("sink", f"getattr({ast.unparse(getattr_call.args[0])}, {getattr_call.args[1].value!r})", sql_expr, f"getattr_literal:{getattr_call.args[1].value}"))
            elif isinstance(getattr_call.args[1] if len(getattr_call.args) > 1 else None, ast.expr):
                resolved_sql = _literal_strings(sql_expr, scope)
                sql_keyword = any(keyword.arg in _SQL_ARGUMENT_KEYWORDS for keyword in call.keywords)
                if resolved_sql is not None and any(_dangerous_operations(item) for item in resolved_sql):
                    handlers.append(("dynamic", "dynamic getattr attribute", None, "getattr_dynamic_attribute"))
                elif sql_keyword and resolved_sql is None:
                    handlers.append(("dynamic", "dynamic getattr attribute with unproven sql= argument", None, "getattr_dynamic_attribute"))
        # 2. container subscript call
        elif isinstance(call.func, ast.Subscript) and isinstance(call.func.value, ast.Name):
            container_name = call.func.value.id
            lookup = None
            for candidate_scope in (scope, "<module>"):
                if container_name in containers.get(candidate_scope, {}):
                    lookup = containers[candidate_scope][container_name]
                    break
            if lookup is not None:
                entries, is_mutable = lookup
                key_expr = call.func.slice
                if is_mutable:
                    if sql_expr is not None or any(k.arg in _SQL_ARGUMENT_KEYWORDS for k in call.keywords):
                        handlers.append(("dynamic", f"mutable container {container_name}", None, "mutable_container_handler"))
                elif isinstance(key_expr, ast.Constant):
                    entry = entries.get(key_expr.value)
                    if entry is not None:
                        effective_sql = entry[2] if entry[2] is not None else sql_expr
                        handlers.append((entry[0], f"{container_name}[{key_expr.value!r}] -> {entry[1]}", effective_sql, "literal_container_sink"))
                else:
                    if sql_expr is not None or any(k.arg in _SQL_ARGUMENT_KEYWORDS for k in call.keywords):
                        handlers.append(("dynamic", f"dynamic subscript on container {container_name}", None, "dynamic_container_subscript"))
        # 3. alias / partial / bound name call
        elif isinstance(call.func, ast.Name):
            name = call.func.id
            resolved = _resolve_sink(call.func, scope)
            if resolved is not None:
                kind, note, pre_sql = resolved
                if kind == "sink":
                    effective_sql = pre_sql if pre_sql is not None else sql_expr
                    handlers.append(("sink", note, effective_sql, "alias_or_partial_sink"))
                else:
                    needs_evidence = any(
                        marker in note
                        for marker in (
                            "getattr without a literal sink attribute",
                            "alias cycle",
                            "mutable/rebound alias",
                            "partial target not a proven SQL sink",
                        )
                    )
                    if not needs_evidence:
                        handlers.append(("dynamic", note, None, "dynamic_alias"))
                    else:
                        resolved_sql = _literal_strings(sql_expr, scope)
                        sql_keyword = any(
                            keyword.arg in _SQL_ARGUMENT_KEYWORDS for keyword in call.keywords
                        )
                        if (
                            resolved_sql is not None
                            and any(_dangerous_operations(item) for item in resolved_sql)
                        ) or (sql_keyword and resolved_sql is None):
                            handlers.append(("dynamic", note, None, "dynamic_alias"))
            else:
                # 4. callable parameter fed by an in-file caller with a sink bound method
                function = proofs.functions.get(scope)
                if function is not None and name in _parameter_names(function):
                    sites = call_sites.get(scope, [])
                    if len(sites) > max_sites:
                        handlers.append(("dynamic", f"call-site budget exceeded for {scope}.{name}", None, "budget_exceeded"))
                    else:
                        sink_sites = []
                        unknown_sites = 0
                        for caller, site_call, bound in sites:
                            present, argument = bound.get(name, (False, None))
                            if not present or argument is None:
                                unknown_sites += 1
                                continue
                            site_resolved = _resolve_sink(argument, caller)
                            if site_resolved is None or site_resolved[0] == "dynamic":
                                unknown_sites += 1
                            else:
                                sink_sites.append((caller, site_call, bound, site_resolved))
                        for caller, site_call, bound, site_resolved in sink_sites:
                            pre_sql = site_resolved[2]
                            argument_expr = pre_sql if pre_sql is not None else sql_expr
                            resolved_values = None
                            if argument_expr is not None:
                                if isinstance(argument_expr, ast.Name) and argument_expr.id in bound:
                                    present, actual = bound[argument_expr.id]
                                    resolved_values = (
                                        _literal_strings(actual, caller) if present and actual is not None else None
                                    )
                                else:
                                    resolved_values = _literal_strings(argument_expr, scope)
                            if resolved_values is None:
                                unknown_sites += 1
                            else:
                                handlers.append((
                                    "sink",
                                    f"callable parameter {scope}.{name} <- {site_resolved[1]} at caller {caller}:{site_call.lineno}",
                                    resolved_values,  # pre-resolved list
                                    "callable_parameter_sink",
                                ))
                        if unknown_sites and not sink_sites:
                            continue
                        if unknown_sites and not handlers:
                            handlers.append(("dynamic", f"callable parameter {scope}.{name} has unproven caller/SQL", None, "callable_parameter_unknown"))
        if not handlers:
            continue
        for kind, note, payload, tag in handlers:
            if kind == "dynamic":
                _emit(call, function_name, None, f"{tag}: {note}")
            elif isinstance(payload, list):
                _emit(call, function_name, payload, f"{tag}: {note}")
            elif payload is None:
                _emit(call, function_name, None, f"{tag}: {note} (SQL argument not proven)")
            else:
                values = _literal_strings(payload, scope)
                if values is None:
                    _emit(call, function_name, None, f"{tag}: {note} (SQL argument not proven)")
                else:
                    _emit(call, function_name, values, f"{tag}: {note}")
    return findings


def _write_enabling_flags(call: ast.Call) -> tuple[bool, bool]:
    """Return (literal_write_flag, unproven_argv) for a module-level call."""
    write_flags = frozenset({
        "--yes", "-y", "--execute", "--confirm", "--confirmation", "yes", "execute", "confirm",
    })
    keywords_write = {"yes", "execute", "confirm", "confirmation"}
    literal_write = False
    unproven = False
    for argument in call.args:
        if isinstance(argument, (ast.List, ast.Tuple, ast.Set)):
            for element in argument.elts:
                if isinstance(element, ast.Constant) and isinstance(element.value, str):
                    token = element.value.split("=", 1)[0].strip()
                    if token in write_flags:
                        literal_write = True
                else:
                    unproven = True
        elif isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            if argument.value.split("=", 1)[0].strip() in write_flags:
                literal_write = True
        elif isinstance(argument, ast.Constant) and argument.value is None:
            continue
        else:
            unproven = True
    for keyword in call.keywords:
        if keyword.arg in keywords_write:
            if isinstance(keyword.value, ast.Constant):
                if bool(keyword.value.value):
                    literal_write = True
            else:
                unproven = True
        elif keyword.arg == "dry_run":
            if isinstance(keyword.value, ast.Constant) and keyword.value.value is False:
                literal_write = True
            elif not isinstance(keyword.value, ast.Constant):
                unproven = True
        elif keyword.arg in {"argv", "args"} and not isinstance(
            keyword.value, (ast.List, ast.Tuple, ast.Constant),
        ):
            unproven = True
    return literal_write, unproven


def scan_script(path: Path, *, root: Path) -> list[DeleteFinding]:
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError) as error:
        raise ValueError(f"cannot parse {path}: {error}") from error
    aliases = _aliases(tree)
    consts = _module_constants(tree)
    helper_trusted, helper_identity_note = _helper_identity_status(path, root, tree)
    guard_helpers = _guard_helper_functions(tree, consts)
    none_rejecting = _none_rejecting_functions(tree)
    imported_guards, guard_dependency_problem = _imported_guard_functions_ex(tree)
    if not helper_trusted:
        imported_guards = frozenset()
        guard_dependency_problem = ""
    quoted_helpers = _quoted_identifier_helpers(tree)
    dispatch_targets = _dispatch_targets(tree)
    connectors = _connector_summaries(tree, aliases)
    fresh_connections = _fresh_destinations(tree, connectors, aliases)
    visitor = _DeleteCallVisitor(aliases, consts, quoted_helpers, dispatch_targets)
    provenance = _LiteralSqlProvenance(tree, consts, aliases)
    visitor.literal_provenance = provenance
    visitor.quoted_wrappers = _quoted_wrapper_helpers(tree)
    visitor.finite_literal_functions = _finite_literal_functions(tree)
    visitor.readonly_sql_parameters = provenance.readonly_parameters()
    if helper_trusted:
        for function_id, parameters in _coverage_helper_readonly_parameters(tree, consts).items():
            visitor.readonly_sql_parameters.setdefault(function_id, set()).update(parameters)
    visitor.readonly_connections = _ReadOnlyConnections(tree, aliases)
    visitor.tree = tree
    visitor.visit(tree)
    helper_file_trusted = helper_trusted and _helper_like_tree(tree, path)
    has_dynamic_marked = any(
        _DYNAMIC_FRAGMENT_SENTINEL.lower() in value.lower()
        for values in visitor.dynamic_sql_values.values()
        for value in values
    )
    tainted_call_ids = _tainted_sql_call_ids(tree) if has_dynamic_marked else set()
    overlays = _collect_proof_overlays(tree, path, root) if helper_trusted else {}
    cli_audit = _analyze_cli(tree, aliases)
    lock_analysis = _WriterLockAnalysis(tree, aliases, trusted_helper=helper_trusted)
    guard_maps: dict[int, _GuardFacts] = {}

    def guards_for(function: ast.FunctionDef | ast.AsyncFunctionDef | None) -> _GuardFacts:
        if function is None:
            return _EMPTY_GUARD_FACTS
        return guard_maps.setdefault(
            id(function), _guard_map(
                function, aliases, consts, guard_helpers, none_rejecting,
                cli_audit.parser_flags.get(function.name, {}),
                imported_guards, lock_analysis.with_locks, cli_audit.helper_flags,
                lock_analysis.lock_items,
            )
        )

    direct: list[
        tuple[ast.Call, ast.FunctionDef | None, str, bool, str, str, str, str]
    ] = []
    dynamic_function_names: set[str] = set()
    for call, function, sql_values in visitor.calls:
        readonly_kind = visitor.readonly_execute_calls.get(id(call), "")
        if id(call) in visitor._unknown_sql:
            direct.append((call, function, "?", False, "delete", "<dynamic>", "", readonly_kind))
            continue
        if readonly_kind and sql_values == ["?"]:
            # Keep the engine-enforced capability visible instead of silently
            # dropping an unknown statement.
            direct.append((call, function, "?", False, "delete", "<dynamic>", "", readonly_kind))
            continue
        marked_values = visitor.dynamic_sql_values.get(id(call), sql_values)
        for sql_index, sql in enumerate(sql_values):
            operations = _dangerous_operations(sql)
            marked = marked_values[sql_index] if sql_index < len(marked_values) else sql
            if (
                not operations
                and not helper_file_trusted
                and _DYNAMIC_FRAGMENT_SENTINEL.lower() in marked.lower()
            ):
                tainted = id(call) in tainted_call_ids
                function_name = getattr(function, "name", "")
                if function is None:
                    # True module-level / import-time dynamic SQL: unconditional violation.
                    operations = [("<dynamic>", "", False, "execute")]
                elif function_name == "<entrypoint>":
                    # if __name__ block: same taint rule as inside a function.
                    if tainted or _dynamic_cte_prefix_unsafe(marked):
                        operations = [("<dynamic>", "", False, "execute")]
                else:
                    dynamic_function_names.add(function_name)
                    if tainted or _dynamic_cte_prefix_unsafe(marked):
                        operations = [("<dynamic>", "", False, "execute")]
            for table, schema, has_where, operation in operations:
                effective_readonly = readonly_kind
                if effective_readonly.startswith("sqlite") and not (
                    schema in {"", "main"} and table != "<dynamic>"
                ):
                    # SQLite mode=ro protects one database file; a non-primary
                    # schema (or an unproven target) is not covered by it.
                    effective_readonly = ""
                direct.append(
                    (call, function, sql, has_where, operation, table, schema, effective_readonly)
                )

    if dynamic_function_names:
        callees_by_caller: dict[str, set[str]] = {}
        for _call, caller, callee in visitor.all_calls:
            callees_by_caller.setdefault(caller, set()).add(callee.rsplit(".", 1)[-1])
        reachable = set(dynamic_function_names)
        changed_graph = True
        while changed_graph:
            changed_graph = False
            for caller, callees in callees_by_caller.items():
                if caller in {"<module>", "<entrypoint>"}:
                    continue
                if callees & reachable and caller not in reachable:
                    reachable.add(caller)
                    changed_graph = True
        module_top_flagged: set[int] = set()
        for call, caller, callee in visitor.all_calls:
            if caller != "<module>":
                continue
            if callee.rsplit(".", 1)[-1] in reachable:
                direct.append((call, None, "?", False, "execute", "<dynamic>", "", ""))
                module_top_flagged.add(id(call))

        # task-276: module-top (non-if __name__) callback family, without an
        # API allowlist.  Any function reference passed as an argument/keyword/
        # receiver to a module-top call is treated as reachable.  Resolve local
        # assignment aliases, literal containers (cbs[0]), object attributes
        # (h.cb) and lambda/partial bodies by AST recursion.
        def _is_main_guard_if(node: ast.AST) -> bool:
            return isinstance(node, ast.If) and any(
                isinstance(item, ast.Constant) and item.value == "__main__" for item in ast.walk(node.test)
            )

        module_nodes: list[ast.AST] = []

        def _collect_module_nodes(node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if _is_main_guard_if(child):
                    continue
                module_nodes.append(child)
                _collect_module_nodes(child)

        _collect_module_nodes(tree)
        alias_values: dict[str, ast.expr] = {}
        attr_values: dict[tuple[str, ...], ast.expr] = {}

        def _attr_path(expr: ast.AST) -> tuple[str, ...] | None:
            if isinstance(expr, ast.Name):
                return (expr.id,)
            if isinstance(expr, ast.Attribute):
                base_path = _attr_path(expr.value)
                if base_path is not None:
                    return (*base_path, expr.attr)
            return None

        for node in module_nodes:
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
                value = node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
                value = node.value
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    alias_values[target.id] = value
                elif isinstance(target, ast.Attribute):
                    node_path = _attr_path(target)
                    if node_path is not None:
                        attr_values[node_path] = value

        # task-278: simple class-level attribute aliases (class C: cb = run;
        # C.cb()).  Only literal function references are mapped.
        for cls in ast.walk(tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            for stmt in cls.body:
                if isinstance(stmt, ast.Assign):
                    for class_target in stmt.targets:
                        if isinstance(class_target, ast.Name):
                            attr_values[(cls.name, class_target.id)] = stmt.value
                elif (
                    isinstance(stmt, ast.AnnAssign) and stmt.value is not None
                    and isinstance(stmt.target, ast.Name)
                ):
                    attr_values[(cls.name, stmt.target.id)] = stmt.value

        def _function_scope_nodes(fn: ast.AST):
            stack = list(ast.iter_child_nodes(fn))
            while stack:
                child = stack.pop()
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                yield child
                stack.extend(ast.iter_child_nodes(child))

        function_returns: dict[str, list[ast.expr]] = {}
        function_local_aliases: dict[str, dict[str, ast.expr]] = {}
        function_defaults: dict[str, list[ast.expr]] = {}
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            local: dict[str, ast.expr] = {}
            for child in _function_scope_nodes(fn):
                if isinstance(child, ast.Return) and child.value is not None:
                    function_returns.setdefault(fn.name, []).append(child.value)
                elif isinstance(child, ast.Assign):
                    for target in child.targets:
                        if isinstance(target, ast.Name):
                            local[target.id] = child.value
                elif (
                    isinstance(child, ast.AnnAssign) and child.value is not None
                    and isinstance(child.target, ast.Name)
                ):
                    local[child.target.id] = child.value
            function_local_aliases.setdefault(fn.name, local)
            defaults: list[ast.expr] = list(fn.args.defaults) + [
                default for default in fn.args.kw_defaults if default is not None
            ]
            if defaults:
                function_defaults.setdefault(fn.name, []).extend(defaults)

        def _select_data(data, slice_node: ast.AST) -> list[ast.expr]:
            kind, items = data
            if kind == "seq":
                if isinstance(slice_node, ast.Constant) and isinstance(slice_node.value, int):
                    index = slice_node.value
                    if -len(items) <= index < len(items):
                        return [items[index]]
                    return []
                return list(items)
            if isinstance(slice_node, ast.Constant):
                selected = [
                    value for key, value in items
                    if isinstance(key, ast.Constant) and key.value == slice_node.value
                ]
                if selected:
                    return selected
            return [value for _key, value in items]

        def _literal_data(
            expr: ast.AST, seen: frozenset[str] = frozenset(),
            locals_map: dict[str, ast.expr] | None = None,
        ):
            if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
                return ("seq", list(expr.elts))
            if isinstance(expr, ast.Dict):
                return ("dict", list(zip(expr.keys, expr.values, strict=True)))
            if isinstance(expr, ast.Name):
                if expr.id in seen:
                    return None
                local_value = (locals_map or {}).get(expr.id)
                if local_value is not None:
                    return _literal_data(local_value, seen | {expr.id}, locals_map)
                value = alias_values.get(expr.id)
                if value is not None:
                    return _literal_data(value, seen | {expr.id}, locals_map)
                return None
            if isinstance(expr, ast.Subscript):
                data = _literal_data(expr.value, seen, locals_map)
                if data is None:
                    return None
                selected = _select_data(data, expr.slice)
                if len(selected) == 1:
                    selected_data = _literal_data(selected[0], seen, locals_map)
                    if selected_data is not None:
                        return selected_data
                return ("seq", selected) if selected else None
            return None

        # task-278: apply module-top subscript assignments, tuple/list unpack
        # and simple for-loop iteration to the static callback environment.
        def _const_index(node: ast.AST):
            if isinstance(node, ast.Constant):
                return node.value
            return None

        for node in module_nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, (ast.Tuple, ast.List)):
                        data = _literal_data(node.value)
                        if data is None or data[0] != "seq":
                            continue
                        elements = data[1]
                        for index, target_item in enumerate(target.elts):
                            if isinstance(target_item, ast.Name) and index < len(elements):
                                alias_values[target_item.id] = elements[index]
                            elif (
                                isinstance(target_item, ast.Starred)
                                and isinstance(target_item.value, ast.Name)
                            ):
                                rest = elements[index:]
                                alias_values[target_item.value.id] = ast.List(
                                    elts=list(rest), ctx=ast.Load()
                                )
                    elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                        container_value = alias_values.get(target.value.id)
                        key = _const_index(target.slice)
                        if isinstance(container_value, ast.Dict) and key is not None:
                            replaced = False
                            for index, dict_key in enumerate(container_value.keys):
                                if isinstance(dict_key, ast.Constant) and dict_key.value == key:
                                    container_value.values[index] = node.value
                                    replaced = True
                                    break
                            if not replaced:
                                container_value.keys.append(ast.Constant(value=key))
                                container_value.values.append(node.value)
                        elif isinstance(container_value, (ast.List, ast.Tuple)) and isinstance(key, int):
                            if -len(container_value.elts) <= key < len(container_value.elts):
                                container_value.elts[key] = node.value
            elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
                data = _literal_data(node.iter)
                if data is not None and data[0] == "seq" and data[1]:
                    alias_values[node.target.id] = data[1][0]

        def _resolve_cb_ref(
            expr: ast.AST, seen: frozenset[str] = frozenset(),
            locals_map: dict[str, ast.expr] | None = None,
        ) -> set[str]:
            if isinstance(expr, ast.Name):
                out: set[str] = set()
                if expr.id in reachable:
                    out.add(expr.id)
                if expr.id in seen:
                    return out
                local_value = (locals_map or {}).get(expr.id)
                value = local_value if local_value is not None else alias_values.get(expr.id)
                if value is not None and not isinstance(value, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
                    out |= _resolve_cb_ref(value, seen | {expr.id}, locals_map)
                return out
            if isinstance(expr, ast.Attribute):
                out = set()
                if expr.attr in reachable:
                    out.add(expr.attr)
                attr_chain = _attr_path(expr)
                if attr_chain is not None and attr_chain in attr_values and attr_chain not in seen:
                    out |= _resolve_cb_ref(attr_values[attr_chain], seen | {attr_chain}, locals_map)
                return out
            if isinstance(expr, ast.Subscript):
                data = _literal_data(expr.value, frozenset(), locals_map)
                if data is None:
                    return set()
                out = set()
                for element in _select_data(data, expr.slice):
                    out |= _resolve_cb_ref(element, seen, locals_map)
                return out
            if isinstance(expr, ast.Call):
                out = set()
                func = expr.func
                if (
                    isinstance(func, ast.Attribute) and func.attr == "get"
                    and expr.args
                ):
                    data = _literal_data(func.value, frozenset(), locals_map)
                    if data is not None and data[0] == "dict":
                        for value in _select_data(data, expr.args[0]):
                            out |= _resolve_cb_ref(value, seen, locals_map)
                        return out
                if isinstance(func, ast.Name):
                    target = func.id
                    if target not in function_returns:
                        alias_value = alias_values.get(target)
                        if alias_value is None and locals_map:
                            alias_value = locals_map.get(target)
                        if isinstance(alias_value, ast.Name):
                            target = alias_value.id
                    marker = f"fn:{target}"
                    if target in function_returns and marker not in seen:
                        local = function_local_aliases.get(target, {})
                        for value in function_returns[target]:
                            out |= _resolve_cb_ref(value, seen | {marker}, local)
                if isinstance(func, ast.Lambda):
                    out |= _resolve_cb_ref(func.body, seen, locals_map)
                return out
            out = set()
            for child in ast.iter_child_nodes(expr):
                out |= _resolve_cb_ref(child, seen, locals_map)
            return out

        for call, caller, callee in visitor.all_calls:
            if caller != "<module>" or id(call) in module_top_flagged:
                continue
            callback_refs: set[str] = set()
            for argument in [*call.args, *(keyword.value for keyword in call.keywords)]:
                callback_refs |= _resolve_cb_ref(argument)
            func = call.func
            callback_refs |= _resolve_cb_ref(func)
            callee_name = callee.rsplit(".", 1)[-1]
            for default_expr in function_defaults.get(callee_name, []):
                callback_refs |= _resolve_cb_ref(default_expr)
            if callback_refs:
                direct.append((call, None, "?", False, "execute", "<dynamic>", "", ""))
                module_top_flagged.add(id(call))

    public_functions = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    unsafe: set[str] = set()
    for call, function, _sql, _where, _op, table, _schema, readonly_kind in direct:
        if function is None or guards_for(function).get(id(call), False):
            continue
        if readonly_kind:
            continue
        call_overlays = [item for item in overlays.get(id(call), []) if item.covered]
        if call_overlays and all(item.proof in _SAFE_PROOFS for item in call_overlays):
            continue
        if table.startswith(_DERIVED_PREFIX) and operation == "drop" and _module_registry_authorized(tree, aliases):
            continue
        receiver = call.func.value.id if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) else ""
        if f"{function.name}.{receiver}" in fresh_connections and (
            table != "raw_response_archive_partitions" or id(call) in visitor.archive_sources
        ):
                continue
        unsafe.add(function.name)

    call_records: list[tuple[str, str, bool]] = []
    call_facts_records: list[tuple[ast.Call, str, str, frozenset[str], bool]] = []
    for call, caller, callee in visitor.all_calls:
        caller_function = visitor.functions.get(caller) if caller != "<module>" else None
        facts = guards_for(caller_function) if caller_function is not None else _EMPTY_GUARD_FACTS
        guarded = facts.call_guards.get(id(call), False)
        call_records.append((caller, callee.rsplit(".", 1)[-1], guarded))
        call_facts_records.append((
            call, caller, callee.rsplit(".", 1)[-1],
            facts.call_kinds.get(id(call), frozenset()),
            facts.call_lock.get(id(call), False),
        ))

    changed = True
    while changed:
        changed = False
        for caller, callee, guarded in call_records:
            if not guarded and callee in unsafe and caller in public_functions and caller not in unsafe:
                unsafe.add(caller)
                changed = True

    # A subscript dispatch such as ``importers[table](...)`` can reach any
    # module-local command; propagate the caller's dominating facts to every
    # public function so guard coverage is not lost at the dynamic edge.
    for call, caller, _callee in visitor.all_calls:
        if not isinstance(call.func, ast.Subscript) or caller == "<module>":
            continue
        caller_function = visitor.functions.get(caller)
        facts = guards_for(caller_function) if caller_function is not None else _EMPTY_GUARD_FACTS
        kinds = facts.call_kinds.get(id(call), frozenset())
        lock = facts.call_lock.get(id(call), False)
        for function_name in public_functions:
            call_facts_records.append((call, caller, function_name, kinds, lock))

    caller_kinds: dict[str, frozenset[str]] = {}
    caller_locks: dict[str, bool] = {}
    for _ in range(12):
        changed = False
        for function_name in public_functions:
            sites = [
                (caller, kinds, lock)
                for _call, caller, callee, kinds, lock in call_facts_records
                if callee == function_name and caller != "<module>"
            ]
            if not sites:
                continue
            common_kinds: frozenset[str] | None = None
            common_lock = True
            for caller, kinds, lock in sites:
                effective_kinds = kinds | caller_kinds.get(caller, frozenset())
                effective_lock = lock or caller_locks.get(caller, False)
                common_kinds = effective_kinds if common_kinds is None else (common_kinds & effective_kinds)
                common_lock = common_lock and effective_lock
            new_kinds = common_kinds or frozenset()
            if caller_kinds.get(function_name) != new_kinds:
                caller_kinds[function_name] = new_kinds
                changed = True
            if caller_locks.get(function_name) != common_lock:
                caller_locks[function_name] = common_lock
                changed = True
        if not changed:
            break

    top_functions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    def _dominated(call: ast.Call, function_name: str) -> bool:
        function = top_functions.get(function_name)
        facts = guards_for(function) if function is not None else _EMPTY_GUARD_FACTS
        return bool(facts.call_lock.get(id(call), False)) or bool(caller_locks.get(function_name, False))

    write_proofs = _WritePathProofs(tree, consts, aliases, lock_analysis, _dominated)
    if not helper_trusted:
        write_proofs.backup_imported = False
    confirm_used = bool(imported_guards)
    confirm_used = bool(imported_guards) or bool(guard_dependency_problem)

    def _contains_yes_negation(node: ast.AST) -> bool:
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            operand = node.operand
            if isinstance(operand, ast.Name) and operand.id == "yes":
                return True
            if isinstance(operand, ast.Attribute) and operand.attr == "yes":
                return True
        return any(_contains_yes_negation(child) for child in ast.iter_child_nodes(node))

    has_yes_guard_syntax = any(
        isinstance(node, ast.If) and _contains_yes_negation(node.test)
        for node in ast.walk(tree)
    )

    def _protected_lock_problems() -> list[str]:
        problems: list[str] = []
        # The optional/conditional lock owner (history/liability) keeps its
        # pre-lock backup as an accepted design: the caller path for the
        # writer lock is proven, and the database write itself is under it.
        # A direct exclusive_update owner (rebuild/repair/revert) has no such
        # exception: moving init/backup/transaction outside the lock is a gap.
        conditional_owners = set(lock_analysis.cond_locks)
        for call, function_name, label in lock_analysis.protected_calls():
            if label == "backup" and function_name in conditional_owners:
                continue
            function = top_functions.get(function_name)
            facts = guards_for(function) if function is not None else _EMPTY_GUARD_FACTS
            internal_lock = facts.call_lock.get(id(call), False)
            if not (internal_lock or caller_locks.get(function_name, False)):
                problems.append(
                    f"{label}@line {call.lineno} in {function_name or '<module>'} is not dominated by writer lock"
                )
        return problems

    coverage_problems = _protected_lock_problems() if cli_audit.has_cli else []
    protected_labels = frozenset(
        label for _call, _function, label in lock_analysis.protected_calls()
    )

    def _is_allowlisted(file_path: Path, table: str, operation: str) -> bool:
        # The allowlist authorizes only the real whole-table DELETE reload;
        # DROP/TRUNCATE/UPDATE against the same table must stay violations, and
        # the allowlisted reload still has to prove backup + transaction below.
        if operation != "delete":
            return False
        return f"{_relative_key(file_path, root)}:{table}" in FULL_TABLE_RELOAD_ALLOWLIST

    def _contract_problem(
        proof: str, kinds: frozenset[str], has_lock: bool, requires_lock: bool,
        *, allowlisted: bool = False, extra_problems: list[str] | None = None,
    ) -> str:
        problems: list[str] = []
        if guard_dependency_problem:
            problems.append(guard_dependency_problem)
        if allowlisted:
            if "backup" not in protected_labels:
                problems.append("allowlisted full-table reload requires a real backup_tables call")
            if "transaction" not in protected_labels:
                problems.append("allowlisted full-table reload requires a real transaction() write scope")
        if extra_problems:
            problems.extend(extra_problems)
        if not requires_lock:
            return "; ".join(dict.fromkeys(item for item in problems if item))
        problems.extend(cli_audit.problems)
        problems.extend(lock_analysis.problems)
        if confirm_used and "yes" not in cli_audit.declared_fields:
            problems.append("missing --yes write switch (canonical confirm_destructive requires it)")
        if (
            "yes" in cli_audit.write_fields and "yes" not in kinds
            and not (
                confirm_used and "dry_run" in cli_audit.declared_fields
                and not has_yes_guard_syntax
            )
        ):
            problems.append("missing dominating --yes/dry-run gate")
        if "execute" in cli_audit.write_fields and "execute" not in kinds:
            problems.append("missing dominating --execute gate")
        if cli_audit.confirm_flag and "confirmation" not in kinds:
            problems.append("missing dominating explicit confirmation token gate")
        if confirm_used and "confirm_destructive" not in kinds:
            problems.append("missing dominating canonical confirm_destructive gate")
        if (
            not cli_audit.write_fields and not cli_audit.confirm_flag
            and "dry_run" not in cli_audit.declared_fields
            and not (kinds & {"yes", "execute", "dry_run"})
        ):
            problems.append("missing explicit dry-run/write confirmation gate")
        if not has_lock:
            problems.append("missing writer lock: no dominating canonical exclusive_update with validated DB path")
        problems.extend(coverage_problems)
        return "; ".join(dict.fromkeys(item for item in problems if item))

    def _effective_facts(call: ast.Call, function: ast.FunctionDef | None) -> tuple[
        str, bool, bool, frozenset[str], bool, bool, bool, bool, bool
    ]:
        function_name = function.name if function is not None else "<module>"
        facts = guards_for(function) if function is not None else _EMPTY_GUARD_FACTS
        internal_kinds = facts.call_kinds.get(id(call), frozenset())
        internal_lock = facts.call_lock.get(id(call), False)
        kinds = internal_kinds | caller_kinds.get(function_name, frozenset())
        has_lock = internal_lock or caller_locks.get(function_name, False)
        has_confirm = bool(kinds)
        # ``has_guard`` keeps its historical confirmation meaning; the writer
        # lock is a separate fact (``has_lock``) so deleting a confirmation
        # gate is visible even when the lock remains in place.
        has_guard = has_confirm
        internal_guard = bool(internal_kinds)
        return (
            function_name, internal_kinds, internal_lock, kinds,
            has_confirm, has_lock, has_guard, internal_guard, internal_lock,
        )

    def _lock_evidence(function_name: str, internal_lock: bool) -> str:
        if not internal_lock:
            return "lock:all_call_sites"
        matching = [
            site for site in lock_analysis.lock_sites
            if site.startswith(function_name + ":")
        ]
        return "lock:dominates" + (f":{matching[0]}" if matching else "")

    findings: list[DeleteFinding] = []
    for call, function, sql, has_where, operation, table, schema, readonly_kind in direct:
        (
            function_name, internal_kinds, internal_lock, kinds, has_confirm,
            has_lock, has_guard, internal_guard, _,
        ) = _effective_facts(call, function)
        if readonly_kind:
            has_guard = True
        overlay_items = overlays.get(id(call), [])
        covered_overlays = [item for item in overlay_items if item.covered]
        if covered_overlays:
            for overlay in covered_overlays:
                finding_table = overlay.table or table
                finding_op = overlay.op or operation
                finding_where = has_where if overlay.has_where is None else overlay.has_where
                finding_sql = overlay.sql or sql
                evidence_parts: list[str] = []
                if internal_guard:
                    evidence_parts.append("guard:dominates")
                elif has_guard:
                    evidence_parts.append("guard:all_call_sites")
                if has_lock:
                    evidence_parts.append(_lock_evidence(function_name, internal_lock))
                if kinds:
                    evidence_parts.append("confirm=" + ",".join(sorted(kinds)))
                if overlay.evidence:
                    evidence_parts.append(overlay.evidence)
                finding_allowlisted = _is_allowlisted(path, finding_table, finding_op)
                requires_lock = cli_audit.has_cli and overlay.proof not in _LOCK_EXEMPT_PROOFS
                extra_problems = write_proofs.contract_problems(
                    call, function, finding_table, finding_op, overlay.proof,
                    finding_allowlisted, cli_audit.has_cli,
                )
                scope_note = write_proofs.backup_scope_note(
                    finding_table, overlay.proof, cli_audit.has_cli, finding_allowlisted,
                )
                if scope_note:
                    evidence_parts.append(scope_note)
                contract = _contract_problem(
                    overlay.proof, kinds, has_lock, requires_lock, allowlisted=finding_allowlisted,
                    extra_problems=extra_problems,
                )
                findings.append(DeleteFinding(
                    path=path, line=call.lineno, table=finding_table,
                    function=function_name, sql=finding_sql.strip(),
                    has_where=finding_where, has_guard=has_guard,
                    allowlisted=finding_allowlisted,
                    schema=schema, module_call=False, op=finding_op,
                    proof=overlay.proof, evidence=";".join(evidence_parts),
                    proof_status=overlay.proof_status,
                    proof_owners=overlay.proof_owners,
                    coverage_kind=overlay.coverage_kind,
                    rejections=overlay.rejections,
                    has_lock=has_lock,
                    requires_lock=requires_lock,
                    contract_problem=contract,
                    lock_evidence=_lock_evidence(function_name, internal_lock) if has_lock else "",
                ))
            continue
        rejected_overlays = [item for item in overlay_items if not item.covered]
        proof = ""
        evidence_parts = []
        if readonly_kind:
            proof = "readonly_connection"
            has_guard = True
            evidence_parts.append(f"readonly_connection:{readonly_kind}")
        receiver = call.func.value.id if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) else ""
        if not readonly_kind and f"{function_name}.{receiver}" in fresh_connections and (
            table != "raw_response_archive_partitions" or id(call) in visitor.archive_sources
        ):
                proof = "fresh_destination"
                has_guard = True
                evidence_parts.append(
                    "fresh_destination:refused_existing_destination+connector_uses_dest+parameter_identity"
                )
        if table.startswith(_DERIVED_PREFIX) and not readonly_kind:
            suffix = str(visitor.sql_identifier_proofs.get(id(call), {}).get("suffix", ""))
            proof_info = visitor.sql_identifier_proofs.get(id(call), {})
            registry = _module_registry_authorized(tree, aliases)
            if operation != "drop":
                has_guard = False
            if proof_info and registry:
                proof = "quoted_identifier+authorized_registry"
                evidence_parts.append(
                    f"identifier:{proof_info.get('helper')}:escaped; suffix:{suffix}; registry:{registry}; rejects None before DDL"
                )
            else:
                has_guard = False
                evidence_parts.append("identifier:unproven")
            table = "<derived>"
        if internal_guard:
            evidence_parts.append("guard:dominates")
        elif has_guard:
            evidence_parts.append("guard:all_call_sites")
        if has_lock:
            evidence_parts.append(_lock_evidence(function_name, internal_lock))
        if kinds:
            evidence_parts.append("confirm=" + ",".join(sorted(kinds)))
        if function is None:
            evidence_parts.append("module-level")
        for rejected in rejected_overlays:
            if rejected.evidence:
                evidence_parts.append(rejected.evidence)
        requires_lock = cli_audit.has_cli and proof not in _LOCK_EXEMPT_PROOFS
        allowlisted = _is_allowlisted(path, table, operation)
        extra_problems = write_proofs.contract_problems(
            call, function, table, operation, proof, allowlisted, cli_audit.has_cli,
        )
        scope_note = write_proofs.backup_scope_note(
            table, proof, cli_audit.has_cli, allowlisted,
        )
        if scope_note:
            evidence_parts.append(scope_note)
        contract = _contract_problem(
            proof, kinds, has_lock, requires_lock, allowlisted=allowlisted,
            extra_problems=extra_problems,
        )
        if (
            operation in {"insert", "replace"}
            and table == "<dynamic>"
            and function is not None
            and has_guard
            and write_proofs.backup_imported
        ):
            # Dynamic restore target set (tables from backup plan): canonical
            # backup_tables cannot enumerate it statically; guard + caller lock /
            # backup duty remain the boundary.  Ordinary dynamic inserts follow the
            # full static INSERT contract and stay red when lock/tx is missing.
            contract = ""
            requires_lock = False
            evidence_parts.append(
                "restore_boundary: dynamic table set from backup plan; canonical backup/lock duty at caller"
            )
        findings.append(DeleteFinding(
            path=path, line=call.lineno, table=table, function=function_name,
            sql=sql.strip(), has_where=has_where, has_guard=has_guard,
            allowlisted=allowlisted,
            schema=schema, module_call=function is None, op=operation, proof=proof,
            evidence=";".join(evidence_parts),
            proof_status=rejected_overlays[0].proof_status if rejected_overlays else "",
            proof_owners=rejected_overlays[0].proof_owners if rejected_overlays else "",
            coverage_kind=rejected_overlays[0].coverage_kind if rejected_overlays else "",
            rejections=rejected_overlays[0].rejections if rejected_overlays else "",
            has_lock=has_lock,
            requires_lock=requires_lock,
            contract_problem=contract,
            lock_evidence=_lock_evidence(function_name, internal_lock) if has_lock else "",
        ))

    for call, function in visitor.sqlite_other_db_calls:
        findings.append(DeleteFinding(
            path=path, line=call.lineno, table="<dynamic>",
            function=function.name if function is not None else "<module>",
            sql=ast.unparse(call), has_where=False, has_guard=False,
            allowlisted=False, module_call=False, op="attach",
            evidence=(
                "readonly_connection:sqlite mode=ro covers only the primary "
                "database; ATTACH/DETACH targets another file or schema"
            ),
        ))

    write_reachers: set[str] = set()
    for _call, function, _sql, _where, _op, _table, _schema, readonly_kind in direct:
        if function is not None and not readonly_kind:
            write_reachers.add(function.name)
    for _ in range(8):
        changed_reach = False
        for _call, caller, callee_name in visitor.all_calls:
            short = callee_name.rsplit(".", 1)[-1]
            if short in write_reachers and caller in top_functions and caller not in write_reachers:
                write_reachers.add(caller)
                changed_reach = True
        for target_name in list(write_reachers):
            for caller, _site_call, _bound in write_proofs.call_sites.get(target_name, []):
                if caller in top_functions and caller not in write_reachers:
                    write_reachers.add(caller)
                    changed_reach = True
        if not changed_reach:
            break

    for call in visitor.module_calls:
        names = {_call_name(call, aliases).rsplit(".", 1)[-1], *_callee_basenames(call, aliases)}
        if _is_dangerous_factory(_call_name(call, aliases)) or names & unsafe:
            findings.append(DeleteFinding(
                path=path, line=call.lineno, table="<connection>", function="<module>",
                sql=ast.unparse(call), has_where=False, has_guard=False,
                allowlisted=False, module_call=True, op="call",
                evidence="module-level destructive call",
            ))
            continue
        reachable = sorted(names & write_reachers)
        if not reachable:
            continue
        literal_write, unproven = _write_enabling_flags(call)
        parser_backed = all(name in cli_audit.parser_flags for name in reachable)
        if literal_write or unproven or not parser_backed:
            reasons: list[str] = []
            if literal_write:
                reasons.append("write-enabling literal argv")
            if unproven:
                reasons.append("unproven/non-literal argv")
            if not parser_backed and not (literal_write or unproven):
                reasons.append("non-CLI write-reaching call")
            findings.append(DeleteFinding(
                path=path, line=call.lineno, table="<module-call>", function="<module>",
                sql=ast.unparse(call), has_where=False, has_guard=False,
                allowlisted=False, module_call=True, op="call",
                evidence=(
                    f"module-level call to write-reaching function(s) {reachable} outside "
                    f"if __name__ == '__main__': {', '.join(reasons) or 'import-time write'}"
                ),
            ))
    for call in visitor.entrypoint_calls:
        callees = set(_callee_basenames(call, aliases))
        has_guard = guards_for(visitor.entrypoint).get(id(call), False)
        if (callees & unsafe) and not has_guard:
            findings.append(DeleteFinding(
                path=path, line=call.lineno, table="<entrypoint>", function="<entrypoint>",
                sql=ast.unparse(call), has_where=False, has_guard=False,
                allowlisted=False, module_call=True, op="call",
                evidence=f"unguarded destructive dispatch: {sorted(callees & unsafe)}",
            ))
    covered_ids = (
        {id(call) for call, _function, _values in visitor.calls}
        | set(visitor._unknown_sql)
        | {id(call) for call, _function in visitor.sqlite_other_db_calls}
    )
    existing_lines = {finding.line for finding in findings}
    findings.extend(_indirect_sink_findings(
        tree, path, consts, aliases, write_proofs, covered_ids, existing_lines,
    ))
    findings.extend(_coverage_cross_file_findings(tree, path, root))
    if not helper_trusted:
        findings.append(DeleteFinding(
            path=path, line=1, table="<helper-integrity>", function="",
            sql="canonical _maintenance_safety.py identity", has_where=False,
            has_guard=False, allowlisted=False, module_call=True, op="guard",
            evidence=helper_identity_note,
        ))
    return sorted(findings, key=lambda finding: (finding.line, finding.table, finding.sql))


def _callee_basenames(call: ast.Call, aliases: dict[str, str]) -> set[str]:
    name = _call_name(call, aliases)
    if name.endswith(".func"):
        return set()
    return {name.rsplit(".", 1)[-1]}


def _is_dangerous_factory(name: str) -> bool:
    return name.rsplit(".", 1)[-1] in _DANGEROUS_FACTORY_NAMES


def _manifest_key_source(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript):
        return isinstance(node.value, ast.Name) and isinstance(node.slice, ast.Constant) and node.slice.value == "tables"
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "keys":
            return _manifest_key_source(node.func.value)
        if len(node.args) == 1 and isinstance(node.func, ast.Name) and node.func.id == "set":
            value = node.args[0]
            if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
                value = value.values[0]
            if isinstance(value, ast.Subscript):
                return _manifest_key_source(value)
            return (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                and value.func.attr == "get" and value.args
                and isinstance(value.args[0], ast.Constant) and value.args[0].value == "tables"
            )
    return False


def _scope_difference(node: ast.AST, left: str, right: str) -> bool:
    if (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in {"sorted", "set", "tuple"} and len(node.args) == 1
    ):
        node = node.args[0]
    def identity(part: ast.AST) -> str | None:
        if isinstance(part, ast.Name):
            return part.id
        if (
            isinstance(part, ast.Call) and isinstance(part.func, ast.Name)
            and part.func.id == "set" and len(part.args) == 1
            and isinstance(part.args[0], ast.Name)
        ):
            return part.args[0].id
        return None
    return (
        isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub)
        and identity(node.left) == left and identity(node.right) == right
    )


def _manifest_scope_helpers(tree: ast.Module) -> frozenset[str]:
    helpers: set[str] = set()
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        values: dict[str, ast.expr] = {}
        for statement in function.body:
            if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                continue
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name) and statement.value:
                values[targets[0].id] = statement.value
        if not values.get("present") or not _manifest_key_source(values["present"]):
            continue
        if not _scope_difference(values.get("missing"), "required", "present"):
            continue
        if not _scope_difference(values.get("extra"), "present", "allowed"):
            continue
        if any(
            isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple)
            and {part.id for part in node.value.elts if isinstance(part, ast.Name)} == {"missing", "extra"}
            for node in function.body
        ):
            helpers.add(function.name)
    return frozenset(helpers)


def _table_inventory(node: ast.AST, state: str) -> bool:
    if isinstance(node, ast.Name):
        return False
    for _ in range(3):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"tuple", "sorted", "list"}):
            break
        if len(node.args) != 1:
            return False
        node = node.args[0]
    if not isinstance(node, ast.GeneratorExp) or len(node.generators) != 1:
        return False
    source = node.generators[0].iter
    selector = source.func if isinstance(source, ast.Call) else source
    return (
        isinstance(selector, ast.Attribute) and selector.attr == state
        and not node.generators[0].ifs
    )


def _scope_authorizers(tree: ast.Module) -> dict[str, int]:
    helpers = _manifest_scope_helpers(tree)
    result: dict[str, int] = {}
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        values: dict[str, ast.expr] = {}
        calls: list[ast.Call] = []
        returns: list[ast.Return] = []
        rejects_scope_error = False
        for statement in function.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                if len(targets) == 1 and isinstance(targets[0], ast.Name) and statement.value:
                    values[targets[0].id] = statement.value
                if isinstance(statement.value, ast.Call):
                    calls.append(statement.value)
            if isinstance(statement, ast.If):
                names = {child.id for child in ast.walk(statement.test) if isinstance(child, ast.Name)}
                if names == {"missing", "extra"} and statement.body and isinstance(statement.body[-1], (ast.Raise, ast.Return)):
                    rejects_scope_error = True
            if isinstance(statement, ast.Return):
                returns.append(statement)
        if not returns or not isinstance(returns[-1].value, ast.Name):
            continue
        authorized = returns[-1].value.id
        source = values.get(authorized)
        if not source or not _table_inventory(source, "switched_tables") or not rejects_scope_error:
            continue
        for call in calls:
            if isinstance(call.func, ast.Name) and call.func.id not in helpers or not call.args:
                continue
            if isinstance(call.args[0], ast.Name) and any(
                keyword.arg == "required" and isinstance(keyword.value, ast.Name)
                and values.get(keyword.value.id) is source
                for keyword in call.keywords
            ) and any(
                keyword.arg == "allowed" and isinstance(keyword.value, ast.Name)
                and _table_inventory(values.get(keyword.value.id), "tables")
                for keyword in call.keywords
            ):
                result[function.name] = call.lineno
                break
    return result



def _literal_none_registries(tree: ast.Module) -> dict[str, int]:
    """A bounded rejection contract, not a name-based guard registry.

    The helper must have two alternatives, an explicit None rejection and a
    collection form of a single parameter. JSON access, unions and field swaps do
    not establish the same table scope. The caller still must prove None dominance
    and yes/execute permission before its DROP is reachable.
    """
    result: dict[str, int] = {}
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
        has_none_rejection = any(node.value is None or (isinstance(node.value, ast.Constant) and node.value.value is None) for node in returns)
        if len(returns) < 2 or not has_none_rejection:
            continue
        if not any(node.value is not None and not (isinstance(node.value, ast.Constant) and node.value.value is None) for node in returns):
            continue
        parameter_names = {argument.arg for argument in function.args.args}
        accepted = False
        for statement in ast.walk(function):
            if not isinstance(statement, ast.Return) or statement.value is None:
                continue
            value = statement.value
            if isinstance(value, ast.Constant) and value.value is None:
                continue
            if not (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id in {"tuple", "list", "set"} and len(value.args) == 1
                and isinstance(value.args[0], ast.Name) and value.args[0].id in parameter_names
            ):
                accepted = False
                break
            accepted = True
        if accepted:
            result[function.name] = function.lineno
    return result

def _statement_blocks(statement: ast.stmt) -> list[list[ast.stmt]]:
    """Statement sequences nested directly in one compound statement.

    ``ast.iter_child_nodes`` flattens body/orelse lists into individual nodes;
    walking them one-by-one would lose the ordering that a dominating rejection
    depends on, so the sequences are handed back whole.
    """
    blocks: list[list[ast.stmt]] = []
    for name in ("body", "orelse", "finalbody"):
        value = getattr(statement, name, None)
        if isinstance(value, list) and value and all(isinstance(item, ast.stmt) for item in value):
            blocks.append(value)
    handlers = getattr(statement, "handlers", None)
    if isinstance(handlers, list):
        for handler in handlers:
            body = getattr(handler, "body", None)
            if isinstance(body, list) and body and all(isinstance(item, ast.stmt) for item in body):
                blocks.append(body)
    return blocks


def _module_registry_authorized(tree: ast.Module, aliases: dict[str, str]) -> str:
    authorizers = {**_literal_none_registries(tree), **_scope_authorizers(tree)}
    if not authorizers:
        return ""
    visitor = _DeleteCallVisitor(aliases, _module_constants(tree), _quoted_identifier_helpers(tree), _dispatch_targets(tree))
    visitor.visit(tree)
    sql_helpers = {
        function.name
        for call, function, values in visitor.calls
        if function is not None and any(
            _dangerous_operations(value) and visitor.sql_identifier_proofs.get(id(call))
            for value in values
        )
    }
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        bound: set[str] = set()

        def block(statements: list[ast.stmt], proved: set[str], bound=bound) -> bool:
            proved = set(proved)
            for statement in statements:
                for call in (child for child in ast.walk(statement) if isinstance(child, ast.Call)):
                    if not isinstance(call.func, ast.Name) or call.func.id not in sql_helpers:
                        continue
                    arguments = [*call.args, *(keyword.value for keyword in call.keywords if keyword.arg == "names")]
                    if any(isinstance(argument, ast.Name) and argument.id in proved for argument in arguments):
                        return True
                if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                    targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                    if len(targets) == 1 and isinstance(targets[0], ast.Name) and statement.value:
                        name = targets[0].id
                        # Rebinding clears both the authorization kind and the
                        # dominating None-rejection proof for that name.
                        bound.discard(name)
                        proved.discard(name)
                        if isinstance(statement.value, ast.Call) and isinstance(statement.value.func, ast.Name):
                            if statement.value.func.id in authorizers:
                                bound.add(name)
                        elif isinstance(statement.value, ast.Name) and statement.value.id in proved:
                            proved.add(name)
                if isinstance(statement, ast.If):
                    test = statement.test
                    if (
                        isinstance(test, ast.Compare) and len(test.ops) == len(test.comparators) == 1
                        and isinstance(test.ops[0], ast.Is) and isinstance(test.left, ast.Name)
                        and test.left.id in bound and isinstance(test.comparators[0], ast.Constant)
                        and test.comparators[0].value is None
                        and statement.body and isinstance(statement.body[-1], (ast.Raise, ast.Return))
                    ):
                        if block(statement.body, set(proved)):
                            return True
                        proved.add(test.left.id)
                    if block(statement.orelse, set(proved)):
                        return True
                    for nested in _statement_blocks(statement):
                        if block(nested, set(proved)):
                            return True
                    continue
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for nested in _statement_blocks(statement):
                    if block(nested, set(proved)):
                        return True
            return False


        if block(function.body, set()):
            return f"manifest.tables+required/present/allowed+switched+dominating_None ({function.name})"
    return ""


# --------------------------------------------------------------------------- #
# CSMAR runtime coverage: shared core + finite caller registries
# --------------------------------------------------------------------------- #
def _parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return None


def _module_binding_clean(inventory, name: str, kinds: set[str]):
    events = inventory.bindings(name, owner=None)
    if len(events) != 1:
        return None
    event = events[0]
    if (
        event.scope_id != inventory.module_scope_id
        or event.kind not in kinds
        or event.conditional
        or event.unproven
        or event.escape
    ):
        return None
    return event


def _module_import_clean(inventory, local: str, module: str, imported: str) -> bool:
    events = inventory.bindings(local, owner=None)
    if len(events) != 1:
        return False
    event = events[0]
    if event.kind not in {"import", "import_from"}:
        return False
    if event.conditional or event.unproven or event.escape:
        return False
    return event.import_source == module and event.imported_name == imported


def _top_statement_containing(body: list[ast.stmt], node: ast.AST) -> ast.stmt | None:
    for statement in body:
        if any(item is node for item in ast.walk(statement)):
            return statement
    return None


def _call_receiver_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        return call.func.value.id
    return None


def _forbidden_write_call(call: ast.Call, local_functions: set[str]) -> bool:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr in {
            "execute", "executemany", "executescript", "write_query",
            "write_connection", "execute_script", "exclusive_update",
            "execute_atomic_write", "init_duckdb_schema", "guard_writable_or_exit",
        }
    if isinstance(call.func, ast.Name):
        return call.func.id in {
            "exclusive_update", "execute_atomic_write", "init_duckdb_schema",
            "guard_writable_or_exit", "DuckDBStore",
        } or call.func.id in local_functions
    return False


def _write_free_body(
    body: list[ast.stmt], functions: dict[str, list[ast.FunctionDef]],
    seen: set[str] | None = None,
) -> bool:
    seen = set() if seen is None else seen
    for statement in body:
        for node in ast.walk(statement):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute):
                if node.func.attr in {
                    "execute", "executemany", "executescript", "write_query",
                    "write_connection", "execute_script", "exclusive_update",
                    "execute_atomic_write", "init_duckdb_schema", "guard_writable_or_exit",
                }:
                    return False
                if node.func.attr == "transaction":
                    return False
                continue
            if not isinstance(node.func, ast.Name):
                continue
            name = node.func.id
            if name in {
                "exclusive_update", "execute_atomic_write", "init_duckdb_schema",
                "guard_writable_or_exit", "DuckDBStore",
            }:
                return False
            definitions = functions.get(name, [])
            if len(definitions) == 1 and name not in seen:
                seen.add(name)
                if not _write_free_body(definitions[0].body, functions, seen):
                    return False
    return True


def _registry_sources(expression: ast.expr) -> set[str] | None:
    sources: set[str] = set()

    def collect(node: ast.AST, *, skip: set[str] | None = None) -> bool:
        skip = skip or set()
        for item in ast.walk(node):
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load):
                if item.id not in skip:
                    sources.add(item.id)
            elif isinstance(item, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
                for generator in item.generators:
                    if isinstance(generator.target, ast.Name):
                        skip.add(generator.target.id)
        return True

    if isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name) and expression.func.id in {
        "frozenset", "set", "tuple", "list",
    } and len(expression.args) == 1 and not expression.keywords:
        inner = expression.args[0]
    else:
        inner = expression
    if isinstance(inner, (ast.Name, ast.Dict, ast.List, ast.Tuple, ast.Set, ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        if isinstance(inner, ast.Name):
            sources.add(inner.id)
        elif isinstance(inner, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
            skip = {
                generator.target.id
                for generator in inner.generators
                if isinstance(generator.target, ast.Name)
            }
            for generator in inner.generators:
                collect(generator.iter, skip=skip)
            collect(inner.elt, skip=skip)
        elif isinstance(inner, ast.Dict):
            for key, value in zip(inner.keys, inner.values, strict=True):
                if key is not None:
                    collect(key)
                collect(value)
        else:
            for element in inner.elts:
                collect(element)
        return sources
    return None


def _csmar_registry_proof(
    script: Path, tree: ast.Module, inventory,
) -> tuple[frozenset[str] | None, str, str]:
    consts = _module_constants(tree)
    event = _module_binding_clean(inventory, "KNOWN_TABLES", {"assign", "ann_assign"})
    if event is None:
        return None, f"{script.name}: KNOWN_TABLES binding is not a unique module assignment", ""
    expression = None
    node = event.node
    if (
        isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    ) or (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)):
        expression = node.value
    if expression is None:
        return None, f"{script.name}: KNOWN_TABLES has no literal value", ""
    sources = _registry_sources(expression)
    if not sources:
        return None, f"{script.name}: KNOWN_TABLES is not built from literal/frozenset sources", ""
    bootstrap_ids = _canonical_bootstrap_ids(tree)
    queue = list(sources)
    checked: set[str] = set()
    while queue:
        source = queue.pop()
        if source in checked or source == "KNOWN_TABLES":
            continue
        checked.add(source)
        source_event = _module_binding_clean(inventory, source, {"assign", "ann_assign"})
        if source_event is None:
            return None, f"{script.name}: registry source {source!r} is not a unique module literal binding", ""
        if _named_mutations(inventory, source):
            return None, f"{script.name}: registry source {source!r} is mutated", ""
        source_node = source_event.node
        source_expression = (
            source_node.value if isinstance(source_node, (ast.Assign, ast.AnnAssign)) else None
        )
        if source_expression is not None:
            nested = _registry_sources(source_expression)
            if nested:
                for item in nested:
                    if item != source and item not in checked:
                        queue.append(item)
        if consts.get(source, _UNKNOWN) is _UNKNOWN:
            return None, f"{script.name}: registry source {source!r} is not a finite literal", ""
    protected = {"str", "len", "KNOWN_TABLES", *checked}
    problem = _guard_namespace_problem(
        inventory, {"<module>"}, bootstrap_ids, protected,
    )
    if problem is not None:
        return None, f"{script.name}: registry namespace guard: {problem}", ""
    value = consts.get("KNOWN_TABLES")
    if not isinstance(value, frozenset) or not value:
        return None, f"{script.name}: KNOWN_TABLES is not a finite non-empty frozenset", ""
    if not all(isinstance(item, str) and _is_simple_identifier(item) for item in value):
        return None, f"{script.name}: KNOWN_TABLES contains a non-identifier", ""
    if _named_mutations(inventory, "KNOWN_TABLES"):
        return None, f"{script.name}: KNOWN_TABLES is mutated", ""
    evidence = (
        f"{script.name}: known_tables=KNOWN_TABLES frozenset[{len(value)}] "
        f"from module literal sources {sorted(checked)}; unique module binding, "
        "no named/native namespace mutation"
    )
    return frozenset(value), "", evidence


def _csmar_caller_proof(script: Path) -> tuple[frozenset[str] | None, str, str]:
    tree = _parse(script)
    if tree is None:
        return None, f"{script.name}: unreadable", ""
    inventory = _sql_ast_bindings.BindingInventory(tree)
    functions = _top_functions(tree)
    name = script.name
    mains = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"]
    if len(mains) != 1 or mains[0].decorator_list or mains[0].args.args or mains[0].args.kwonlyargs:
        return None, f"{name}: main() is not a unique undecorated local entrypoint", ""
    main = mains[0]
    if not _module_import_clean(inventory, "argparse", "argparse", "argparse"):
        return None, f"{name}: argparse import is not a clean module import", ""
    yes_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "--yes"
    ]
    if len(yes_calls) != 1:
        return None, f"{name}: expected exactly one --yes declaration, got {len(yes_calls)}", ""
    yes_call = yes_calls[0]
    yes_statement = _top_statement_containing(main.body, yes_call)
    if not (
        isinstance(yes_statement, ast.Expr)
        and yes_statement.value is yes_call
        and isinstance(yes_call.func, ast.Attribute)
        and isinstance(yes_call.func.value, ast.Name)
    ):
        return None, f"{name}: --yes is not registered unconditionally in main", ""
    parser_name = yes_call.func.value.id
    keywords = {keyword.arg: keyword.value for keyword in yes_call.keywords if keyword.arg}
    action = keywords.get("action")
    default = keywords.get("default")
    dest = keywords.get("dest")
    if not (isinstance(action, ast.Constant) and action.value == "store_true"):
        return None, f"{name}: --yes action is not literal store_true", ""
    if default is not None and not (isinstance(default, ast.Constant) and default.value is False):
        return None, f"{name}: --yes default is not literal False", ""
    if dest is not None and not (isinstance(dest, ast.Constant) and dest.value == "yes"):
        return None, f"{name}: --yes dest is not literal 'yes'", ""
    parser_events = inventory.bindings(parser_name, owner=main, value_only=True)
    if len(parser_events) != 1:
        return None, f"{name}: parser binding {parser_name!r} is not unique", ""
    parser_event = parser_events[0]
    parser_assign = parser_event.node
    if not (isinstance(parser_assign, ast.Assign) and isinstance(parser_assign.value, ast.Call)):
        return None, f"{name}: parser is not a local ArgumentParser assignment", ""
    parser_call = parser_assign.value
    if not (
        isinstance(parser_call.func, ast.Attribute)
        and isinstance(parser_call.func.value, ast.Name)
        and parser_call.func.value.id == "argparse"
        and parser_call.func.attr == "ArgumentParser"
    ):
        return None, f"{name}: parser is not argparse.ArgumentParser", ""
    if parser_event.conditional or parser_event.unproven or parser_event.escape:
        return None, f"{name}: parser binding is conditional/unproven", ""
    parser_statement = _top_statement_containing(main.body, parser_assign)
    if parser_statement is None or parser_statement is not parser_assign:
        return None, f"{name}: parser assignment is not a main top-level statement", ""
    parse_calls = [
        node for node in ast.walk(main)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "parse_args"
    ]
    if len(parse_calls) != 1:
        return None, f"{name}: expected exactly one parse_args call, got {len(parse_calls)}", ""
    parse_call = parse_calls[0]
    if not (
        isinstance(parse_call.func.value, ast.Name)
        and parse_call.func.value.id == parser_name
    ):
        return None, f"{name}: parse_args is not bound to the unique --yes parser", ""
    args_assignments = []
    for statement in main.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            if isinstance(target, ast.Name) and isinstance(statement.value, ast.Call) and statement.value is parse_call:
                args_assignments.append(statement)
    if len(args_assignments) != 1:
        return None, f"{name}: parse_args result is not assigned once at main top level", ""
    args_assign = args_assignments[0]
    args_name = args_assign.targets[0].id
    args_events = inventory.bindings(args_name, owner=main, value_only=True)
    if len(args_events) != 1 or args_events[0].node is not args_assign or args_events[0].conditional:
        return None, f"{name}: args binding is not the unique parse result", ""
    if inventory.ambiguity(args_name, owner=main):
        return None, f"{name}: args name is rebound/ambiguous", ""
    args_attribute_writes = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == args_name
        and isinstance(node.ctx, ast.Store)
    ]
    if args_attribute_writes:
        return None, f"{name}: args attributes are written", ""
    yes_reads = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "yes"
        and isinstance(node.value, ast.Name)
        and node.value.id == args_name
        and isinstance(node.ctx, ast.Load)
    ]
    if len(yes_reads) != 1:
        return None, f"{name}: args.yes must have exactly one read (the guard), got {len(yes_reads)}", ""
    guards = [
        statement for statement in main.body
        if isinstance(statement, ast.If)
        and isinstance(statement.test, ast.UnaryOp)
        and isinstance(statement.test.op, ast.Not)
        and isinstance(statement.test.operand, ast.Attribute)
        and statement.test.operand.attr == "yes"
        and isinstance(statement.test.operand.value, ast.Name)
        and statement.test.operand.value.id == args_name
    ]
    if len(guards) != 1:
        return None, f"{name}: expected exactly one dominating 'if not args.yes' guard in main", ""
    guard = guards[0]
    if guard.orelse or not guard.body:
        return None, f"{name}: dry-run guard has an else branch or empty body", ""
    dry_calls = [
        node for node in ast.walk(guard)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "_dry_run"
    ]
    if len(dry_calls) != 1:
        return None, f"{name}: dry-run guard does not call the local _dry_run helper", ""
    if not any(isinstance(statement, (ast.Return, ast.Raise)) for statement in guard.body):
        return None, f"{name}: dry-run guard has no return/raise before any write", ""
    dry_defs = functions.get("_dry_run", [])
    if len(dry_defs) != 1 or dry_defs[0].decorator_list:
        return None, f"{name}: _dry_run is not a unique local helper", ""
    if not _write_free_body(dry_defs[0].body, functions):
        return None, f"{name}: _dry_run helper performs a write", ""
    guard_index = next((index for index, statement in enumerate(main.body) if statement is guard), None)
    if guard_index is None:
        return None, f"{name}: dry-run guard is not a main top-level statement", ""
    if not _write_free_body(main.body[:guard_index], functions):
        return None, f"{name}: a write-capable call precedes the dry-run guard", ""
    for local_name in {
        node.func.id for statement in main.body[:guard_index]
        for node in ast.walk(statement)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }:
        definitions = functions.get(local_name, [])
        if len(definitions) == 1 and definitions[0].decorator_list:
            return None, f"{name}: pre-guard local helper {local_name!r} is decorated", ""
    if not _module_import_clean(inventory, "exclusive_update", "app.core.storage.update_lock", "exclusive_update"):
        return None, f"{name}: exclusive_update import is not clean", ""
    if not _module_import_clean(inventory, "require_formal_maintenance_paths", "app.core.storage.path_policy", "require_formal_maintenance_paths"):
        return None, f"{name}: require_formal_maintenance_paths import is not clean", ""
    if not _module_import_clean(inventory, "PathIsolationError", "app.core.storage.path_policy", "PathIsolationError"):
        return None, f"{name}: PathIsolationError import is not clean", ""
    withs = [
        statement for statement in main.body
        if isinstance(statement, ast.With)
        and any(
            isinstance(item.context_expr, ast.Call)
            and isinstance(item.context_expr.func, ast.Name)
            and item.context_expr.func.id == "exclusive_update"
            for item in statement.items
        )
    ]
    if len(withs) != 1:
        return None, f"{name}: expected exactly one with exclusive_update in main", ""
    lock_with = withs[0]
    lock_call = next(
        item.context_expr for item in lock_with.items
        if isinstance(item.context_expr, ast.Call)
        and isinstance(item.context_expr.func, ast.Name)
        and item.context_expr.func.id == "exclusive_update"
    )
    if lock_call.keywords or len(lock_call.args) != 1:
        return None, f"{name}: exclusive_update argument is not the single validated path", ""
    lock_argument = lock_call.args[0]
    if not (
        isinstance(lock_argument, ast.Attribute)
        and lock_argument.attr == "duckdb_path"
        and isinstance(lock_argument.value, ast.Name)
        and lock_argument.value.id == "paths"
    ):
        return None, f"{name}: exclusive_update path is not paths.duckdb_path", ""
    paths_events = inventory.bindings("paths", owner=main)
    if len(paths_events) != 1 or paths_events[0].kind != "assign":
        return None, f"{name}: paths binding is not the unique validated assignment", ""
    paths_assign = paths_events[0].node
    if not (
        isinstance(paths_assign, ast.Assign)
        and len(paths_assign.targets) == 1
        and isinstance(paths_assign.targets[0], ast.Name)
        and paths_assign.targets[0].id == "paths"
        and isinstance(paths_assign.value, ast.Call)
        and isinstance(paths_assign.value.func, ast.Name)
        and paths_assign.value.func.id == "require_formal_maintenance_paths"
        and not paths_assign.value.keywords and not paths_assign.value.args
    ):
        return None, f"{name}: paths is not bound directly from require_formal_maintenance_paths()", ""
    if _named_mutations(inventory, "paths"):
        return None, f"{name}: paths is mutated", ""
    if any(
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "paths"
        and node.attr == "duckdb_path"
        and isinstance(node.ctx, ast.Store)
        for node in ast.walk(main)
    ):
        return None, f"{name}: paths.duckdb_path is written", ""
    try_blocks = [
        statement for statement in main.body
        if isinstance(statement, ast.Try) and statement is not None
    ]
    validated = False
    for block in try_blocks:
        if not (
            len(block.body) == 1
            and block.body[0] is paths_assign
            and len(block.handlers) == 1
            and not block.orelse and not block.finalbody
        ):
            continue
        handler = block.handlers[0]
        if not (isinstance(handler.type, ast.Name) and handler.type.id == "PathIsolationError"):
            continue
        handler_calls = [
            node for node in ast.walk(handler)
            if isinstance(node, ast.Call)
        ]
        if any(
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "error"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == parser_name
            for call in handler_calls
        ) or any(isinstance(node, (ast.Raise,)) for node in ast.walk(handler)):
            validated = True
            break
    if not validated:
        return None, f"{name}: paths assignment is not wrapped in the canonical PathIsolationError handler", ""
    atomic_module_ok = _module_import_clean(inventory, "csmar_atomic", "app.core.storage", "csmar_atomic")
    atomic_direct_ok = _module_import_clean(
        inventory, "execute_atomic_write", "app.core.storage.csmar_atomic", "execute_atomic_write",
    )
    atomic_calls = []
    for node in ast.walk(lock_with):
        if not isinstance(node, ast.Call):
            continue
        if (
            atomic_module_ok
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute_atomic_write"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "csmar_atomic"
        ) or (
            atomic_direct_ok
            and isinstance(node.func, ast.Name)
            and node.func.id == "execute_atomic_write"
        ):
            atomic_calls.append(node)
    all_atomic_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == "execute_atomic_write")
            or (isinstance(node.func, ast.Name) and node.func.id == "execute_atomic_write")
        )
    ]
    if len(atomic_calls) != 1 or len(all_atomic_calls) != 1:
        return None, f"{name}: execute_atomic_write is not exactly one call inside exclusive_update", ""
    atomic_call = atomic_calls[0]
    known_keyword = next(
        (keyword for keyword in atomic_call.keywords if keyword.arg == "known_tables"), None,
    )
    if known_keyword is None or not (isinstance(known_keyword.value, ast.Name) and known_keyword.value.id == "KNOWN_TABLES"):
        return None, f"{name}: execute_atomic_write does not pass known_tables=KNOWN_TABLES", ""
    if _module_binding_clean(inventory, "KNOWN_TABLES", {"assign", "ann_assign"}) is None:
        return None, f"{name}: KNOWN_TABLES is not a clean module binding", ""
    registry, problem, registry_evidence = _csmar_registry_proof(script, tree, inventory)
    if registry is None:
        return None, problem, ""
    evidence = (
        f"{name}: parser --yes action=store_true default=False unique local parser binding; "
        f"args=parse_args() unique unconditional binding; args.yes read once; "
        "dominating if not args.yes -> _dry_run(prepared) + return before any write "
        "(pre-guard reachable helpers write-free); with exclusive_update(paths.duckdb_path) "
        "where paths=require_formal_maintenance_paths() under canonical PathIsolationError handler; "
        "execute_atomic_write called once inside lock with known_tables=KNOWN_TABLES; "
        + registry_evidence
    )
    return registry, "", evidence


def _csmar_known_tables(script: Path) -> tuple[frozenset[str] | None, str]:
    tables, problem, _evidence = _csmar_caller_proof(script)
    return tables, problem



def _is_csmar_table_gate(test: ast.expr) -> bool:
    if not (isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or) and len(test.values) == 2):
        return False
    checks = test.values
    membership = False
    regex_gate = False
    for check in checks:
        if (
            isinstance(check, ast.Compare)
            and len(check.ops) == 1
            and isinstance(check.ops[0], ast.NotIn)
            and isinstance(check.left, ast.Name) and check.left.id == "table"
            and isinstance(check.comparators[0], ast.Name)
            and check.comparators[0].id == "known_tables"
        ):
            membership = True
        if (
            isinstance(check, ast.UnaryOp) and isinstance(check.op, ast.Not)
            and isinstance(check.operand, ast.Call)
            and isinstance(check.operand.func, ast.Attribute)
            and check.operand.func.attr == "fullmatch"
            and isinstance(check.operand.func.value, ast.Name)
            and check.operand.func.value.id == "_SIMPLE_IDENT"
            and len(check.operand.args) == 1
            and isinstance(check.operand.args[0], ast.Name)
            and check.operand.args[0].id == "table"
            and not check.operand.keywords
        ):
            regex_gate = True
    return membership and regex_gate


def _csmar_delete_sql_shape(call: ast.Call) -> bool:
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "execute"):
        return False
    if call.keywords or len(call.args) < 1 or len(call.args) > 2:
        return False
    sql = call.args[0]
    if not (
        isinstance(sql, ast.JoinedStr)
        and len(sql.values) == 3
        and isinstance(sql.values[0], ast.Constant)
        and sql.values[0].value == "DELETE FROM "
        and isinstance(sql.values[1], ast.FormattedValue)
        and isinstance(sql.values[1].value, ast.Name)
        and sql.values[1].value.id == "table"
        and isinstance(sql.values[2], ast.Constant)
        and sql.values[2].value == " WHERE source = ?"
    ):
        return False
    if len(call.args) == 2:
        params = call.args[1]
        if not (
            isinstance(params, ast.List) and len(params.elts) == 1
            and isinstance(params.elts[0], ast.Name)
            and params.elts[0].id == "SOURCE"
        ):
            return False
    return True


def _csmar_sql_proof(runtime: Path, registry: frozenset[str]) -> tuple[bool, str]:
    tree = _parse(runtime)
    if tree is None:
        return False, f"{runtime.name}: unreadable"
    inventory = _sql_ast_bindings.BindingInventory(tree)
    consts = _module_constants(tree)
    functions = _top_functions(tree)
    bootstrap_ids = _canonical_bootstrap_ids(tree)
    source_event = _module_binding_clean(inventory, "SOURCE", {"assign", "ann_assign"})
    if source_event is None or consts.get("SOURCE") != "csmar" or _named_mutations(inventory, "SOURCE"):
        return False, "SOURCE is not a unique immutable literal 'csmar'"
    ident_event = _module_binding_clean(inventory, "_SIMPLE_IDENT", {"assign", "ann_assign"})
    if ident_event is None or _named_mutations(inventory, "_SIMPLE_IDENT"):
        return False, "_SIMPLE_IDENT is not a unique module binding"
    ident_value_node = ident_event.node.value if isinstance(ident_event.node, (ast.Assign, ast.AnnAssign)) else None
    identifier_source = ""
    if (
        isinstance(ident_value_node, ast.Call)
        and isinstance(ident_value_node.func, ast.Attribute)
        and ident_value_node.func.attr == "compile"
        and ident_value_node.args
        and isinstance(ident_value_node.args[0], ast.Constant)
        and isinstance(ident_value_node.args[0].value, str)
    ):
        identifier_source = ident_value_node.args[0].value
    if not identifier_source:
        return False, "_SIMPLE_IDENT is not a literal re.compile pattern"
    try:
        pattern = re.compile(identifier_source)
    except re.error:
        return False, "_SIMPLE_IDENT is not a valid regex"
    if not pattern.fullmatch("safe_table") or pattern.fullmatch("x; DROP TABLE t"):
        return False, "_SIMPLE_IDENT does not reject SQL metacharacters"
    delete_defs = functions.get("delete_source_rows", [])
    if len(delete_defs) != 1 or delete_defs[0].decorator_list:
        return False, "delete_source_rows is not a unique undecorated function"
    delete_function = delete_defs[0]
    write_defs = functions.get("_write_table", [])
    if len(write_defs) != 1 or write_defs[0].decorator_list:
        return False, "_write_table is not a unique undecorated function"
    write_table = write_defs[0]
    execute_defs = functions.get("execute_atomic_write", [])
    if len(execute_defs) != 1 or execute_defs[0].decorator_list:
        return False, "execute_atomic_write is not a unique undecorated function"
    execute_function = execute_defs[0]
    delete_scope = inventory.scope_id_of(delete_function)
    write_scope = inventory.scope_id_of(write_table)
    execute_scope = inventory.scope_id_of(execute_function)
    if not delete_scope or not write_scope or not execute_scope:
        return False, "CSMAR runtime scopes are not visible to BindingInventory"
    for scope, parameter in ((delete_scope, "table"), (delete_scope, "known_tables"), (write_scope, "known_tables"), (execute_scope, "known_tables")):
        events = inventory.bindings(parameter, owner=scope)
        if (
            len(events) != 1 or events[0].kind != "param"
            or events[0].conditional or events[0].unproven or events[0].escape
            or _named_mutations(inventory, parameter)
        ):
            return False, f"runtime parameter {parameter!r} is not a single clean parameter binding"
    delete_body = [
        statement for statement in delete_function.body
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
    ]
    if len(delete_body) != 2 or not isinstance(delete_body[0], ast.If):
        return False, "delete_source_rows is not exactly [gate-if, DELETE execute]"
    gate = delete_body[0]
    if (
        gate.orelse or not _is_csmar_table_gate(gate.test)
        or len(gate.body) != 1 or not isinstance(gate.body[0], ast.Raise)
    ):
        return False, "delete_source_rows gate is not (table in known_tables OR identifier reject) -> raise"
    execute_calls = [
        node for node in ast.walk(delete_function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and (node.func.attr == "execute" or node.func.attr in _SQL_SINK_METHODS)
    ]
    if len(execute_calls) != 1 or execute_calls[0] is not delete_body[1].value if isinstance(delete_body[1], ast.Expr) else True:
        return False, "delete_source_rows has an extra or missing SQL sink"
    sql_call = execute_calls[0]
    if not _csmar_delete_sql_shape(sql_call):
        return False, "DELETE sink is not DELETE FROM {table} WHERE source = ? [SOURCE]"
    if not (
        isinstance(sql_call.func.value, ast.Name) and sql_call.func.value.id == "connection"
    ):
        return False, "DELETE sink receiver is not the connection parameter"
    protected = {
        "str", "len", "SOURCE", "_SIMPLE_IDENT", "delete_source_rows",
        "_write_table", "execute_atomic_write",
    }
    problem = _guard_namespace_problem(
        inventory, {"<module>", delete_scope, write_scope, execute_scope},
        bootstrap_ids, protected,
    )
    if problem is not None:
        return False, f"runtime namespace guard: {problem}"
    delete_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "delete_source_rows"
    ]
    if len(delete_calls) != 1:
        return False, f"delete_source_rows call sites must be exactly one, got {len(delete_calls)}"
    delete_call = delete_calls[0]
    parents = _parents(tree)
    if _enclosing_function(parents, delete_call) is not write_table:
        return False, "delete_source_rows is not called from _write_table"
    if not any(
        keyword.arg == "known_tables"
        and isinstance(keyword.value, ast.Name) and keyword.value.id == "known_tables"
        for keyword in delete_call.keywords
    ):
        return False, "delete_source_rows does not forward known_tables=known_tables"
    write_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "_write_table"
    ]
    if len(write_calls) != 1:
        return False, f"_write_table call sites must be exactly one, got {len(write_calls)}"
    write_call = write_calls[0]
    if _enclosing_function(parents, write_call) is not execute_function:
        return False, "_write_table is not called from execute_atomic_write"
    if not any(
        keyword.arg == "known_tables"
        and isinstance(keyword.value, ast.Name) and keyword.value.id == "known_tables"
        for keyword in write_call.keywords
    ):
        return False, "_write_table does not forward known_tables=known_tables"
    enclosed_with = None
    current: ast.AST | None = write_call
    while current is not None:
        current = parents.get(id(current))
        if isinstance(current, ast.With) and current is not None and any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Attribute)
                and item.context_expr.func.attr == "transaction"
                for item in current.items
        ):
            enclosed_with = current
            break
    if enclosed_with is None:
        return False, "_write_table is not inside duck.transaction()"
    validate_calls = [
        node for node in ast.walk(execute_function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "validate_plans"
    ]
    if len(validate_calls) != 1 or validate_calls[0].lineno >= enclosed_with.lineno:
        return False, "validate_plans does not dominate the transaction write"
    validate_call = validate_calls[0]
    if not any(
        isinstance(argument, ast.Name) and argument.id == "known_tables"
        for argument in [*validate_call.args, *(keyword.value for keyword in validate_call.keywords)]
    ):
        return False, "validate_plans does not receive known_tables"
    return True, (
        f"{runtime.name}: delete tables in known_tables({len(registry)}) "
        "AND table-not-in-known_tables OR _SIMPLE_IDENT.fullmatch -> raise dominates "
        "DELETE FROM {table} WHERE source = ? [SOURCE]; "
        "delete_source_rows called once from _write_table; _write_table called once inside "
        "execute_atomic_write under duck.transaction() after validate_plans(..., known_tables); "
        "runtime namespace guard clean"
    )


def _csmar_other_callers(project_root: Path) -> list[str]:
    scripts_root = project_root / "scripts"
    allowed = set(_CSMAR_CALLER_SCRIPTS)
    candidates: list[Path] = []
    if scripts_root.is_dir():
        candidates.extend(sorted(scripts_root.rglob("*.py")))
    candidates.extend(sorted(project_root.glob("*.py")))
    offenders: list[str] = []
    for path in candidates:
        if path.name in allowed or path.name == "verify_no_dangerous_maintenance.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = ""
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            if name == "execute_atomic_write":
                offenders.append(str(path.relative_to(project_root)))
                break
    return sorted(offenders)


def scan_runtime_sources(project_root: Path = PROJECT_ROOT) -> list[DeleteFinding]:
    """Cover CSMAR DML in the shared storage core via structural caller proofs."""
    scripts_root = project_root / "scripts"
    runtime = project_root / _CSMAR_RUNTIME_RELATIVE
    registry: set[str] = set()
    problems: list[str] = []
    caller_evidence: list[str] = []
    for name in _CSMAR_CALLER_SCRIPTS:
        script = scripts_root / name
        if not script.is_file():
            problems.append(f"{name}: missing CSMAR entrypoint")
            continue
        tables, problem, evidence = _csmar_caller_proof(script)
        if tables is None:
            problems.append(problem)
        else:
            registry.update(tables)
            caller_evidence.append(evidence)
    extra = _csmar_other_callers(project_root)
    if extra:
        problems.append(f"unexpected execute_atomic_write callers outside the three owners: {extra}")
    if problems:
        return [DeleteFinding(
            path=runtime, line=1, table="<dynamic>", function="<runtime>",
            sql="CSMAR runtime registry", has_where=False, has_guard=False,
            allowlisted=False, module_call=True, op="delete",
            evidence=";".join(problems), proof_status="unsupported",
            coverage_kind="proof_rejected", rejections="; ".join(problems),
        )]
    proof_ok, evidence = _csmar_sql_proof(runtime, frozenset(registry))
    if not proof_ok:
        return [DeleteFinding(
            path=runtime, line=1, table="<dynamic>", function="<runtime>",
            sql="CSMAR runtime delete", has_where=False, has_guard=False,
            allowlisted=False, module_call=True, op="delete", evidence=evidence,
            proof_status="unsupported", coverage_kind="proof_rejected",
            rejections=evidence,
        )]
    combined = evidence + "; " + "; ".join(caller_evidence)
    return [
        DeleteFinding(
            path=runtime, line=1, table=table, function="delete_source_rows",
            sql=f"DELETE FROM {table} WHERE source = ?", has_where=True, has_guard=True,
            allowlisted=False, module_call=False, op="delete",
            proof="finite_registry+identifier_rejection", evidence=combined,
            proof_status="proven", proof_owners="app.core.storage.csmar_atomic::delete_source_rows",
            coverage_kind="csmar_finite_registry",
        )
        for table in sorted(registry)
    ]




def _iter_scripts(root: Path) -> list[Path]:
    if not root.is_dir():
        raise ValueError(f"scripts root not found: {root}")
    return [
        path for path in sorted(root.rglob("*.py"))
        if not any(part in EXCLUDED_DIR_NAMES for part in path.relative_to(root).parts)
    ]


def scan_directory(root: Path = DEFAULT_SCRIPTS_ROOT) -> tuple[list[Path], list[DeleteFinding]]:
    scripts = _iter_scripts(root)
    return scripts, [finding for path in scripts for finding in scan_script(path, root=root)]


def scan_repository(project_root: Path = PROJECT_ROOT) -> tuple[list[Path], list[DeleteFinding]]:
    scripts_root = project_root / "scripts"
    scripts = _iter_scripts(scripts_root)
    findings = [finding for path in scripts for finding in scan_script(path, root=scripts_root)]
    findings.extend(scan_runtime_sources(project_root))
    return scripts, findings


def _print_coverage(findings: list[DeleteFinding]) -> None:
    covered = [finding for finding in findings if not finding.violation]
    print(f"[COVERAGE] {len(covered)} covered operations")
    for finding in covered:
        print(
            f"  [COVERED] op={finding.op} table={finding.table} "
            f"where={finding.has_where} guard={finding.has_guard} "
            f"proof={finding.proof or '-'} {finding.path.name}:{finding.line}"
            + (f" evidence={finding.evidence}" if finding.evidence else "")
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_SCRIPTS_ROOT)
    args = parser.parse_args(argv)
    try:
        resolved = args.root.resolve()
        if resolved == DEFAULT_SCRIPTS_ROOT.resolve():
            scripts, findings = scan_repository(PROJECT_ROOT)
        else:
            scripts, findings = scan_directory(resolved)
    except ValueError as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        return 1
    violations = [finding for finding in findings if finding.violation]
    print(f"Scanned {len(scripts)} scripts: {len(findings)} findings, {len(violations)} violations")
    for finding in findings:
        print(f"  {finding.describe()}")
    _print_coverage(findings)
    for finding in violations:
        print(f"[FAIL] {finding.path}:{finding.line} {finding.sql}", file=sys.stderr)
    if violations:
        return 1
    print("[OK] no unguarded covered SQL or import-time database side effects")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
